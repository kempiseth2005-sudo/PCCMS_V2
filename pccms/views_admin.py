"""System Admin area: manage officer and clinic accounts (create, edit, switch on/off, reset password) and read the audit trail.
The Admin never sees claims or patient data."""

import secrets
import sqlite3
import string

from flask import Blueprint, abort, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from .core import (
    EMAIL_RE,
    USERNAME_RE,
    audit,
    flash_t,
    get_db,
    like,
    login_required,
    now,
    page_arg,
    paginate,
    password_problem,
    q,
    safe_next,
    to_id,
)
from .mailer import queue_mail, send_pending

bp = Blueprint("admin", __name__, url_prefix="/admin")
ROLES = ("claims_officer", "clinic_admin", "system_admin", "finance")


@bp.before_request
@login_required("system_admin")
def _guard():
    pass


def _temp_password():
    alphabet = string.ascii_letters + string.digits + "!@#$%"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(14))
        if not password_problem(pw):
            return pw


def _user(uid):
    u = q(
        """SELECT u.*, c.clinic_name, c.clinic_code FROM users u LEFT JOIN clinics c ON c.id=u.clinic_id WHERE u.id=?""",
        (uid,),
        one=True,
    )
    if u is None:
        abort(404)
    return u


def _active_admins():
    return q("SELECT COUNT(*) n FROM users WHERE role='system_admin' AND is_active=1", one=True)["n"]


@bp.route("/")
def index():
    return redirect(url_for("admin.users"))


@bp.route("/users")
def users():
    a = request.args
    s, role, st = a.get("s", "").strip()[:100], a.get("role", ""), a.get("status", "")
    where, args = ["1=1"], []
    if s:
        where.append(
            "(u.username LIKE ? ESCAPE '\\' OR u.email LIKE ? ESCAPE '\\' OR c.clinic_name LIKE ? ESCAPE '\\')"
        )
        args += [like(s)] * 3
    if role in ROLES:
        where.append("u.role=?")
        args.append(role)
    if st == "active":
        where.append("u.is_active=1")
    elif st == "inactive":
        where.append("u.is_active=0")
    elif st == "locked":
        where.append("u.locked_until > ?")
        args.append(now())
    w = " AND ".join(where)
    pg = paginate(
        q(f"SELECT COUNT(*) n FROM users u LEFT JOIN clinics c ON c.id=u.clinic_id WHERE {w}", args, one=True)["n"],
        page_arg(),
        25,
    )
    rows = q(
        f"""SELECT u.*, c.clinic_name, c.clinic_code FROM users u LEFT JOIN clinics c ON c.id=u.clinic_id WHERE {w}
                 ORDER BY u.role, u.username LIMIT ? OFFSET ?""",
        (*args, pg["per_page"], pg["offset"]),
    )
    return render_template("admin/users.html", rows=rows, pg=pg, args=a, now=now())


def _form():
    f = request.form
    return {
        "role": f.get("role", ""),
        "clinic_id": f.get("clinic_id", ""),
        "username": f.get("username", "").strip()[:64],
        "email": f.get("email", "").strip()[:200],
        "pw_mode": "auto" if f.get("pw_mode") == "auto" else "manual",
        "password": f.get("password", "")[:128],
    }


def _check(f, errs, uid=0, new=True):
    if new and f["role"] not in ROLES:
        errs["role"] = "invalid_field"
    if new and f["role"] == "clinic_admin":
        if (
            to_id(f["clinic_id"]) is None
            or q("SELECT 1 FROM clinics WHERE id=?", (to_id(f["clinic_id"]),), one=True) is None
        ):
            errs["clinic_id"] = "err_required"
    if not USERNAME_RE.match(f["username"]):
        errs["username"] = "err_username"
    elif q("SELECT 1 FROM users WHERE username=? AND id!=?", (f["username"], uid), one=True):
        errs["username"] = "dup_username"
    if not EMAIL_RE.match(f["email"]):
        errs["email"] = "err_email"


