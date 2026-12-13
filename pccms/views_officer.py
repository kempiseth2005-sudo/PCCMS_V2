"""Medical Claims Officer area: clinics, patient list and review actions, deductions, document requests, notifications, dashboard, audit."""

import csv
import io
import secrets
import sqlite3
import string

from flask import Blueprint, Response, abort, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from . import services
from .core import (
    CLAIM_TYPES,
    EMAIL_RE,
    PHONE_RE,
    STATUS_LABEL,
    STATUSES,
    USERNAME_RE,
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
    password_problem,
    q,
    safe_next,
    to_id,
    valid_date,
)
from .mailer import queue_mail, send_pending
from .services import Blocked, analytics
from .services import officer_review as review_claims
from .views_auth import APPROVED_TTL_HOURS, reset_status
from .views_common import render_slip

bp = Blueprint("officer", __name__, url_prefix="/officer")

NOTIF_TYPES = (
    "record_created",
    "document_submitted",
    "payment_received",
    "password_request",
    "claim_resubmitted",
    "document_added",
    "deduction_confirmed",
    "deduction_disputed",
)
CLAIM_SORT = {
    "id": "c.id",
    "patient": "c.patient_name COLLATE NOCASE",
    "clinic": "cl.clinic_name COLLATE NOCASE",
    "admit": "c.admit_date",
    "amount": "c.amount_cents",
    "status": "c.status",
    "claim_no": "c.claim_no",
}
PRINT_LIMIT = 2000


@bp.before_request
@login_required("claims_officer")
def _guard():
    pass


def _clinic_arg():
    return to_id(request.args.get("clinic"))


def _clinic_options():
    return q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name")


# ------------------------------------------------------------ dashboard
@bp.route("/dashboard")
def dashboard():
    year = request.args.get("year") or None
    if year and not (year.isascii() and year.isdigit() and len(year) == 4):
        year = None  # same rule as analytics(): ignore a malformed year everywhere
    clinic_id = _clinic_arg()
    data = analytics(clinic_id, year)
    recent = q(
        """SELECT c.*, cl.clinic_name, cl.city_province FROM claims c JOIN clinics cl ON cl.id=c.clinic_id
                  WHERE (? IS NULL OR c.clinic_id=?) AND (? IS NULL OR substr(c.admit_date,1,4)=?)
                  ORDER BY c.id DESC LIMIT 10""",
        (clinic_id, clinic_id, year, year),
    )
    return render_template(
        "officer/dashboard.html",
        d=data,
        recent=recent,
        clinics=_clinic_options(),
        year=year,
        clinic_id=clinic_id,
        n_clinics=q("SELECT COUNT(*) n FROM clinics WHERE status='active'", one=True)["n"],
    )


# ------------------------------------------------------------ clinics
TEXT_FIELDS = (
    "clinic_name",
    "license_no",
    "tin",
    "address",
    "city_province",
    "contact_name",
    "contact_position",
    "bank_name",
    "bank_account_name",
    "bank_account_number",
)


def _clinic_form():
    f = {
        k: request.form.get(k, "").strip()
        for k in TEXT_FIELDS + ("contact_phone", "username", "email", "pw_mode", "password")
    }
    errs = {}
    for k in TEXT_FIELDS:
        if not f[k]:
            errs[k] = "err_required"
        elif len(f[k]) > 200:
            errs[k] = "err_too_long"
    if not PHONE_RE.match(f["contact_phone"]):
        errs["contact_phone"] = "err_phone"
    return f, errs


def _clinic_duplicates(f, errs, exclude_id=0):
    """Same name, licence number or TIN = the same clinic registered twice."""
    for col in ("clinic_name", "license_no", "tin"):
        if col not in errs and q(
            f"SELECT 1 FROM clinics WHERE {col}=? COLLATE NOCASE AND id!=?", (f[col], exclude_id), one=True
        ):
            errs[col] = "dup_clinic"
    if "dup_clinic" in errs.values():
        flash_t("dup_clinic", "err")


