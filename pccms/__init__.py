import logging
import os
import secrets
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.routing import IntegerConverter

from . import core, maindb
from .db import (
    create_admin_command,
    create_officer_command,
    export_main_sql_command,
    init_db,
    init_db_command,
    init_main_db_command,
)

log = logging.getLogger("pccms")

ERROR_KEYS = {
    400: "err_csrf",
    403: "forbidden",
    404: "not_found",
    405: "err_method",
    413: "err_too_large",
    429: "too_many_attempts",
}
JSON_PATHS = ("/clinic/lookup", "/clinic/verify-card")


class IdConverter(IntegerConverter):
    """<id:name> — a positive integer that fits SQLite (anything larger is a plain 404 instead of an OverflowError / HTTP 500)."""

    regex = r"[0-9]+"  # ASCII digits only (\d also matches Arabic-Indic digits and the like)

    def __init__(self, url_map):
        super().__init__(url_map, min=1, max=2**62)


def _wants_json():
    return request.is_json or request.path.startswith(JSON_PATHS) or request.path.endswith("/tracking")


def create_app(test_config=None):
    app = Flask(__name__)
    instance = Path(os.environ.get("PCCMS_INSTANCE", Path(__file__).resolve().parent.parent / "instance"))
    instance.mkdir(parents=True, exist_ok=True)
    (instance / "uploads").mkdir(exist_ok=True)

    key_file = instance / "secret.key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)

    https = bool(os.environ.get("PCCMS_HTTPS"))
    app.config.update(
        SECRET_KEY=os.environ.get("PCCMS_SECRET") or key_file.read_text().strip(),
        DATABASE=str(instance / "pccms.sqlite3"),
        MAIN_DATABASE=os.environ.get("PCCMS_MAIN_DB") or str(instance / "main_insurance.sqlite3"),
        UPLOAD_DIR=str(instance / "uploads"),
        MAX_CONTENT_LENGTH=40 * 1024 * 1024,
        MAX_FILE_BYTES=10 * 1024 * 1024,
        MAX_FILES_PER_CLAIM=15,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=https,
        PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
        HTTPS=https,
    )
    if test_config:
        app.config.update(test_config)

    if os.environ.get(
        "PCCMS_BEHIND_PROXY"
    ):  # trust X-Forwarded-For/Proto from ONE reverse proxy (so audit IPs are real)
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.url_map.converters["id"] = IdConverter
    init_db(app.config["DATABASE"]).close()  # idempotent: a clean start no longer crashes with "no such table"

    if os.environ.get("PCCMS_MEMBER_SOURCE", "simulated") == "simulated":
        maindb.create_main(
            app.config["MAIN_DATABASE"]
        ).close()  # the simulated main database is created (and filled with fictional data) on first start
    app.teardown_appcontext(core.close_db)
    app.teardown_appcontext(maindb.close_main)
    app.before_request(core.load_user)
    app.before_request(core.check_csrf)
    app.before_request(core.enforce_password_change)

    from .views_admin import bp as admin_bp
    from .views_auth import bp as auth_bp
    from .views_clinic import bp as clinic_bp
    from .views_common import bp as common_bp
    from .views_finance import bp as finance_bp
    from .views_officer import bp as officer_bp

    for b in (auth_bp, common_bp, officer_bp, clinic_bp, admin_bp, finance_bp):
        app.register_blueprint(b)

    app.cli.add_command(init_db_command)
    app.cli.add_command(create_officer_command)
    app.cli.add_command(create_admin_command)
    app.cli.add_command(init_main_db_command)
    app.cli.add_command(export_main_sql_command)

    @app.context_processor
    def inject():
        unread, company = 0, "Insurance Company"
        try:
            if g.get("user") and g.user["role"] == "claims_officer":
                unread = core.q("SELECT COUNT(*) n FROM notifications WHERE is_read=0", one=True)["n"]
            elif g.get("user") and g.user["role"] == "clinic_admin":
                unread = core.q(
                    "SELECT COUNT(*) n FROM clinic_notifications WHERE clinic_id=? AND is_read=0",
                    (g.user["clinic_id"],),
                    one=True,
                )["n"]
            company = core.get_setting("company_name", company)
        except Exception:  # an error page must still render if the DB is the problem
            pass
        return dict(
            t=core.t,
            lang=core.lang(),
            csrf_token=core.csrf_token,
            money=core.money,
            fdate=core.fdate,
            fdatetime=core.fdatetime,
            unread_count=unread,
            STATUSES=core.STATUSES,
            CLAIM_TYPES=core.CLAIM_TYPES,
            INSURED_COMPANIES=core.INSURED_COMPANIES,
            company_name=company,
            today=core.today(),
        )

    @app.after_request
    def security_headers(resp):
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        h.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; script-src 'self'; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        if app.config["HTTPS"]:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.endpoint != "static":  # claim data (HTML and JSON) must never be cached by the browser
            h["Cache-Control"] = "no-store"
        return resp

    def on_error(e):
        code = e.code if isinstance(e, HTTPException) else 500
        if code >= 500:
            log.exception("Unhandled error on %s %s", request.method, request.path)
            try:
                core.get_db().rollback()
            except Exception:
                pass
        key = ERROR_KEYS.get(code, "err_server")
        if _wants_json():
            return jsonify(error=key), code
        return render_template("error.html", code=code, message=core.t(key)), code

    for code in (400, 403, 404, 405, 413, 429, 500):
        app.register_error_handler(code, on_error)
    app.register_error_handler(Exception, on_error)

    return app
