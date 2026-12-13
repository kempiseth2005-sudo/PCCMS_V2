"""Shared infrastructure: DB access, CSRF, authentication decorators, formatting helpers."""

import functools
import hmac
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from flask import abort, current_app, flash, g, redirect, request, session, url_for

from .i18n import tr

TZ = timezone(timedelta(hours=7))  # Cambodia (ICT)
# Pending = clinic entered the record; Send = clinic sent the hard documents; Received = officer received them;
# Reject = officer's decision (the clinic may edit and resubmit); BringToAcc = officer confirmed the payable amount and brought the claim to Accounts;
# Settle = Finance settled it (cheque / e-payment); BringFromFinance = officer brought it back from Finance (= payment done);
# Paid = clinic confirmed it received the payment.
STATUSES = ("Pending", "Send", "Received", "Reject", "BringToAcc", "Settle", "BringFromFinance", "Paid")
STATUS_LABEL = {
    "BringToAcc": "Bring To Acc",
    "BringFromFinance": "Bring from finance",
}  # English text for CSV/Excel; screens use the i18n key
PAY_METHODS = ("cheque", "aba", "bank_transfer", "cash")
CLAIM_TYPES = (
    "Outpatient",
    "Inpatient",
    "Medical Health Check Up",
    "Vaccination",
    "Accidental Medical Expense",
    "Supplemental Accident Expenses",
)
INSURED_COMPANIES = (
    "World Vision International",
    "Marie Stopes International Cambodia",
    "Asia-Pacific Development Bank Plc.",
    "People and Partner Insurance PLC",
    "Mengly J. Quach Education PLC",
)
ALLOWED_EXT = {"pdf", "png", "jpg", "jpeg", "webp", "docx", "xlsx"}


# ---------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"], timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute("PRAGMA busy_timeout = 15000")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def q(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def audit(action, entity=None, entity_id=None, detail=None):
    uid = g.user["id"] if getattr(g, "user", None) else None
    get_db().execute(
        "INSERT INTO audit_log(user_id,action,entity,entity_id,detail,ip,created_at) VALUES (?,?,?,?,?,?,?)",
        (uid, action, entity, entity_id, detail, request.remote_addr, now()),
    )


def get_setting(key, default=""):
    row = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row["value"] if row else default


# ---------------------------------------------------------------- CSRF
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


def check_csrf():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        expected = session.get("_csrf", "")
        if not expected or not hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
            abort(400, "Invalid CSRF token")


# ---------------------------------------------------------------- auth
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        row = q(
            """SELECT u.*, c.clinic_name, c.clinic_code, c.status AS clinic_status
               FROM users u LEFT JOIN clinics c ON c.id = u.clinic_id WHERE u.id=?""",
            (uid,),
            one=True,
        )
        if row and row["is_active"] and (row["clinic_id"] is None or row["clinic_status"] == "active"):
            g.user = row
        else:
            session.pop("uid", None)


def enforce_password_change():
    allowed = {"auth.change_password", "auth.logout", "static", "common.set_lang"}
    if g.user and g.user["force_password_change"] and request.endpoint not in allowed:
        return redirect(url_for("auth.change_password"))


def login_required(role=None):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if g.user is None:
                return redirect(url_for("auth.login", next=request.path))
            if role and g.user["role"] not in ((role,) if isinstance(role, str) else role):
                abort(403)
            return fn(*a, **kw)

        return wrapper

    return deco


def home_for(user):
    if user["role"] == "system_admin":
        return url_for("admin.users")
    if user["role"] == "finance":
        return url_for("finance.index")
    return url_for("officer.dashboard") if user["role"] == "claims_officer" else url_for("clinic.tracking")


# ---------------------------------------------------------------- i18n / formatting
def lang():
    return session.get("lang", "en")


def t(key, **kw):
    return tr(key, lang(), **kw)


def parse_amount(text):
    """'1,234.50' -> 123450 cents. Raises ValueError for invalid / non-positive values."""
    try:
        d = Decimal(str(text).replace(",", "").replace("$", "").strip())
        if not d.is_finite() or d <= 0 or d > Decimal("10000000") or d.as_tuple().exponent < -2:
            raise ValueError("amount")
    except (InvalidOperation, AttributeError):
        raise ValueError("amount")
    return int((d * 100).to_integral_value())