@bp.route("/clinics")
def clinics():
    s = request.args.get("s", "").strip()[:100]
    st = request.args.get("status", "")
    where, args = ["1=1"], []
    if s:
        where.append("(c.clinic_name LIKE ? ESCAPE '\\' OR c.clinic_code LIKE ? ESCAPE '\\')")
        args += [like(s)] * 2
    if st in ("active", "inactive"):
        where.append("c.status=?")
        args.append(st)
    w = " AND ".join(where)
    total = q(f"SELECT COUNT(*) n FROM clinics c WHERE {w}", args, one=True)["n"]
    pg = paginate(total, page_arg())
    rows = q(
        f"""SELECT c.*, (SELECT COUNT(*) FROM claims WHERE clinic_id=c.id) n_claims,
                 (SELECT COALESCE(SUM(amount_cents),0) FROM claims WHERE clinic_id=c.id AND status IN ('Pending','Send','Received','BringToAcc','Settle','BringFromFinance')) open_cents
                 FROM clinics c WHERE {w} ORDER BY c.clinic_code LIMIT ? OFFSET ?""",
        (*args, pg["per_page"], pg["offset"]),
    )
    return render_template("officer/clinics.html", rows=rows, pg=pg, s=s, st=st)


@bp.route("/clinics/new", methods=["GET", "POST"])
def clinic_new():
    f, errs = {"city_province": "Phnom Penh", "pw_mode": "manual"}, {}
    if request.method == "POST":
        f, errs = _clinic_form()
        if not USERNAME_RE.match(f["username"]):
            errs["username"] = "err_username"
        elif q("SELECT 1 FROM users WHERE username=?", (f["username"],), one=True):
            errs["username"] = "dup_username"
        if not EMAIL_RE.match(f["email"]) or len(f["email"]) > 200:
            errs["email"] = "err_email"
        elif q("SELECT 1 FROM users WHERE email=? COLLATE NOCASE AND role='clinic_admin'", (f["email"],), one=True):
            errs["email"] = "dup_email"
        _clinic_duplicates(f, errs)
        password = f["password"]
        if f["pw_mode"] == "auto":
            alphabet = string.ascii_letters + string.digits + "!@#$%"
            while True:
                password = "".join(secrets.choice(alphabet) for _ in range(14))
                if not password_problem(password):
                    break
        elif password_problem(password):
            errs["password"] = "err_password"
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            try:
                cur = db.execute(
                    """INSERT INTO clinics(clinic_code,clinic_name,license_no,tin,address,city_province,contact_name,contact_position,
                    contact_phone,bank_name,bank_account_name,bank_account_number,status,created_at) VALUES ('tmp'||?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?)""",
                    (
                        secrets.token_hex(4),
                        f["clinic_name"],
                        f["license_no"],
                        f["tin"],
                        f["address"],
                        f["city_province"],
                        f["contact_name"],
                        f["contact_position"],
                        f["contact_phone"],
                        f["bank_name"],
                        f["bank_account_name"],
                        f["bank_account_number"],
                        now(),
                    ),
                )
                cid = cur.lastrowid
                code = "PC-%04d" % cid
                db.execute("UPDATE clinics SET clinic_code=? WHERE id=?", (code, cid))
                force = 1 if request.form.get("force_change") else 0
                db.execute(
                    "INSERT INTO users(clinic_id,username,email,password_hash,role,force_password_change,created_at) VALUES (?,?,?,?, 'clinic_admin', ?, ?)",
                    (cid, f["username"], f["email"], generate_password_hash(password), force, now()),
                )
                if request.form.get("welcome"):
                    # The initial password is shown once on the next screen and is deliberately NOT stored here: this outbox is a
                    # plain database table, and a plaintext password in it would be readable by anyone with the database file.
                    body = (
                        "Welcome to PCCMS.\nClinic ID: %s\nUsername: %s\nInitial password: (given to you separately by the Medical Claims Department)\n%s\n"
                        "Please keep these credentials confidential."
                        % (code, f["username"], "You must change the password at first login." if force else "")
                    )
                    welcome = (
                        f["email"],
                        "Your PCCMS panel access",
                        body,
                        queue_mail(f["email"], "Your PCCMS panel access", body),
                    )
                audit("clinic.create", "clinic", cid, code)
                db.commit()
                if request.form.get("welcome"):
                    send_pending(welcome[3], *welcome[:3])
            except sqlite3.IntegrityError:  # someone registered the same clinic / username / e-mail a moment ago
                db.rollback()
                flash_t("dup_clinic", "err")
                errs = {"clinic_name": "dup_clinic"}
                return render_template("officer/clinic_form.html", f=f, errs=errs, edit=False)
            except Exception:
                db.rollback()
                raise
            return render_template(
                "officer/clinic_created.html",
                code=code,
                name=f["clinic_name"],
                username=f["username"],
                password=password,
                email=f["email"],
                force=force,
                mailed=bool(request.form.get("welcome")),
            )
    return render_template("officer/clinic_form.html", f=f, errs=errs, edit=False)