@bp.route("/users/new", methods=["GET", "POST"])
def user_new():
    clinics = q("SELECT id, clinic_code, clinic_name FROM clinics ORDER BY clinic_code")
    f, errs = {"role": "claims_officer", "pw_mode": "auto"}, {}
    if request.method == "POST":
        f = _form()
        _check(f, errs)
        if (
            f["role"] == "clinic_admin"
            and "email" not in errs
            and q("SELECT 1 FROM users WHERE email=? COLLATE NOCASE AND role='clinic_admin'", (f["email"],), one=True)
        ):
            errs["email"] = "dup_email"
        password = f["password"]
        if f["pw_mode"] == "auto":
            password = _temp_password()
        elif password_problem(password):
            errs["password"] = "err_password"
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            try:
                cid = to_id(f["clinic_id"]) if f["role"] == "clinic_admin" else None
                force = 1 if request.form.get("force_change") else 0
                cur = db.execute(
                    "INSERT INTO users(clinic_id,username,email,password_hash,role,force_password_change,created_at) VALUES (?,?,?,?,?,?,?)",
                    (cid, f["username"], f["email"], generate_password_hash(password), f["role"], force, now()),
                )
                audit("user.create", "user", cur.lastrowid, "%s (%s)" % (f["username"], f["role"]))
                rid = None
                if request.form.get("welcome"):
                    body = (
                        "Welcome to PCCMS.\nUsername: %s\nYour initial password is given to you separately by the System Admin.\n%s"
                        % (f["username"], "You must change the password at first login." if force else "")
                    )
                    rid = queue_mail(f["email"], "Your PCCMS account", body)
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                errs["username"] = "dup_username"
                return render_template("admin/user_form.html", f=f, errs=errs, edit=False, clinics=clinics)
            if rid:
                send_pending(rid, f["email"], "Your PCCMS account", body)
            return render_template(
                "admin/user_created.html",
                username=f["username"],
                email=f["email"],
                role=f["role"],
                password=password,
                force=force,
                reset=False,
            )
    return render_template("admin/user_form.html", f=f, errs=errs, edit=False, clinics=clinics)


@bp.route("/users/<id:uid>/edit", methods=["GET", "POST"])
def user_edit(uid):
    u = _user(uid)
    f, errs = {"role": u["role"], "username": u["username"], "email": u["email"]}, {}
    if request.method == "POST":
        f = _form()
        f["role"] = u["role"]
        _check(f, errs, uid, new=False)
        if (
            u["role"] == "clinic_admin"
            and "email" not in errs
            and q(
                "SELECT 1 FROM users WHERE email=? COLLATE NOCASE AND role='clinic_admin' AND id!=?",
                (f["email"], uid),
                one=True,
            )
        ):
            errs["email"] = "dup_email"
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            try:
                db.execute("UPDATE users SET username=?, email=? WHERE id=?", (f["username"], f["email"], uid))
                audit("user.update", "user", uid, f["username"])
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                errs["username"] = "dup_username"
                return render_template("admin/user_form.html", f=f, errs=errs, edit=True, u=u, clinics=[])
            flash_t("clinic_updated")
            return redirect(url_for("admin.users"))
    return render_template("admin/user_form.html", f=f, errs=errs, edit=True, u=u, clinics=[])


@bp.route("/users/<id:uid>/toggle", methods=["POST"])
def user_toggle(uid):
    from flask import g

    u = _user(uid)
    if u["id"] == g.user["id"]:
        flash_t("admin_self", "err")
    elif u["is_active"] and u["role"] == "system_admin" and _active_admins() <= 1:
        flash_t("admin_last", "err")
    else:
        new = 0 if u["is_active"] else 1
        get_db().execute("UPDATE users SET is_active=?, failed_attempts=0, locked_until=NULL WHERE id=?", (new, uid))
        audit("user.activate" if new else "user.deactivate", "user", uid, u["username"])
        get_db().commit()
    return redirect(safe_next(request.form.get("next")) or url_for("admin.users"))


@bp.route("/users/<id:uid>/reset", methods=["POST"])
def user_reset(uid):
    from flask import g

    u = _user(uid)
    if u["id"] == g.user["id"]:
        flash_t("admin_self", "err")
        return redirect(url_for("admin.users"))
    pw = _temp_password()
    db = get_db()
    db.execute(
        "UPDATE users SET password_hash=?, force_password_change=1, failed_attempts=0, locked_until=NULL WHERE id=?",
        (generate_password_hash(pw), uid),
    )
    db.execute(
        "UPDATE password_requests SET status='rejected', decided_at=? WHERE user_id=? AND status IN ('pending','approved')",
        (now(), uid),
    )
    audit("user.reset_password", "user", uid, u["username"])
    db.commit()
    return render_template(
        "admin/user_created.html",
        username=u["username"],
        email=u["email"],
        role=u["role"],
        password=pw,
        force=1,
        reset=True,
    )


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
    return render_template("officer/audit.html", rows=rows, pg=pg, s=s, audit_ep="admin.audit_trail")
