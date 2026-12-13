"""Clinic Admin area. Every query is scoped by g.user['clinic_id'] (row-level isolation)."""

import csv
import io
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import services
from .core import (
    CLAIM_TYPES,
    PHONE_RE,
    STATUS_LABEL,
    STATUSES,
    TZ,
    audit,
    csv_safe,
    flash_t,
    get_db,
    like,
    login_required,
    now,
    order_by,
    page_arg,
    paginate,
    parse_amount,
    parse_period,
    q,
    to_id,
    today,
    valid_date,
)
from .members import check_card, policy_state
from .members import source as member_source
from .services import Blocked, analytics, create_claim, make_batch, update_claim
from .views_common import render_slip, save_uploads

bp = Blueprint("clinic", __name__, url_prefix="/clinic")

PATIENT_SORT = {
    "id": "id",
    "patient": "patient_name COLLATE NOCASE",
    "admit": "admit_date",
    "amount": "amount_cents",
    "status": "status",
    "insured": "insured_name COLLATE NOCASE",
}


@bp.before_request
@login_required("clinic_admin")
def _guard():
    pass


def cid():
    return g.user["clinic_id"]


# ------------------------------------------------------------ Tracking: insured + beneficiary lookup and card check
def _insured_public(i):
    return dict(id=i["id"], full_name=i["full_name"], holder_type=i["holder_type"])


def _policy_public(p):
    st = policy_state(p)
    return dict(
        id=p["id"],
        type_name=p["type_name"],
        category=p["category"],
        plan=p["plan_name"],
        period_start=p["period_start"],
        period_end=p["period_end"],
        status=p["status"],
        state=st,
        policy_tail=p["policy_no"][-4:],
    )  # the full number is never sent: the clinic must read it from the card


@bp.route("/lookup/insureds")
def lookup_insureds():
    s = request.args.get("q", "").strip()[:60]
    rows = [_insured_public(i) for i in member_source().search_insureds(s)] if len(s) >= 2 else []
    return jsonify(rows=rows, source=member_source().name)


@bp.route("/lookup/insureds/<id:insured_id>")
def lookup_insured(insured_id):
    i = member_source().get_insured(insured_id)
    if i is None:
        abort(404)
    ben = [
        dict(
            id=b["id"],
            full_name=b["full_name"],
            birth_date=b["birth_date"],
            gender=b["gender"],
            relationship=b["relationship"],
            n_policies=b["n_policies"],
        )
        for b in member_source().beneficiaries_of(insured_id)
    ]
    return jsonify(insured=_insured_public(i), beneficiaries=ben)


@bp.route("/lookup/beneficiaries/<id:beneficiary_id>")
def lookup_beneficiary(beneficiary_id):
    src = member_source()
    b = src.get_beneficiary(beneficiary_id)
    if b is None:
        abort(404)
    pols = [_policy_public(p) for p in src.policies_of_beneficiary(beneficiary_id)]
    hist = q(
        """SELECT id, claim_no, claim_type, diagnosis, admit_date, status FROM claims
                WHERE clinic_id=? AND member_id=? ORDER BY id DESC LIMIT 10""",
        (cid(), beneficiary_id),
    )
    return jsonify(
        beneficiary=dict(
            id=b["id"],
            full_name=b["full_name"],
            birth_date=b["birth_date"],
            gender=b["gender"],
            relationship=b["relationship"],
            insured_name=b["insured_name"],
        ),
        policies=pols,
        history=[dict(h) for h in hist],
    )