@bp.route("/clinics/<id:cid>/edit", methods=["GET", "POST"])
def clinic_edit(cid):
    c = q("SELECT * FROM clinics WHERE id=?", (cid,), one=True)
    if c is None:
        abort(404)
    f, errs = dict(c), {}
    if request.method == "POST":
        f, errs = _clinic_form()
        f["clinic_code"], f["id"], f["status"] = c["clinic_code"], cid, c["status"]
        _clinic_duplicates(f, errs, cid)
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            try:
                db.execute(
                    """UPDATE clinics SET clinic_name=?,license_no=?,tin=?,address=?,city_province=?,contact_name=?,contact_position=?,
                    contact_phone=?,bank_name=?,bank_account_name=?,bank_account_number=? WHERE id=?""",
                    (
                        f["clinic_name"],
                        f["license_no"],
                        f["tin"],
                        f["address"],
                        f["city_province"],
                        f["contact_name"],
                        f["contact_position"],
                        f["contact_phone"],
                        f["bank_name"],
                        f["bank_account_name"],
                        f["bank_account_number"],
                        cid,
                    ),
                )
                audit("clinic.update", "clinic", cid)
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                flash_t("dup_clinic", "err")
                return render_template("officer/clinic_form.html", f=f, errs={"clinic_name": "dup_clinic"}, edit=True)
            flash_t("clinic_updated")
            return redirect(url_for("officer.clinics"))
    return render_template("officer/clinic_form.html", f=f, errs=errs, edit=True)


@bp.route("/clinics/<id:cid>/toggle", methods=["POST"])
def clinic_toggle(cid):
    c = q("SELECT status FROM clinics WHERE id=?", (cid,), one=True)
    if c is None:
        abort(404)
    new = "inactive" if c["status"] == "active" else "active"
    get_db().execute("UPDATE clinics SET status=? WHERE id=?", (new, cid))
    audit("clinic." + new, "clinic", cid)
    get_db().commit()
    return redirect(url_for("officer.clinics"))


# ------------------------------------------------------------ patient information (all clinics)
def _claim_filters():
    a = request.args
    where, args = ["1=1"], []
    if _clinic_arg():
        where.append("c.clinic_id=?")
        args.append(_clinic_arg())
    if a.get("status") in STATUSES:
        where.append("c.status=?")
        args.append(a["status"])
    if a.get("type") in CLAIM_TYPES:
        where.append("c.claim_type=?")
        args.append(a["type"])
    if valid_date(a.get("from", "")):
        where.append("c.admit_date>=?")
        args.append(a["from"])
    if valid_date(a.get("to", "")):
        where.append("c.admit_date<=?")
        args.append(a["to"])
    s = a.get("s", "").strip()[:100]
    if s:
        where.append("""(c.patient_name LIKE ? ESCAPE '\\' OR c.claim_no LIKE ? ESCAPE '\\' OR c.insured_name LIKE ? ESCAPE '\\'
                        OR c.policy_no LIKE ? ESCAPE '\\' OR CAST(c.id AS TEXT)=?)""")
        args += [like(s)] * 4 + [s]
    return " AND ".join(where), args


@bp.route("/patients")
def patients():
    w, a = _claim_filters()
    total_row = q(f"SELECT COUNT(*) n, COALESCE(SUM(amount_cents),0) s FROM claims c WHERE {w}", a, one=True)
    pg = paginate(total_row["n"], page_arg())
    order, sort, direction = order_by(CLAIM_SORT)
    rows = q(
        f"""SELECT c.*, cl.clinic_name, (SELECT COUNT(*) FROM claim_files f WHERE f.claim_id=c.id) n_files
                 FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?""",
        (*a, pg["per_page"], pg["offset"]),
    )
    return render_template(
        "officer/patients.html",
        rows=rows,
        pg=pg,
        total_cents=total_row["s"],
        clinics=_clinic_options(),
        args=request.args,
        sort=sort,
        dir=direction,
    )


@bp.route("/patients/print")
def patients_print():
    w, a = _claim_filters()
    rows = q(
        f"""SELECT c.*, cl.clinic_name FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY cl.clinic_name, c.id LIMIT ?""",
        (*a, PRINT_LIMIT + 1),
    )
    truncated = len(rows) > PRINT_LIMIT
    rows = rows[:PRINT_LIMIT]
    audit("claims.print", detail=request.query_string.decode()[:200])
    get_db().commit()
    return render_template(
        "officer/patients_print.html",
        rows=rows,
        total=sum(r["amount_cents"] for r in rows),
        args=request.args,
        printed=now(),
        truncated=truncated,
        limit=PRINT_LIMIT,
    )


