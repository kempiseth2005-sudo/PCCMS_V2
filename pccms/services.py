"""Business logic: claim state machine, notifications, analytics.

Pending -> Send (clinic: Document to Insurance) -> Received (officer) -> Reject (clinic may edit and resubmit -> Pending)
                                                                       or Bring To Acc (officer, after confirming the payable amount)
-> Settle (Finance: cheque / e-payment, settle date) -> Bring from finance (officer = payment done) -> Paid (clinic: Payment from Insurance).
While a claim is Received the officer may (a) deduct a non-payable item, which the clinic must confirm, and (b) request more documents."""

import re
import secrets

from .core import PAY_METHODS, STATUSES, audit, get_db, now, q

# Allowed transitions. A claim can only move forward, and only through a transmittal batch.
TRANSITIONS = {"document_submission": ("Pending", "Send"), "payment_settlement": ("BringFromFinance", "Paid")}
NOTIF_FOR_BATCH = {"document_submission": "document_submitted", "payment_settlement": "payment_received"}


def notify(ntype, clinic_id, message, ref_type=None, ref_id=None):
    get_db().execute(
        "INSERT INTO notifications(clinic_id,type,message,ref_type,ref_id,created_at) VALUES (?,?,?,?,?,?)",
        (clinic_id, ntype, message, ref_type, ref_id, now()),
    )


def add_tracking(claim_id, status, user_id, batch_id=None, note=None):
    get_db().execute(
        "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,transmittal_batch_id,note) VALUES (?,?,?,?,?,?)",
        (claim_id, status, now(), user_id, batch_id, note),
    )