def money(cents):
    return "${:,.2f}".format((cents or 0) / 100)


def fdate(value):
    if not value:
        return "—"
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
    except ValueError:
        return value


def fdatetime(value):
    if not value:
        return "—"
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%d-%m-%Y %H:%M")
    except ValueError:
        return value


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def valid_date(text):
    """Strict YYYY-MM-DD (zero padded, real calendar date)."""
    if not isinstance(text, str) or not DATE_RE.match(text) or not text.isascii():
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except ValueError:
        return False


PHONE_RE = re.compile(r"^[0-9+\-\s()]{6,20}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def password_problem(pw):
    """Return an i18n key describing why the password is weak, or None."""
    if len(pw) < 8:
        return "pw_short"
    if len(pw) > 128:
        return "pw_long"
    if not (re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw)):
        return "pw_weak"
    return None


def paginate(total, page, per_page=20):
    pages = max(1, -(-total // per_page))
    page = min(max(1, page), pages)
    return {"page": page, "pages": pages, "per_page": per_page, "offset": (page - 1) * per_page, "total": total}


def page_arg():
    try:
        return int(request.args.get("page", 1))
    except ValueError:
        return 1


def to_id(value):
    """Parse a database id from user input. ASCII digits only and within SQLite's range; otherwise None.
    (str.isdigit() also accepts '²' and similar, and int() of a huge number overflows SQLite -> HTTP 500.)"""
    value = str(value).strip() if value is not None else ""
    if value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def like(text):
    """Escape LIKE wildcards in user input. Use together with  ESCAPE '\\'  in the SQL."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def safe_next(target):
    """Only same-site absolute paths are accepted as a post-login / language-switch target."""
    if (
        target
        and target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
        and not re.search(r"[\x00-\x1f]", target)
    ):
        return target
    return None


def order_by(allowed, default="id", default_dir="desc"):
    """ORDER BY clause from ?sort=&dir= using a whitelist (never interpolates user text). Returns (sql, column, direction)."""
    col = request.args.get("sort", default)
    col = col if col in allowed else default
    d = "asc" if request.args.get("dir", default_dir) == "asc" else "desc"
    tie = "" if col == "id" else ", %s DESC" % allowed["id"]
    return "%s %s%s" % (allowed[col], d.upper(), tie), col, d


def flash_t(key, cat="ok", **kw):
    flash((cat, t(key, **kw)))


def csv_safe(v):
    """Neutralise spreadsheet formula injection: a cell that starts with = + - @ (or tab / CR) would be executed by Excel."""
    return ("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


PERIOD_KINDS = ("day", "week", "month", "year")


def parse_period(kind, value):
    """('day'|'week'|'month'|'year', text) -> (kind, value, first_date, last_date) as ISO dates. Empty value = the current period.
    Raises ValueError for anything that is not a real calendar period."""
    import calendar
    from datetime import date

    if kind not in PERIOD_KINDS:
        raise ValueError(kind)
    t = datetime.now(TZ).date()
    value = (value or "").strip()
    if kind == "day":
        value = value or t.isoformat()
        if not valid_date(value):
            raise ValueError(value)
        return kind, value, value, value
    if kind == "week":
        if not value:
            y, w, _ = t.isocalendar()
            value = "%d-W%02d" % (y, w)
        m = re.fullmatch(r"(\d{4})-W(\d{2})", value)
        if not m:
            raise ValueError(value)
        start = date.fromisocalendar(int(m[1]), int(m[2]), 1)
        return kind, value, start.isoformat(), (start + timedelta(days=6)).isoformat()
    if kind == "month":
        value = value or t.strftime("%Y-%m")
        m = re.fullmatch(r"(\d{4})-(\d{2})", value)
        if not m or not 1 <= int(m[2]) <= 12 or int(m[1]) < 1900:
            raise ValueError(value)
        y, mo = int(m[1]), int(m[2])
        return kind, value, "%04d-%02d-01" % (y, mo), "%04d-%02d-%02d" % (y, mo, calendar.monthrange(y, mo)[1])
    value = value or str(t.year)
    if not re.fullmatch(r"\d{4}", value) or int(value) < 1900:
        raise ValueError(value)
    return kind, value, value + "-01-01", value + "-12-31"