@bp.route("/patients/export.csv")
def patients_csv():
    w, a = _claim_filters()
    rows = q(
        f"""SELECT c.*, cl.clinic_name, cl.clinic_code FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY c.id""",
        a,
    )
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(
        [
            "Notice No",
            "Clinic ID",
            "Clinic",
            "Insured",
            "Patient",
            "Birth date",
            "Policy no",
            "Sex",
            "Age",
            "Diagnosis",
            "Claim code",
            "Admit",
            "Discharge",
            "Amount USD",
            "Status",
            "Payment date",
            "Amount paid USD",
            "Payment reference",
            "Reject reason",
            "Payable USD",
            "Deduction reason",
            "Payment method",
        ]
    )
    for r in rows:
        wr.writerow(
            [
                csv_safe(v)
                for v in (
                    r["claim_no"],
                    r["clinic_code"],
                    r["clinic_name"],
                    r["insured_name"],
                    r["patient_name"],
                    r["birth_date"] or "",
                    r["policy_no"] or "",
                    r["gender"],
                    r["age"],
                    r["diagnosis"],
                    r["claim_type"],
                    r["admit_date"],
                    r["discharge_date"] or "",
                    "%.2f" % (r["amount_cents"] / 100),
                    STATUS_LABEL.get(r["status"], r["status"]),
                    r["pay_date"] or "",
                    "%.2f" % (r["pay_amount_cents"] / 100) if r["pay_amount_cents"] else "",
                    r["pay_ref"] or "",
                    r["reject_reason"] or "",
                    "%.2f" % (r["payable_cents"] / 100) if r["payable_cents"] is not None else "",
                    r["deduct_reason"] or "",
                    r["pay_method"] or "",
                )
            ]
        )
    audit("claims.export", detail=request.query_string.decode()[:200])
    get_db().commit()
    return Response(
        "﻿" + buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=pccms_claims.csv"},
    )


@bp.route("/batches/<id:batch_id>")
def batch_slip(batch_id):
    """Read-only copy of a transmittal slip that a clinic created (the officer receives the signed paper)."""
    b = q("SELECT * FROM transmittal_batches WHERE id=?", (batch_id,), one=True)
    if b is None:
        abort(404)
    return render_slip(b, url_for("officer.notifications"))


# ------------------------------------------------------------ notifications
@bp.route("/notifications")
def notifications():
    a = request.args
    where, args = ["1=1"], []
    if a.get("type") in NOTIF_TYPES:
        where.append("n.type=?")
        args.append(a["type"])
    if _clinic_arg():
        where.append("n.clinic_id=?")
        args.append(_clinic_arg())
    if a.get("unread"):
        where.append("n.is_read=0")
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM notifications n WHERE {w}", args, one=True)["n"], page_arg(), 25)
    rows = q(
        f"""SELECT n.*, cl.clinic_name, pr.status AS pr_status, pr.created_at AS pr_created, pr.decided_at AS pr_decided
                 FROM notifications n LEFT JOIN clinics cl ON cl.id=n.clinic_id
                 LEFT JOIN password_requests pr ON n.type='password_request' AND pr.id=n.ref_id
                 WHERE {w} ORDER BY n.id DESC LIMIT ? OFFSET ?""",
        (*args, pg["per_page"], pg["offset"]),
    )
    rows = [
        dict(
            r,
            pr_status=reset_status(
                {"status": r["pr_status"], "created_at": r["pr_created"], "decided_at": r["pr_decided"]}
            )
            if r["pr_status"]
            else None,
        )
        for r in rows
    ]
    return render_template(
        "officer/notifications.html", rows=rows, pg=pg, args=a, clinics=_clinic_options(), types=NOTIF_TYPES
    )


@bp.route("/notifications/read", methods=["POST"])
def notifications_read():
    get_db().execute("UPDATE notifications SET is_read=1 WHERE is_read=0")
    get_db().commit()
    return redirect(url_for("officer.notifications"))