def create_claim(clinic_id, user, d):
    db = get_db()
    ts = now()
    cur = db.execute(
        """INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,
           contact_number,admit_date,discharge_date,amount_cents,status,remark,created_by,created_at,updated_at,
           member_id,birth_date,policy_no,card_verification_id,insured_id,policy_id,policy_type,company_name)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'Pending', ?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "tmp-" + secrets.token_hex(8),
            clinic_id,
            d["insured_name"],
            d["patient_name"],
            d["gender"],
            d["age"],
            d["diagnosis"],
            d["claim_type"],
            d["contact_number"],
            d["admit_date"],
            d["discharge_date"] or None,
            d["amount_cents"],
            d["remark"],
            user["id"],
            ts,
            ts,
            d["member_id"],
            d["birth_date"],
            d["policy_no"],
            d["card_verification_id"],
            d["insured_id"],
            d["policy_id"],
            d["policy_type"],
            d["company_name"],
        ),
    )
    cid = cur.lastrowid
    db.execute("UPDATE claims SET claim_no=? WHERE id=?", ("NTC-%s-%06d" % (ts[:4], cid), cid))
    add_tracking(cid, "Pending", user["id"], note="created")
    clinic = q("SELECT clinic_name FROM clinics WHERE id=?", (clinic_id,), one=True)
    notify(
        "record_created", clinic_id, "%s: new record for %s" % (clinic["clinic_name"], d["patient_name"]), "claim", cid
    )
    audit("claim.create", "claim", cid, d["patient_name"])
    return cid


def update_claim(claim_id, d, user_id=None):
    """Edit a record while it is Pending, or a Rejected one (which is then resubmitted: back to Pending, same claim number).
    Returns False (and writes nothing) if the claim is in neither status, e.g. documents were sent meanwhile."""
    db = get_db()
    before = db.execute(
        "SELECT status, clinic_id, claim_no, patient_name FROM claims WHERE id=?", (claim_id,)
    ).fetchone()
    if before is None or before["status"] not in ("Pending", "Reject"):
        return False
    res = db.execute(
        """UPDATE claims SET diagnosis=?,claim_type=?,contact_number=?,
           admit_date=?,discharge_date=?,amount_cents=?,remark=?,updated_at=?,status='Pending',reject_reason=NULL,
           payable_cents=NULL,deduct_reason=NULL,deduct_status=NULL,deduct_note=NULL WHERE id=? AND status=?""",
        (
            d["diagnosis"],
            d["claim_type"],
            d["contact_number"],
            d["admit_date"],
            d["discharge_date"] or None,
            d["amount_cents"],
            d["remark"],
            now(),
            claim_id,
            before["status"],
        ),
    )
    if res.rowcount != 1:
        return False
    if before["status"] == "Reject":
        add_tracking(claim_id, "Pending", user_id, note="resubmitted")
        notify(
            "claim_resubmitted",
            before["clinic_id"],
            "%s (%s): edited and resubmitted after Reject" % (before["claim_no"], before["patient_name"]),
            "claim",
            claim_id,
        )
        audit("claim.resubmit", "claim", claim_id)
    else:
        add_tracking(claim_id, "Pending", user_id, note="edited")
        audit("claim.update", "claim", claim_id)
    return True


def make_batch(clinic_id, user, batch_type, claim_ids, signed_by):
    """Atomically move the selected claims to the next status and create a transmittal batch.

    Returns the batch id, or None when any claim is not in the required source status or does not
    belong to the clinic (concurrent change / tampering); in that case nothing is written.
    """
    src, dst = TRANSITIONS[batch_type]
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids or len(ids) > 500:
        return None
    try:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")  # serialise writers: status check + batch number + update are one unit
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT id, CASE WHEN ?='payment_settlement' THEN COALESCE(payable_cents, amount_cents) ELSE amount_cents END amount_cents FROM claims WHERE id IN ({marks}) AND clinic_id=? AND status=?",
            (batch_type, *ids, clinic_id, src),
        ).fetchall()
        if len(rows) != len(ids):
            db.rollback()
            return None
        ts = now()
        prefix = "DOC" if batch_type == "document_submission" else "PAY"
        clinic = db.execute("SELECT clinic_code FROM clinics WHERE id=?", (clinic_id,)).fetchone()
        seq = (
            db.execute(
                "SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type=? AND substr(created_at,1,10)=?",
                (clinic_id, batch_type, ts[:10]),
            ).fetchone()[0]
            + 1
        )
        batch_no = "%s-%s-%s-%02d" % (prefix, clinic["clinic_code"], ts[:10].replace("-", ""), seq)
        total = sum(r["amount_cents"] for r in rows)
        cur = db.execute(
            "INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (batch_no, clinic_id, batch_type, len(rows), total, signed_by, user["id"], ts),
        )
        bid = cur.lastrowid
        for r in rows:
            res = db.execute(
                "UPDATE claims SET status=?, updated_at=? WHERE id=? AND status=?", (dst, ts, r["id"], src)
            )
            if res.rowcount != 1:
                db.rollback()
                return None
            db.execute(
                "INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)",
                (bid, r["id"], r["amount_cents"]),
            )
            add_tracking(r["id"], dst, user["id"], bid, batch_no)
        cname = db.execute("SELECT clinic_name FROM clinics WHERE id=?", (clinic_id,)).fetchone()["clinic_name"]
        verb = "sent documents for" if batch_type == "document_submission" else "confirmed payment received for"
        notify(
            NOTIF_FOR_BATCH[batch_type],
            clinic_id,
            "%s %s %d record(s), total $%.2f (%s)" % (cname, verb, len(rows), total / 100, batch_no),
            "batch",
            bid,
        )
        audit("batch." + batch_type, "batch", bid, "%s %s->%s n=%d" % (batch_no, src, dst, len(rows)))
        db.commit()
        return bid
    except Exception:
        db.rollback()
        raise


class Blocked(Exception):
    """A business rule stops the action; `key` is the i18n message for the person."""

    def __init__(self, key):
        super().__init__(key)
        self.key = key


def _begin(db):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")  # serialise writers: status check + update are one unit


def _money(cents):
    return "$%.2f" % (cents / 100)


def _clinic_msg(db, clinic_id, ntype, claim, text, ts):
    db.execute(
        "INSERT INTO clinic_notifications(clinic_id,type,claim_id,message,created_at) VALUES (?,?,?,?,?)",
        (clinic_id, ntype, claim["id"], "%s (%s): %s" % (claim["claim_no"], claim["patient_name"], text), ts),
    )


def _open_request(db, claim_id):
    return db.execute(
        "SELECT * FROM doc_requests WHERE claim_id=? AND fulfilled_at IS NULL ORDER BY id DESC LIMIT 1", (claim_id,)
    ).fetchone()


REVIEW_STEPS = {
    "received": ("Send", "Received"),
    "reject": ("Received", "Reject"),
    "to_acc": ("Received", "BringToAcc"),
    "from_finance": ("Settle", "BringFromFinance"),
}
METHOD_EN = {
    "cheque": "Cheque",
    "aba": "E-payment ABA Bank (USD)",
    "bank_transfer": "Bank transfer (other bank, USD)",
    "cash": "Cash",
}


def officer_review(user, claim_ids, action, reason=None):
    """Medical Claims Officer steps for one or many claims at once (all or nothing).

    received: Send -> Received | reject: Received -> Reject (reason) | to_acc: Received -> BringToAcc (payable amount confirmed; no open deduction or
    document request) | from_finance: Settle -> BringFromFinance (= payment done; the clinic is told).
    Returns the number of claims changed, or None when a claim is not in the required status (nothing is written). Raises Blocked."""
    src, dst = REVIEW_STEPS[action]
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids or len(ids) > 500:
        return None
    try:
        _begin(db)
        ts = now()
        for cid_ in ids:
            c = db.execute("SELECT * FROM claims WHERE id=? AND status=?", (cid_, src)).fetchone()
            if c is None:
                db.rollback()
                return None
            note = ""
            if action == "received":
                db.execute("UPDATE claims SET status=?, received_at=?, updated_at=? WHERE id=?", (dst, ts, ts, cid_))
                _clinic_msg(db, c["clinic_id"], "claim_received", c, "Hard documents received", ts)
            elif action == "reject":
                db.execute(
                    "UPDATE claims SET status=?, reject_reason=?, reviewed_by=?, updated_at=? WHERE id=?",
                    (dst, reason, user["id"], ts, cid_),
                )
                note = reason
                _clinic_msg(
                    db, c["clinic_id"], "claim_rejected", c, "Rejected · %s · you can edit and resubmit" % reason, ts
                )
            elif action == "to_acc":
                if c["deduct_status"] in ("awaiting", "disputed"):
                    raise Blocked("review_deduction_open")
                if _open_request(db, cid_):
                    raise Blocked("review_docs_open")
                payable = c["payable_cents"] if c["payable_cents"] is not None else c["amount_cents"]
                db.execute(
                    "UPDATE claims SET status=?, payable_cents=?, reviewed_by=?, updated_at=? WHERE id=?",
                    (dst, payable, user["id"], ts, cid_),
                )
                note = "payable %s" % _money(payable) + (
                    " (deducted %s)" % _money(c["amount_cents"] - payable) if payable != c["amount_cents"] else ""
                )
            else:
                paid = (
                    c["pay_amount_cents"]
                    if c["pay_amount_cents"] is not None
                    else (c["payable_cents"] or c["amount_cents"])
                )
                db.execute(
                    "UPDATE claims SET status=?, reviewed_by=?, updated_at=? WHERE id=?", (dst, user["id"], ts, cid_)
                )
                note = "%s · %s · %s" % (
                    _money(paid),
                    METHOD_EN.get(c["pay_method"], c["pay_method"] or ""),
                    c["pay_ref"] or "",
                )
                _clinic_msg(db, c["clinic_id"], "claim_payment_done", c, "Payment done · %s" % note, ts)
            add_tracking(cid_, dst, user["id"], None, note)
            audit("claim." + action, "claim", cid_, note[:200])
        db.commit()
        return len(ids)
    except Exception:
        db.rollback()
        raise


def propose_deduction(user, claim_id, payable_cents, reason):
    """Officer: only part of the bill is payable (e.g. 200 billed, 196 covered: Covid test not in the policy). The clinic must confirm it
    before the claim can be brought to Accounts. Allowed while Received, with no deduction open yet (or after the clinic disputed it)."""
    db = get_db()
    try:
        _begin(db)
        c = db.execute("SELECT * FROM claims WHERE id=? AND status='Received'", (claim_id,)).fetchone()
        if c is None or c["deduct_status"] in ("awaiting", "confirmed"):
            db.rollback()
            return None
        if not 0 < payable_cents < c["amount_cents"] or len(reason) < 3:
            db.rollback()
            raise Blocked("deduct_err")
        ts = now()
        db.execute(
            "UPDATE claims SET payable_cents=?, deduct_reason=?, deduct_status='awaiting', deduct_note=NULL, updated_at=? WHERE id=?",
            (payable_cents, reason, ts, claim_id),
        )
        ded = c["amount_cents"] - payable_cents
        add_tracking(
            claim_id,
            "Received",
            user["id"],
            None,
            "Deduction proposed: %s not payable (%s) - payable %s" % (_money(ded), reason, _money(payable_cents)),
        )
        _clinic_msg(
            db,
            c["clinic_id"],
            "claim_deduction",
            c,
            "Billed %s, payable %s, deducted %s (%s). Please confirm or dispute."
            % (_money(c["amount_cents"]), _money(payable_cents), _money(ded), reason),
            ts,
        )
        audit("claim.deduct", "claim", claim_id, "%s: %s" % (_money(ded), reason[:150]))
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def cancel_deduction(user, claim_id):
    """Officer drops the deduction (e.g. after the clinic disputed it): the full bill is payable again."""
    db = get_db()
    try:
        _begin(db)
        c = db.execute(
            "SELECT * FROM claims WHERE id=? AND status='Received' AND deduct_status IN ('awaiting','disputed','confirmed')",
            (claim_id,),
        ).fetchone()
        if c is None:
            db.rollback()
            return None
        ts = now()
        db.execute(
            "UPDATE claims SET payable_cents=NULL, deduct_reason=NULL, deduct_status=NULL, deduct_note=NULL, updated_at=? WHERE id=?",
            (ts, claim_id),
        )
        add_tracking(claim_id, "Received", user["id"], None, "Deduction cancelled - full amount payable")
        _clinic_msg(
            db,
            c["clinic_id"],
            "claim_deduction",
            c,
            "Deduction cancelled. The full amount %s is payable." % _money(c["amount_cents"]),
            ts,
        )
        audit("claim.deduct_cancel", "claim", claim_id)
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def request_documents(user, claim_id, message):
    """Officer asks the clinic for more documents on a claim that is Send or Received."""
    db = get_db()
    message = (message or "").strip()[:300]
    if len(message) < 3:
        raise Blocked("docreq_msg_required")
    try:
        _begin(db)
        c = db.execute("SELECT * FROM claims WHERE id=? AND status IN ('Send','Received')", (claim_id,)).fetchone()
        if c is None:
            db.rollback()
            return None
        if _open_request(db, claim_id):
            db.rollback()
            raise Blocked("docreq_open")
        ts = now()
        db.execute(
            "INSERT INTO doc_requests(claim_id,message,requested_by,requested_at) VALUES (?,?,?,?)",
            (claim_id, message, user["id"], ts),
        )
        add_tracking(claim_id, c["status"], user["id"], None, "Documents requested: %s" % message)
        _clinic_msg(db, c["clinic_id"], "claim_doc_request", c, "Please add documents: %s" % message, ts)
        audit("claim.request_docs", "claim", claim_id, message[:150])
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def clinic_reply_deduction(clinic_id, user, claim_id, decision, comment=""):
    """Clinic confirms or disputes the officer's deduction. Dispute needs a comment and sends the claim back to the officer."""
    db = get_db()
    comment = (comment or "").strip()[:300]
    if decision == "dispute" and len(comment) < 3:
        raise Blocked("dispute_comment_required")
    try:
        _begin(db)
        c = db.execute(
            "SELECT * FROM claims WHERE id=? AND clinic_id=? AND status='Received' AND deduct_status='awaiting'",
            (claim_id, clinic_id),
        ).fetchone()
        if c is None:
            db.rollback()
            return None
        ts = now()
        status = "confirmed" if decision == "confirm" else "disputed"
        db.execute(
            "UPDATE claims SET deduct_status=?, deduct_note=?, updated_at=? WHERE id=?",
            (status, comment or None, ts, claim_id),
        )
        txt = (
            "Clinic confirmed the deduction" if decision == "confirm" else "Clinic disputed the deduction: %s" % comment
        )
        add_tracking(claim_id, "Received", user["id"], None, txt)
        notify(
            "deduction_confirmed" if decision == "confirm" else "deduction_disputed",
            clinic_id,
            "%s (%s): %s" % (c["claim_no"], c["patient_name"], txt),
            "claim",
            claim_id,
        )
        audit("claim.deduct_" + status, "claim", claim_id, comment[:150])
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def documents_added(clinic_id, user, claim_id, note, n_files):
    """After the clinic uploaded files for an open request: close the request and tell the officer."""
    db = get_db()
    c = db.execute(
        "SELECT * FROM claims WHERE id=? AND clinic_id=? AND status IN ('Send','Received')", (claim_id, clinic_id)
    ).fetchone()
    req = _open_request(db, claim_id) if c else None
    if c is None or req is None:
        return None
    ts = now()
    note = (note or "").strip()[:300]
    db.execute(
        "UPDATE doc_requests SET fulfilled_at=?, fulfilled_by=?, reply_note=? WHERE id=?",
        (ts, user["id"], note or None, req["id"]),
    )
    add_tracking(
        claim_id,
        c["status"],
        user["id"],
        None,
        "Documents added (%d file(s))%s" % (n_files, " - " + note if note else ""),
    )
    notify(
        "document_added",
        clinic_id,
        "%s (%s): clinic added %d document(s)" % (c["claim_no"], c["patient_name"], n_files),
        "claim",
        claim_id,
    )
    audit("claim.docs_added", "claim", claim_id, "%d file(s)" % n_files)
    return True


def finance_settle(user, claim_ids, settle_date, method, ref):
    """Finance: BringToAcc -> Settle for one or many claims, with the account settle date, payment method and cheque no. / transaction reference."""
    if method not in PAY_METHODS:
        raise Blocked("settle_err")
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids or len(ids) > 500:
        return None
    try:
        _begin(db)
        ts = now()
        for cid_ in ids:
            c = db.execute("SELECT * FROM claims WHERE id=? AND status='BringToAcc'", (cid_,)).fetchone()
            if c is None:
                db.rollback()
                return None
            paid = c["payable_cents"] if c["payable_cents"] is not None else c["amount_cents"]
            db.execute(
                "UPDATE claims SET status='Settle', pay_date=?, pay_method=?, pay_ref=?, pay_amount_cents=?, settled_by=?, updated_at=? WHERE id=?",
                (settle_date, method, ref, paid, user["id"], ts, cid_),
            )
            note = "%s · %s · %s · %s" % (settle_date, METHOD_EN[method], ref, _money(paid))
            add_tracking(cid_, "Settle", user["id"], None, note)
            audit("claim.settle", "claim", cid_, note[:200])
        db.commit()
        return len(ids)
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------- analytics
def _where(clinic_id=None, year=None):
    cond, args = ["1=1"], []
    if clinic_id:
        cond.append("c.clinic_id=?")
        args.append(clinic_id)
    if year:
        cond.append("substr(c.admit_date,1,4)=?")
        args.append(str(year))
    return " AND ".join(cond), args


def analytics(clinic_id=None, year=None, extra=None):
    """extra = (sql condition, args) from the Data Analysis filters."""
    year = year if year and re.fullmatch(r"\d{4}", str(year)) else None
    w, a = _where(clinic_id, year)
    if extra:
        w, a = w + " AND " + extra[0], a + list(extra[1])
    out = {}
    tot = {
        r["status"]: (r["n"], r["s"])
        for r in q(
            f"SELECT status, COUNT(*) n, COALESCE(SUM(amount_cents),0) s FROM claims c WHERE {w} GROUP BY status", a
        )
    }
    out["status"] = {s: {"count": tot.get(s, (0, 0))[0], "cents": tot.get(s, (0, 0))[1]} for s in STATUSES}
    out["total_cents"] = sum(v["cents"] for v in out["status"].values())
    out["total_count"] = sum(v["count"] for v in out["status"].values())
    out["reserve_cents"] = sum(
        out["status"][k]["cents"] for k in ("Pending", "Send", "Received", "BringToAcc", "Settle", "BringFromFinance")
    )  # not paid yet, not rejected
    out["avg_cents"] = out["total_cents"] // out["total_count"] if out["total_count"] else 0

    months = {}
    for r in q(
        f"SELECT substr(admit_date,1,7) m, status, SUM(amount_cents) s FROM claims c WHERE {w} GROUP BY m, status ORDER BY m",
        a,
    ):
        months.setdefault(r["m"], {k: 0 for k in STATUSES})[r["status"]] = r["s"]
    keys = sorted(months)[-12:]
    out["monthly"] = {
        "labels": keys,
        "series": [{"name": s, "values": [round(months[k][s] / 100, 2) for k in keys]} for s in STATUSES],
    }

    def group(col, limit=8, join=""):
        return [
            {"label": r["k"], "value": round(r["s"] / 100, 2), "count": r["n"]}
            for r in q(
                f"SELECT {col} k, COUNT(*) n, SUM(c.amount_cents) s FROM claims c {join} WHERE {w} GROUP BY k ORDER BY s DESC LIMIT {limit}",
                a,
            )
        ]

    out["by_type"] = group("c.claim_type")
    out["by_insured"] = group("c.insured_name")
    out["by_diagnosis"] = group("c.diagnosis", 6)
    out["by_gender"] = group("c.gender", 3)
    out["by_location"] = group("cl.city_province", 8, "JOIN clinics cl ON cl.id=c.clinic_id")

    out["clinic_stats"] = [
        dict(r)
        for r in q(
            f"""SELECT cl.id, cl.clinic_code, cl.clinic_name, cl.city_province, COUNT(c.id) n,
            COALESCE(SUM(CASE WHEN c.status='Pending' THEN c.amount_cents END),0) pending,
            COALESCE(SUM(CASE WHEN c.status IN ('Send','Received','BringToAcc','Settle','BringFromFinance') THEN c.amount_cents END),0) outstanding,
            COALESCE(SUM(CASE WHEN c.status='Reject' THEN c.amount_cents END),0) rejected,
            COALESCE(SUM(CASE WHEN c.status='Paid' THEN c.amount_cents END),0) paid
            FROM clinics cl LEFT JOIN claims c ON c.clinic_id=cl.id
            {"AND substr(c.admit_date,1,4)=?" if year else ""}
            {"WHERE cl.id=?" if clinic_id else ""}
            GROUP BY cl.id ORDER BY (pending+outstanding) DESC""",
            ([str(year)] if year else []) + ([clinic_id] if clinic_id else []),
        )
    ]

    out["aging"] = q(
        f"SELECT COUNT(*) n FROM claims c WHERE {w} AND c.status='Pending' AND c.created_at < datetime('now','+7 hours','-30 days')",
        a,
        one=True,
    )["n"]
    r = q(
        f"""SELECT AVG(julianday(p.action_date)-julianday(o.action_date)) d FROM claims c
              JOIN claim_trackings o ON o.claim_id=c.id AND o.status='Send'
              JOIN claim_trackings p ON p.claim_id=c.id AND p.status='Paid' WHERE {w}""",
        a,
        one=True,
    )
    out["avg_settle_days"] = round(r["d"], 1) if r["d"] is not None else None
    yw, ya = _where(clinic_id)
    out["years"] = [
        r["y"] for r in q(f"SELECT DISTINCT substr(c.admit_date,1,4) y FROM claims c WHERE {yw} ORDER BY y DESC", ya)
    ]
    return out
