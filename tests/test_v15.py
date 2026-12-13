"""Regression tests for the v15 review: open redirects, malformed ids in admin/finance filters, dashboard year, tracking redirect."""
import pytest

from pccms.db import DEMO_FINANCE, DEMO_OFFICER
from test_flow import _db, app, login, post


def _admin(app):
    from werkzeug.security import generate_password_hash
    db = _db(app)
    db.execute("INSERT INTO users(clinic_id,username,email,password_hash,role,force_password_change,created_at) VALUES (NULL,'adm','a@x.com',?,'system_admin',0,datetime('now'))",
               (generate_password_hash("Admin@2026"),))
    db.commit()
    c = app.test_client(); login(c, "adm", "Admin@2026"); return c


@pytest.mark.parametrize("target", ["/\\evil.com", "//evil.com", "https://evil.com"])
def test_officer_review_next_is_local_only(app, target):                   # BUG: '/\evil.com' passed the startswith('/') check -> open redirect
    o = app.test_client(); login(o, *DEMO_OFFICER)
    r = post(o, "/officer/claims/review", {"action": "received", "next": target}, "/officer/patients")
    assert r.status_code == 302 and "evil.com" not in r.headers["Location"]


def test_admin_toggle_next_is_local_only(app):                            # BUG: next was redirected to unchecked
    a = _admin(app)
    uid = _db(app).execute("SELECT id FROM users WHERE username='sunrise'").fetchone()[0]
    r = post(a, "/admin/users/%d/toggle" % uid, {"next": "/\\evil.com"}, "/admin/users")
    assert r.status_code == 302 and "evil.com" not in r.headers["Location"]


@pytest.mark.parametrize("bad", ["²", "9" * 30, "١٢"])
def test_finance_clinic_filter_never_500(app, bad):                       # BUG: '²'.isdigit() is True but int('²') raises -> HTTP 500
    f = app.test_client(); login(f, *DEMO_FINANCE)
    assert f.get("/finance/?clinic=" + bad).status_code == 200


def test_admin_new_clinic_user_bad_clinic_id_never_500(app):               # BUG: same isdigit()/int() problem
    a = _admin(app)
    r = post(a, "/admin/users/new", {"role": "clinic_admin", "clinic_id": "²", "username": "zed1", "email": "z@x.com", "pw_mode": "auto"}, "/admin/users/new")
    assert r.status_code == 200


def test_dashboard_bad_year_is_ignored_consistently(app):                  # BUG: stats ignored a bad year but the recent list filtered by it (empty)
    o = app.test_client(); login(o, *DEMO_OFFICER)
    assert "NTC-" in o.get("/officer/dashboard?year=abc").get_data(as_text=True)