@bp.route("/password-requests/<id:rid>/<decision>", methods=["POST"])
def password_decision(rid, decision):
    if decision not in ("approve", "reject"):
        abort(404)
    req = q("SELECT * FROM password_requests WHERE id=?", (rid,), one=True)
    if req is None:
        abort(404)
    status = reset_status(req)
    if status == "expired":
        flash_t("request_expired", "err")
    elif status != "pending":
        flash_t("already_decided", "err")
    else:
        db = get_db()
        db.execute(
            "UPDATE password_requests SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
            ("approved" if decision == "approve" else "rejected", now(), g.user["id"], rid),
        )
        db.execute("UPDATE notifications SET is_read=1 WHERE type='password_request' AND ref_id=?", (rid,))
        audit("password_request." + decision, "user", req["user_id"])
        u = q("SELECT email, username FROM users WHERE id=?", (req["user_id"],), one=True)
        link = url_for("auth.forgot_status", token=req["token"], _external=True)
        if decision == "approve":
            subj, body = (
                "PCCMS: your password reset was approved",
                (
                    "Hello %s,\n\nThe Medical Claims Department approved your password reset request.\nOpen this link and choose a new password (valid for %d hours):\n%s\n\nIf you did not ask for this, tell the Medical Claims Department."
                    % (u["username"], APPROVED_TTL_HOURS, link)
                ),
            )
        else:
            subj, body = (
                "PCCMS: your password reset was not approved",
                "Hello %s,\n\nYour password reset request was not approved. Please contact the Medical Claims Department."
                % u["username"],
            )
        rid_mail = queue_mail(u["email"], subj, body)
        db.commit()
        send_pending(rid_mail, u["email"], subj, body)
        flash_t("decided")
    return redirect(url_for("officer.notifications"))


# ------------------------------------------------------------ claim steps of the Medical Claims Officer
# Send -> Received -> Reject / Bring To Acc -> (Finance settles) -> Bring from finance. Creating a claim number in the insurer's main system
# is NOT part of this version: that step is left to the developers who connect the real main system (see maindb.register_claim).
def _next_url():
    return safe_next(request.form.get("next")) or url_for("officer.patients")


@bp.route("/claims/review", methods=["POST"])
def review():
    action = request.form.get("action", "")
    nxt = _next_url()
    ids = [to_id(i) for i in request.form.getlist("claim_id")]
    if action not in ("received", "reject", "to_acc", "from_finance") or not ids or None in ids:
        flash_t("nothing_selected", "err")
        return redirect(nxt)
    kw = {}
    if action == "reject":
        kw["reason"] = request.form.get("reason", "").strip()[:300]
        if len(kw["reason"]) < 3:
            flash_t("reject_reason_required", "err")
            return redirect(nxt)
    try:
        n = review_claims(g.user, ids, action, **kw)
    except Blocked as e:
        flash_t(e.key, "err")
        return redirect(nxt)
    if n is None:
        flash_t("review_conflict", "err")
    else:
        flash_t("review_done_" + action)
    return redirect(nxt)


@bp.route("/claims/<id:claim_id>/deduct", methods=["POST"])
def deduct(claim_id):
    nxt = url_for("common.claim_detail", claim_id=claim_id)
    try:
        payable = parse_amount(request.form.get("payable", ""))
        ok = services.propose_deduction(g.user, claim_id, payable, request.form.get("reason", "").strip()[:300])
    except ValueError:
        flash_t("err_amount", "err")
        return redirect(nxt)
    except Blocked as e:
        flash_t(e.key, "err")
        return redirect(nxt)
    flash_t("deduct_sent" if ok else "review_conflict", "ok" if ok else "err")
    return redirect(nxt)


@bp.route("/claims/<id:claim_id>/deduct/cancel", methods=["POST"])
def deduct_cancel(claim_id):
    ok = services.cancel_deduction(g.user, claim_id)
    flash_t("deduct_cancelled" if ok else "review_conflict", "ok" if ok else "err")
    return redirect(url_for("common.claim_detail", claim_id=claim_id))


@bp.route("/claims/<id:claim_id>/request-docs", methods=["POST"])
def request_docs(claim_id):
    try:
        ok = services.request_documents(g.user, claim_id, request.form.get("message", ""))
    except Blocked as e:
        flash_t(e.key, "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    flash_t("docreq_sent" if ok else "review_conflict", "ok" if ok else "err")
    return redirect(url_for("common.claim_detail", claim_id=claim_id))


@bp.route("/audit")
def audit_trail():
    s = request.args.get("s", "").strip()[:100]
    where, args = ["1=1"], []
    if s:
        where.append("(u.username LIKE ? ESCAPE '\\' OR a.action LIKE ? ESCAPE '\\' OR a.detail LIKE ? ESCAPE '\\')")
        args += [like(s)] * 3
    w = " AND ".join(where)
    pg = paginate(
        q(f"SELECT COUNT(*) n FROM audit_log a LEFT JOIN users u ON u.id=a.user_id WHERE {w}", args, one=True)["n"],
        page_arg(),
        30,
    )
    rows = q(
        f"""SELECT a.*, u.username FROM audit_log a LEFT JOIN users u ON u.id=a.user_id WHERE {w} ORDER BY a.id DESC LIMIT ? OFFSET ?""",
        (*args, pg["per_page"], pg["offset"]),
    )
    return render_template("officer/audit.html", rows=rows, pg=pg, s=s)
