"""Login, logout, forced/voluntary password change, and the approval-based password reset flow."""

import secrets
from datetime import datetime, timedelta

from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .core import EMAIL_RE, TZ, audit, flash_t, get_db, home_for, login_required, now, password_problem, q, safe_next
from .mailer import queue_mail, send_pending
from .services import notify

bp = Blueprint("auth", __name__)
MAX_FAILS, LOCK_MINUTES = 5, 10
PENDING_TTL_HOURS, APPROVED_TTL_HOURS = 48, 24  # an un-answered request expires; an approval must be used within a day
MAX_RESET_REQUESTS_PER_HOUR = 3  # per account: stops notification flooding and approval-queue abuse
_DUMMY_HASH = generate_password_hash("not-a-real-password")  # makes unknown-user logins cost the same as real ones


def _ago(hours=0, minutes=0):
    return (datetime.now(TZ) - timedelta(hours=hours, minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def reset_status(req):
    """pending / approved / rejected / used / expired — expiry is evaluated when the request is read."""
    if req is None:
        return "pending"  # unknown token looks the same as a real pending one (no enumeration)
    st = req["status"]
    if st == "pending" and req["created_at"] < _ago(hours=PENDING_TTL_HOURS):
        return "expired"
    if st == "approved" and (req["decided_at"] or req["created_at"]) < _ago(hours=APPROVED_TTL_HOURS):
        return "expired"
    return st


@bp.route("/")
def index():
    return redirect(home_for(g.user) if g.user else url_for("auth.login"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(home_for(g.user))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()[:64]
        pw = request.form.get("password", "")[:256]
        u = q(
            "SELECT u.*, c.status AS cs FROM users u LEFT JOIN clinics c ON c.id=u.clinic_id WHERE u.username=?",
            (username,),
            one=True,
        )
        db = get_db()
        if u is None:
            check_password_hash(_DUMMY_HASH, pw)
        if u and u["locked_until"] and u["locked_until"] > now():
            error = "account_locked"
        elif (
            u
            and u["is_active"]
            and (u["clinic_id"] is None or u["cs"] == "active")
            and check_password_hash(u["password_hash"], pw)
        ):
            db.execute("UPDATE users SET failed_attempts=0, locked_until=NULL WHERE id=?", (u["id"],))
            lang = session.get("lang")
            session.clear()  # new session id on login (prevents fixation) ...
            if lang:
                session["lang"] = lang  # ... but the person's language choice survives
            session["uid"] = u["id"]
            session.permanent = True
            g.user = u
            audit("login", "user", u["id"])
            db.commit()
            return redirect(safe_next(request.args.get("next")) or home_for(u))
        else:
            if u:
                fails = u["failed_attempts"] + 1
                locked = (
                    (datetime.now(TZ) + timedelta(minutes=LOCK_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                    if fails >= MAX_FAILS
                    else None
                )
                db.execute(
                    "UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
                    (0 if locked else fails, locked, u["id"]),
                )
            audit(
                "login.locked" if u and fails >= MAX_FAILS else "login.failed",
                "user",
                u["id"] if u else None,
                "".join(ch for ch in username if ch.isprintable())[:64],
            )
            db.commit()
            error = "login_failed"
    return render_template("auth/login.html", error=error)


@bp.route("/logout", methods=["POST"])
def logout():
    lang = session.get("lang")
    if g.user:
        audit("logout", "user", g.user["id"])
        get_db().commit()
    session.clear()
    if lang:
        session["lang"] = lang
    return redirect(url_for("auth.login"))


@bp.route("/change-password", methods=["GET", "POST"])
@login_required()
def change_password():
    error = None
    if request.method == "POST":
        cur, new, conf = (request.form.get(k, "")[:256] for k in ("current", "new", "confirm"))
        if not check_password_hash(g.user["password_hash"], cur):
            error = "pw_wrong_current"
        elif new != conf:
            error = "pw_mismatch"
        elif check_password_hash(g.user["password_hash"], new):
            error = "pw_same"
        else:
            error = password_problem(new)
        if not error:
            db = get_db()
            db.execute(
                "UPDATE users SET password_hash=?, force_password_change=0 WHERE id=?",
                (generate_password_hash(new), g.user["id"]),
            )
            audit("password.change", "user", g.user["id"])
            db.commit()
            flash_t("pw_changed")
            return redirect(url_for("auth.index"))
    return render_template("auth/change_password.html", error=error, forced=bool(g.user["force_password_change"]))


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    """Step 1: clinic user asks for a reset. Claims must approve before a new password can be set."""
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip()[:200]
        if not EMAIL_RE.match(email):
            error = "invalid_field"
        else:
            u = q(
                "SELECT u.id, u.clinic_id FROM users u WHERE u.email=? AND u.role='clinic_admin' AND u.is_active=1",
                (email,),
                one=True,
            )
            token = secrets.token_urlsafe(24)
            if u:
                db = get_db()
                recent = db.execute(
                    "SELECT COUNT(*) FROM password_requests WHERE user_id=? AND created_at>=?", (u["id"], _ago(hours=1))
                ).fetchone()[0]
                if recent < MAX_RESET_REQUESTS_PER_HOUR:
                    db.execute(
                        "UPDATE password_requests SET status='rejected', decided_at=? WHERE user_id=? AND status='pending'",
                        (now(), u["id"]),
                    )
                    cur = db.execute(
                        "INSERT INTO password_requests(user_id,token,created_at) VALUES (?,?,?)",
                        (u["id"], token, now()),
                    )
                    clinic = q("SELECT clinic_name FROM clinics WHERE id=?", (u["clinic_id"],), one=True)
                    notify(
                        "password_request",
                        u["clinic_id"],
                        "%s requests a password reset (%s)" % (clinic["clinic_name"], email),
                        "password_request",
                        cur.lastrowid,
                    )
                    subj = "PCCMS: password reset request received"
                    body = (
                        "We received a password reset request for this e-mail.\nThe Medical Claims Department must approve it first; you will get another e-mail.\n"
                        "You can also follow the request here:\n%s\n\nIf you did not ask for this, ignore this message."
                        % url_for("auth.forgot_status", token=token, _external=True)
                    )
                    rid_mail = queue_mail(email, subj, body)
                    db.commit()
                    send_pending(rid_mail, email, subj, body)
            # identical response whether or not the e-mail exists or the limit was hit (no account enumeration)
            return redirect(url_for("auth.forgot_status", token=token))
    return render_template("auth/forgot.html", error=error)


@bp.route("/forgot/<token>", methods=["GET", "POST"])
def forgot_status(token):
    """Step 2: show status; once approved the clinic sets the new password."""
    req = q("SELECT * FROM password_requests WHERE token=?", (token,), one=True)
    status = reset_status(req)
    error = None
    if request.method == "POST":
        if status != "approved":
            abort(403)
        new, conf = request.form.get("new", "")[:256], request.form.get("confirm", "")[:256]
        error = "pw_mismatch" if new != conf else password_problem(new)
        if not error:
            db = get_db()
            db.execute(
                "UPDATE users SET password_hash=?, force_password_change=0, failed_attempts=0, locked_until=NULL WHERE id=?",
                (generate_password_hash(new), req["user_id"]),
            )
            db.execute("UPDATE password_requests SET status='used' WHERE id=?", (req["id"],))
            audit("password.reset", "user", req["user_id"])
            db.commit()
            flash_t("pw_changed")
            return redirect(url_for("auth.login"))
    return render_template("auth/forgot_status.html", status=status, token=token, error=error)