@bp.route("/verify-card", methods=["POST"])
def verify_card():
    """The clinic types the policy number printed on the patient's card; it must be one of the policies covering the selected beneficiary."""
    d = request.get_json(silent=True)
    d = d if isinstance(d, dict) else {}
    bid, entered = to_id(d.get("beneficiary_id")), str(d.get("policy_no", "")).strip()
    if bid is None or not 3 <= len(entered) <= 40:
        return jsonify(error="invalid_field"), 422
    db = get_db()
    since = (datetime.now(TZ) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    if (
        db.execute(
            "SELECT COUNT(*) FROM card_verifications WHERE user_id=? AND result!='valid' AND checked_at>=?",
            (g.user["id"], since),
        ).fetchone()[0]
        >= 10
    ):
        return jsonify(error="too_many_attempts"), 429  # stops guessing policy numbers
    src = member_source()
    b = src.get_beneficiary(bid)
    result, pol = check_card(b, src.policies_of_beneficiary(bid) if b else [], entered)
    cur = db.execute(
        """INSERT INTO card_verifications(clinic_id,user_id,insured_id,member_id,policy_id,policy_entered,result,source,checked_at)
                        VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            cid(),
            g.user["id"],
            b["insured_id"] if b else None,
            b["id"] if b else None,
            pol["id"] if pol else None,
            entered,
            result,
            src.name,
            now(),
        ),
    )
    audit("card.verify", "card_verification", cur.lastrowid, result)
    db.commit()
    return jsonify(
        result=result,
        verification_id=cur.lastrowid if result == "valid" else None,
        policy_id=pol["id"] if pol else None,
        new_url=url_for("clinic.claim_new", v=cur.lastrowid) if result == "valid" else None,
    )


@bp.route("/tracking")
def tracking():
    """Search by Insured name (policy holder), by Beneficiary name (the patient), or both. Every matching policy is listed
    so the clinic can compare it with the patient's card, then press New Record."""
    src = member_source()
    ins_q, ben_q = request.args.get("insured", "").strip()[:60], request.args.get("beneficiary", "").strip()[:60]
    searched = bool(ins_q or ben_q)
    too_short = searched and any(x and len(x) < 2 for x in (ins_q, ben_q))
    rows_ = []
    if searched and not too_short:
        for r in src.search_coverage(ins_q, ben_q):
            rows_.append(dict(r, state=policy_state(r)))
    recent = []
    for r in q("""SELECT * FROM card_verifications WHERE clinic_id=? ORDER BY id DESC LIMIT 10""", (cid(),)):
        b = src.get_beneficiary(r["member_id"]) if r["member_id"] else None
        recent.append(dict(r, name=b["full_name"] if b else "—", insured=b["insured_name"] if b else "—"))
    return render_template(
        "clinic/tracking.html",
        recent=recent,
        rows=rows_,
        searched=searched,
        too_short=too_short,
        ins_q=ins_q,
        ben_q=ben_q,
    )


@bp.route("/tracking/new", methods=["POST"])
def tracking_new():
    """New Record button on a policy row: records the card check (the clinic compared the row with the card) and opens the New Claim Record form."""
    bid, pid = to_id(request.form.get("beneficiary_id")), to_id(request.form.get("policy_id"))
    src = member_source()
    b, pol = (src.get_beneficiary(bid) if bid else None), (src.get_policy(pid) if pid else None)
    if b is None or pol is None or not src.covers(pid, bid):
        flash_t("card_not_verified", "err")
        return redirect(url_for("clinic.tracking"))
    st = policy_state(pol)
    result = "valid" if st == "active" else st
    cur = get_db().execute(
        """INSERT INTO card_verifications(clinic_id,user_id,insured_id,member_id,policy_id,policy_entered,result,source,checked_at)
                              VALUES (?,?,?,?,?,?,?,?,?)""",
        (cid(), g.user["id"], b["insured_id"], b["id"], pol["id"], pol["policy_no"], result, src.name, now()),
    )
    audit("card.verify", "card_verification", cur.lastrowid, result)
    get_db().commit()
    if result != "valid":
        flash_t("card_" + result, "err")
        return redirect(url_for("clinic.tracking", insured=b["insured_name"], beneficiary=b["full_name"]))
    return redirect(url_for("clinic.claim_new", v=cur.lastrowid))


# ------------------------------------------------------------ patient list
@bp.route("/patients")
def patients():
    a = request.args
    where, args = ["clinic_id=?"], [cid()]
    if a.get("status") in STATUSES:
        where.append("status=?")
        args.append(a["status"])
    s = a.get("s", "").strip()[:100]
    if s:
        where.append("(patient_name LIKE ? ESCAPE '\\' OR claim_no LIKE ? ESCAPE '\\' OR CAST(id AS TEXT)=?)")
        args += [like(s), like(s), s]
    w = " AND ".join(where)
    order, sort, direction = order_by(PATIENT_SORT)
    pg = paginate(q(f"SELECT COUNT(*) n FROM claims WHERE {w}", args, one=True)["n"], page_arg())
    rows = q(f"SELECT * FROM claims WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?", (*args, pg["per_page"], pg["offset"]))
    return render_template("clinic/patients.html", rows=rows, pg=pg, args=a, sort=sort, dir=direction)


# ------------------------------------------------------------ create / edit
def _read_claim_form():
    f = {
        k: request.form.get(k, "").strip()
        for k in ("diagnosis", "claim_type", "contact_number", "admit_date", "discharge_date", "amount", "remark")
    }
    errs = {}
    if not f["diagnosis"]:
        errs["diagnosis"] = "err_required"
    elif len(f["diagnosis"]) > 200:
        errs["diagnosis"] = "err_too_long"
    if f["claim_type"] not in CLAIM_TYPES:
        errs["claim_type"] = "err_type"
    try:
        f["amount_cents"] = parse_amount(f["amount"])
    except ValueError:
        errs["amount"] = "err_amount"
    if not PHONE_RE.match(f["contact_number"]):
        errs["contact_number"] = "err_phone"
    if not valid_date(f["admit_date"]):
        errs["admit_date"] = "err_date"
    elif f["admit_date"] > today():
        errs["admit_date"] = "admit_future"
    if f["discharge_date"] and (not valid_date(f["discharge_date"]) or f["discharge_date"] < f["admit_date"]):
        errs["discharge_date"] = "err_discharge"
    f["remark"] = f["remark"][:1000] or None
    return f, errs


def _usable_verification(vid):
    """(verification row, error key). A card check can start one record, within an hour, once."""
    ver = q("SELECT * FROM card_verifications WHERE id=? AND clinic_id=?", (vid, cid()), one=True) if vid else None
    if ver is None or ver["result"] != "valid" or not ver["policy_id"]:
        return None, "card_not_verified"
    if ver["checked_at"] < (datetime.now(TZ) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"):
        return None, "verification_old"
    if q("SELECT 1 FROM claims WHERE card_verification_id=?", (ver["id"],), one=True):
        return None, "verification_used"
    return ver, None


def _picked(ben, pol):
    """Patient summary shown above the form after the card was verified (also when the form is shown again after an error)."""
    return dict(
        rows=[
            ("patient_name", ben["full_name"]),
            ("birth_date", ben["birth_date"]),
            ("relationship", ben["relationship"]),
            ("insured_name", ben["insured_name"]),
            ("policy_type", pol["type_name"]),
            ("plan", pol["plan_name"]),
            ("policy_no", pol["policy_no"]),
            ("policy_period", "%s → %s" % (pol["period_start"], pol["period_end"])),
        ]
    )


@bp.route("/patients/new", methods=["GET", "POST"])
def claim_new():
    vid = to_id(request.form.get("verification_id") if request.method == "POST" else request.args.get("v"))
    ver, why = _usable_verification(vid)
    if why:
        flash_t(why, "err")
        return redirect(url_for("clinic.tracking"))
    src = member_source()
    ben, pol = src.get_beneficiary(ver["member_id"]), src.get_policy(ver["policy_id"])
    if ben is None or pol is None:
        flash_t("card_not_verified", "err")
        return redirect(url_for("clinic.tracking"))
    f, errs, picked = {}, {}, _picked(ben, pol)
    if request.method == "POST":
        f, errs = _read_claim_form()
        adm = f["admit_date"]
        if not errs and adm < ben["birth_date"]:
            errs["admit_date"] = "err_date"  # cannot be treated before birth (also keeps the age CHECK valid)
        if errs:
            flash_t("invalid_field", "err")
        elif not pol["period_start"] <= adm <= pol["period_end"]:
            errs["admit_date"] = "admit_outside_period"
            flash_t("admit_outside_period", "err")
        elif q(
            """SELECT 1 FROM claims WHERE clinic_id=? AND member_id=? AND admit_date=? AND claim_type=? AND amount_cents=?
                  AND diagnosis=? COLLATE NOCASE""",
            (cid(), ben["id"], adm, f["claim_type"], f["amount_cents"], f["diagnosis"]),
            one=True,
        ):
            flash_t("dup_claim", "err")
        else:
            born = ben["birth_date"]
            f.update(
                member_id=ben["id"],
                insured_id=ben["insured_id"],
                policy_id=pol["id"],
                policy_type=pol["type_name"],
                company_name=None,
                insured_name=ben["insured_name"],
                patient_name=ben["full_name"],
                gender=ben["gender"],
                birth_date=born,
                policy_no=pol["policy_no"],
                card_verification_id=ver["id"],
                age=int(adm[:4]) - int(born[:4]) - (1 if adm[5:] < born[5:] else 0),
            )
            db, written = get_db(), []
            try:
                claim_id = create_claim(cid(), g.user, f)
                bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"), written)
                db.commit()
            except Exception as e:
                db.rollback()
                for p in written:  # do not leave files of a record that was not saved
                    p.unlink(missing_ok=True)
                if isinstance(e, sqlite3.IntegrityError) and "card_verification_id" in str(e):
                    flash_t("verification_used", "err")  # two clicks / two tabs used the same card check at once
                    return redirect(url_for("clinic.tracking"))
                raise
            flash_t("record_saved")
            if bad:
                flash_t("file_rejected", "err")
                flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    return render_template(
        "clinic/claim_form.html",
        f=f,
        errs=errs,
        edit=False,
        files=[],
        picked=picked,
        ver_id=ver["id"],
        period=(pol["period_start"], pol["period_end"]),
    )


@bp.route("/patients/<id:claim_id>/edit", methods=["GET", "POST"])
def claim_edit(claim_id):
    c = q("SELECT * FROM claims WHERE id=? AND clinic_id=?", (claim_id, cid()), one=True)
    if c is None:
        abort(404)
    if c["status"] not in (
        "Pending",
        "Reject",
    ):  # a rejected claim can be edited and resubmitted (back to Pending, same number)
        flash_t("only_pending_edit", "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    f, errs = dict(c), {}
    f["amount"] = "%.2f" % (c["amount_cents"] / 100)
    if request.method == "POST":
        f, errs = _read_claim_form()
        m = (
            member_source().get_policy(c["policy_id"]) if c["policy_id"] else None
        )  # legacy rows have no policy: no coverage check
        if not errs and m and not m["period_start"] <= f["admit_date"] <= m["period_end"]:
            errs["admit_date"] = "member_expired"
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            if not update_claim(claim_id, f, g.user["id"]):
                db.rollback()
                flash_t("only_pending_edit", "err")
                return redirect(url_for("common.claim_detail", claim_id=claim_id))
            written = []
            try:
                bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"), written)
                db.commit()
            except Exception:
                db.rollback()
                for p in written:
                    p.unlink(missing_ok=True)
                raise
            flash_t("record_resubmitted" if c["status"] == "Reject" else "record_saved")
            if bad:
                flash_t("file_rejected", "err")
                flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    files = q("SELECT * FROM claim_files WHERE claim_id=?", (claim_id,))
    return render_template(
        "clinic/claim_form.html", f=f, errs=errs, edit=True, files=files, claim=c, picked=None, ver_id=""
    )


@bp.route("/files/<id:file_id>/delete", methods=["POST"])
def file_delete(file_id):
    """Remove a wrongly uploaded file — only while the record is Pending or Rejected and only from the clinic's own records."""
    f = q(
        """SELECT f.*, c.status FROM claim_files f JOIN claims c ON c.id=f.claim_id WHERE f.id=? AND c.clinic_id=?""",
        (file_id, cid()),
        one=True,
    )
    if f is None:
        abort(404)
    if f["status"] not in ("Pending", "Reject"):
        flash_t("only_pending_edit", "err")
    else:
        db = get_db()
        db.execute("DELETE FROM claim_files WHERE id=?", (file_id,))
        audit("file.delete", "claim", f["claim_id"], f["original_name"])
        db.commit()
        Path(current_app.config["UPLOAD_DIR"], f["stored_name"]).unlink(missing_ok=True)
        flash_t("file_removed")
    return redirect(url_for("clinic.claim_edit", claim_id=f["claim_id"]))


# ------------------------------------------------------------ answers to the Medical Claims Officer
@bp.route("/patients/<id:claim_id>/deduction", methods=["POST"])
def deduction_reply(claim_id):
    decision = request.form.get("decision")
    if decision not in ("confirm", "dispute"):
        abort(400)
    try:
        ok = services.clinic_reply_deduction(cid(), g.user, claim_id, decision, request.form.get("comment", ""))
    except Blocked as e:
        flash_t(e.key, "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    flash_t(
        ("deduct_confirmed" if decision == "confirm" else "deduct_disputed") if ok else "review_conflict",
        "ok" if ok else "err",
    )
    return redirect(url_for("common.claim_detail", claim_id=claim_id))


@bp.route("/patients/<id:claim_id>/documents", methods=["POST"])
def add_documents(claim_id):
    """The clinic answers a document request from the officer by adding files."""
    c = q("SELECT id, status FROM claims WHERE id=? AND clinic_id=?", (claim_id, cid()), one=True)
    if c is None:
        abort(404)
    db = get_db()
    before = q("SELECT COUNT(*) n FROM claim_files WHERE claim_id=?", (claim_id,), one=True)["n"]
    written = []
    try:
        bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"), written)
        n = q("SELECT COUNT(*) n FROM claim_files WHERE claim_id=?", (claim_id,), one=True)["n"] - before
        ok = n > 0 and services.documents_added(cid(), g.user, claim_id, request.form.get("note", ""), n)
        if not ok:
            raise _NoDocs()
        db.commit()
    except _NoDocs:
        db.rollback()
        for p in written:
            p.unlink(missing_ok=True)
        flash_t("docs_none" if not bad else "file_rejected", "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    except Exception:
        db.rollback()
        for p in written:
            p.unlink(missing_ok=True)
        raise
    flash_t("docs_added")
    if bad:
        flash_t("file_rejected", "err")
        flash(("err", ", ".join(bad)))
    return redirect(url_for("common.claim_detail", claim_id=claim_id))


class _NoDocs(Exception):
    pass


# ------------------------------------------------------------ batches
def _batch_page(kind):
    status = "Pending" if kind == "document_submission" else "BringFromFinance"
    s = request.args.get("s", "").strip()[:100]
    where, args = ["clinic_id=?", "status=?"], [cid(), status]
    if s:
        where.append("(patient_name LIKE ? ESCAPE '\\' OR claim_no LIKE ? ESCAPE '\\')")
        args += [like(s)] * 2
    rows = q(f"SELECT * FROM claims WHERE {' AND '.join(where)} ORDER BY admit_date, id", args)
    if (
        kind == "payment_settlement"
    ):  # the clinic confirms the amount it is really paid (billed amount minus any confirmed deduction)
        rows = [
            dict(r, amount_cents=r["payable_cents"] if r["payable_cents"] is not None else r["amount_cents"])
            for r in rows
        ]
    return rows, s


def _batch_post(kind):
    ids = [to_id(i) for i in request.form.getlist("claim_id")]
    signed = request.form.get("signed_by", "").strip()[:100] or g.user["username"]
    if not ids or None in ids:
        flash_t("nothing_selected", "err")
        return None
    bid = make_batch(cid(), g.user, kind, ids, signed)
    if bid is None:
        flash_t("batch_conflict", "err")
        return None
    flash_t("batch_created")
    return redirect(url_for("clinic.slip", batch_id=bid))


@bp.route("/documents", methods=["GET", "POST"])
def documents():
    if request.method == "POST":
        r = _batch_post("document_submission")
        if r:
            return r
    rows, s = _batch_page("document_submission")
    return render_template("clinic/batch_select.html", rows=rows, s=s, kind="document_submission")


@bp.route("/payments", methods=["GET", "POST"])
def payments():
    if request.method == "POST":
        r = _batch_post("payment_settlement")
        if r:
            return r
    rows, s = _batch_page("payment_settlement")
    return render_template("clinic/batch_select.html", rows=rows, s=s, kind="payment_settlement")


BATCH_TYPES = ("document_submission", "payment_settlement")


def _batch_filters():
    """Transmittal History filters: type (documents / payments), date range of the slip, text in the batch number."""
    a = request.args
    where, args = ["b.clinic_id=?"], [cid()]
    if a.get("type") in BATCH_TYPES:
        where.append("b.batch_type=?")
        args.append(a["type"])
    if valid_date(a.get("from", "")):
        where.append("substr(b.created_at,1,10)>=?")
        args.append(a["from"])
    if valid_date(a.get("to", "")):
        where.append("substr(b.created_at,1,10)<=?")
        args.append(a["to"])
    s = a.get("s", "").strip()[:60]
    if s:
        where.append("b.batch_no LIKE ? ESCAPE '\\'")
        args.append(like(s))
    return " AND ".join(where), args


@bp.route("/batches")
def batches():
    w, a = _batch_filters()
    tot = q(f"SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) s FROM transmittal_batches b WHERE {w}", a, one=True)
    pg = paginate(tot["n"], page_arg())
    rows = q(
        f"SELECT b.* FROM transmittal_batches b WHERE {w} ORDER BY b.id DESC LIMIT ? OFFSET ?",
        (*a, pg["per_page"], pg["offset"]),
    )
    return render_template("clinic/batches.html", rows=rows, pg=pg, args=request.args, total_cents=tot["s"])


@bp.route("/batches/export.csv")
def batches_csv():
    """Report of the filtered transmittal history: one line per record on each slip."""
    w, a = _batch_filters()
    rows = q(
        f"""SELECT b.batch_no, b.batch_type, b.created_at, b.signed_by, c.claim_no, c.insured_name, c.patient_name, c.claim_type,
                 c.admit_date, bc.amount_cents FROM transmittal_batches b JOIN batch_claims bc ON bc.batch_id=b.id JOIN claims c ON c.id=bc.claim_id
                 WHERE {w} ORDER BY b.id DESC, c.patient_name COLLATE NOCASE""",
        a,
    )
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(
        [
            "Batch No",
            "Type",
            "Date",
            "Signed by",
            "Notice No",
            "Insured",
            "Patient",
            "Claim code",
            "Admit",
            "Amount USD",
        ]
    )
    for r in rows:
        wr.writerow(
            [
                csv_safe(v)
                for v in (
                    r["batch_no"],
                    "Documents" if r["batch_type"] == "document_submission" else "Payment",
                    r["created_at"],
                    r["signed_by"] or "",
                    r["claim_no"],
                    r["insured_name"],
                    r["patient_name"],
                    r["claim_type"],
                    r["admit_date"],
                    "%.2f" % (r["amount_cents"] / 100),
                )
            ]
        )
    audit("batches.export", detail=request.query_string.decode()[:200])
    get_db().commit()
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=transmittal_history.csv"},
    )


@bp.route("/batches/<id:batch_id>/slip")
def slip(batch_id):
    b = q("SELECT * FROM transmittal_batches WHERE id=? AND clinic_id=?", (batch_id, cid()), one=True)
    if b is None:
        abort(404)
    return render_slip(b, url_for("clinic.batches"))


# ------------------------------------------------------------ Data Analysis: statistics + filters + Excel download
REPORT_LIMIT = 500
REPORT_BASIS = {"admit": "c.admit_date", "created": "substr(c.created_at,1,10)"}


def _scope():
    """Filters of the Data Analysis page: period (all/day/week/month/year), date basis, statuses, claim code, free text."""
    a = request.args
    kind, value = a.get("period", "all"), a.get("value", "")
    basis = a.get("basis", "admit")
    basis = basis if basis in REPORT_BASIS else "admit"
    start, end = "0000-01-01", "9999-12-31"
    if kind != "all":
        try:
            kind, value, start, end = parse_period(kind, value)
        except ValueError:
            flash_t("invalid_field", "err")
            kind, value = "all", ""
            start, end = "0000-01-01", "9999-12-31"
    chosen = [x for x in STATUSES if x in a.getlist("status")]
    ctype = a.get("type") if a.get("type") in CLAIM_TYPES else ""
    text = (a.get("s") or "").strip()[:60]
    where, args = ["%s BETWEEN ? AND ?" % REPORT_BASIS[basis]], [start, end]
    if chosen and len(chosen) < len(STATUSES):
        where.append("c.status IN (%s)" % ",".join("?" * len(chosen)))
        args += chosen
    if ctype:
        where.append("c.claim_type=?")
        args.append(ctype)
    if text:
        where.append(
            "(c.insured_name LIKE ? ESCAPE '\\' OR c.patient_name LIKE ? ESCAPE '\\' OR c.claim_no LIKE ? ESCAPE '\\')"
        )
        args += [like(text)] * 3
    return (
        dict(kind=kind, value=value, start=start, end=end, basis=basis, statuses=chosen, type=ctype, text=text),
        " AND ".join(where),
        args,
    )


@bp.route("/analysis")
def analysis():
    scope, w, a = _scope()
    d = analytics(cid(), None, extra=(w, a))
    rows = q(
        f"SELECT c.* FROM claims c WHERE c.clinic_id=? AND {w} ORDER BY c.admit_date DESC, c.id DESC LIMIT ?",
        (cid(), *a, REPORT_LIMIT),
    )
    return render_template(
        "clinic/analysis.html",
        d=d,
        scope=scope,
        rows=rows,
        truncated=d["total_count"] > REPORT_LIMIT,
        limit=REPORT_LIMIT,
        args=request.args,
    )


@bp.route("/analysis/export.xlsx")
def analysis_xlsx():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    scope, w, a = _scope()
    d = analytics(cid(), None, extra=(w, a))
    rows = q(
        f"""SELECT c.*,
        (SELECT b.batch_no FROM batch_claims bc JOIN transmittal_batches b ON b.id=bc.batch_id WHERE bc.claim_id=c.id AND b.batch_type='document_submission') doc_batch,
        (SELECT b.batch_no FROM batch_claims bc JOIN transmittal_batches b ON b.id=bc.batch_id WHERE bc.claim_id=c.id AND b.batch_type='payment_settlement') pay_batch
        FROM claims c WHERE c.clinic_id=? AND {w} ORDER BY c.admit_date, c.id""",
        (cid(), *a),
    )
    wb = Workbook()
    head, fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")

    def style(ws, widths):
        for c in ws[1]:
            c.font, c.fill, c.alignment = head, fill, Alignment(horizontal="center", vertical="center", wrap_text=True)
        for i, wd in enumerate(widths, 1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = wd
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Statistics"
    ws.append(["Status", "Records", "Amount USD", "Share of amount %"])
    for st in STATUSES:
        x = d["status"][st]
        ws.append(
            [
                STATUS_LABEL.get(st, st),
                x["count"],
                x["cents"] / 100,
                round(100 * x["cents"] / d["total_cents"], 1) if d["total_cents"] else 0,
            ]
        )
    ws.append(["Total", d["total_count"], d["total_cents"] / 100, 100 if d["total_cents"] else 0])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for r in ws.iter_rows(min_row=2, min_col=3, max_col=3, max_row=ws.max_row):
        r[0].number_format = "#,##0.00"
    style(ws, [28, 12, 16, 20])
    ws.append([])
    ws.append(
        [
            "Period",
            "All dates"
            if scope["kind"] == "all"
            else "%s %s (%s to %s)" % (scope["kind"], scope["value"], scope["start"], scope["end"]),
        ]
    )
    ws.append(["Date basis", scope["basis"]])
    ws.append(["Statuses", ", ".join(scope["statuses"]) or "all"])
    ws.append(["Claim code", scope["type"] or "all"])
    ws.append(["Search", csv_safe(scope["text"])])

    ws = wb.create_sheet("Records")
    ws.append(
        [
            "Notice No",
            "Insured",
            "Patient",
            "Birth date",
            "Sex",
            "Age",
            "Policy type",
            "Policy no",
            "Diagnosis",
            "Claim code",
            "Contact",
            "Admit",
            "Discharge",
            "Amount USD",
            "Status",
            "Payment date",
            "Amount paid USD",
            "Payment reference",
            "Reject reason",
            "Record created",
            "Document batch",
            "Payment batch",
            "Remark",
            "Payable USD",
            "Deduction reason",
            "Payment method",
        ]
    )
    for r in rows:
        ws.append(
            [
                csv_safe(v) if isinstance(v, str) else v
                for v in (
                    r["claim_no"],
                    r["insured_name"],
                    r["patient_name"],
                    r["birth_date"] or "",
                    r["gender"],
                    r["age"],
                    r["policy_type"] or "",
                    r["policy_no"] or "",
                    r["diagnosis"],
                    r["claim_type"],
                    r["contact_number"],
                    r["admit_date"],
                    r["discharge_date"] or "",
                    r["amount_cents"] / 100,
                    STATUS_LABEL.get(r["status"], r["status"]),
                    r["pay_date"] or "",
                    (r["pay_amount_cents"] / 100) if r["pay_amount_cents"] is not None else "",
                    r["pay_ref"] or "",
                    r["reject_reason"] or "",
                    r["created_at"],
                    r["doc_batch"] or "",
                    r["pay_batch"] or "",
                    r["remark"] or "",
                    (r["payable_cents"] / 100) if r["payable_cents"] is not None else "",
                    r["deduct_reason"] or "",
                    r["pay_method"] or "",
                )
            ]
        )
    for col in (14, 17, 24):
        for r in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            r[0].number_format = "#,##0.00"
    style(ws, [18, 26, 22, 12, 8, 6, 22, 20, 26, 12, 14, 12, 12, 13, 18, 13, 15, 20, 30, 19, 16, 16, 24, 13, 28, 14])
    ws.auto_filter.ref = ws.dimensions
    out = io.BytesIO()
    wb.save(out)
    audit(
        "analysis.export",
        detail="%s %s (%s) %s"
        % (scope["kind"], scope["value"], scope["basis"], ",".join(scope["statuses"]) or "all statuses"),
    )
    get_db().commit()
    return Response(
        out.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=pccms_analysis_%s.xlsx" % today()},
    )


# ------------------------------------------------------------ messages from the Medical Claims Officer
@bp.route("/notifications")
def notifications():
    pg = paginate(
        q("SELECT COUNT(*) n FROM clinic_notifications WHERE clinic_id=?", (cid(),), one=True)["n"], page_arg(), 25
    )
    rows = q(
        "SELECT * FROM clinic_notifications WHERE clinic_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
        (cid(), pg["per_page"], pg["offset"]),
    )
    return render_template("clinic/notifications.html", rows=rows, pg=pg, args=request.args)


@bp.route("/notifications/read", methods=["POST"])
def notifications_read():
    get_db().execute("UPDATE clinic_notifications SET is_read=1 WHERE clinic_id=? AND is_read=0", (cid(),))
    get_db().commit()
    return redirect(url_for("clinic.notifications"))
