"""Regression tests for the defects found in the QA pass (each test names the bug it pins down)."""

import io
import re
import sqlite3
from pathlib import Path

import pytest
from test_flow import D1, D2, GOOD, Y, _db, _main, app, claim_data, login, post, token  # noqa: F401  (app is a fixture)

from pccms import create_app
from pccms.db import DEMO_CLINIC_PASSWORD, DEMO_OFFICER

NEW = "/clinic/patients/new"
TRACK = "/clinic/tracking"


def clinic(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    return c


def officer(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    return o


def count(app, sql="SELECT COUNT(*) FROM claims WHERE card_verification_id IS NOT NULL"):
    return _db(app).execute(sql).fetchone()[0]


# ------------------------------------------------------------------ input validation
@pytest.mark.parametrize(
    "amount", ["NaN", "nan", "Infinity", "-Infinity", "sNaN", "1e9", "0", "-1", "12.345", "abc", ""]
)
def test_bad_amounts_are_rejected_not_500(app, amount):  # BUG: Decimal('NaN') comparison raised -> HTTP 500
    c = clinic(app)
    r = post(c, NEW, claim_data(c, amount=amount), TRACK)
    assert r.status_code == 200 and count(app) == 0


@pytest.mark.parametrize(
    "bad", ["%d-1-5" % Y, "%d-01-5" % Y, "%d/01/05" % Y, "٢٠٢٦-٠١-٠١", "%d-02-30" % Y, "'; DROP TABLE claims;--"]
)
def test_non_canonical_dates_rejected(app, bad):  # BUG: strptime accepted '2026-1-5', which breaks string comparison
    c = clinic(app)
    assert post(c, NEW, claim_data(c, admit_date=bad, discharge_date=""), TRACK).status_code == 200
    assert count(app) == 0


def test_future_admit_date_rejected(app):  # NEW rule
    c = clinic(app)
    assert post(c, NEW, claim_data(c, admit_date="%d-12-31" % (Y + 5), discharge_date=""), TRACK).status_code == 200
    assert count(app) == 0


def test_non_ascii_csrf_token_is_400_not_500(app):  # BUG: hmac.compare_digest(str) raises TypeError for non-ASCII
    c = clinic(app)
    token(c, "/clinic/patients")
    assert c.post("/clinic/documents", data={"csrf_token": "é"}).status_code == 400
    assert c.post("/clinic/documents", data={"csrf_token": "ឯកសារ"}).status_code == 400


@pytest.mark.parametrize("bad", ["²", "9" * 30, "-1", "1.5", " ", "١٢٣"])
def test_malformed_ids_never_500(app, bad):  # BUG: isdigit()/int() accepted '²'; huge ints overflowed SQLite
    c = clinic(app)
    assert post(c, "/clinic/documents", {"claim_id": bad}, "/clinic/documents").status_code < 500
    assert post(c, NEW, {"verification_id": bad}, TRACK).status_code < 500
    assert (
        c.post(
            "/clinic/verify-card",
            json={"beneficiary_id": bad, "policy_no": "PP-GH-0001-10001"},
            headers={"X-CSRF-Token": token(c, TRACK)},
        ).status_code
        < 500
    )
    for url in (
        "/clinic/patients/%s/edit" % bad,
        "/claims/%s" % bad,
        "/clinic/lookup/beneficiaries/%s" % bad,
        "/files/%s" % bad,
    ):
        assert c.get(url).status_code in (404, 405), url


def test_huge_ids_in_filters_never_500(app):
    o = officer(app)
    for url in (
        "/officer/patients?clinic=" + "9" * 40,
        "/officer/dashboard?clinic=" + "9" * 40,
        "/officer/notifications?clinic=" + "9" * 40,
        "/officer/patients?from=junk&to=2026-99-99&page=" + "9" * 40,
        "/officer/patients?sort=;DROP&dir=sideways",
        "/officer/patients?s=" + "%25" * 50,
        "/officer/audit?s=%25_%5C",
    ):
        assert o.get(url).status_code == 200, url


def test_malformed_json_to_verify_card(app):
    c = clinic(app)
    h = {"X-CSRF-Token": token(c, TRACK)}
    for body in ("[1,2]", '"x"', "null", '{"beneficiary_id": null}', '{"beneficiary_id": {"a":1}, "policy_no": 5}'):
        assert c.post("/clinic/verify-card", data=body, content_type="application/json", headers=h).status_code in (
            422,
            400,
        )


def test_password_length_cap(app):
    c = clinic(app)
    r = post(
        c,
        "/change-password",
        {"current": DEMO_CLINIC_PASSWORD, "new": "Aa1" + "x" * 5000, "confirm": "Aa1" + "x" * 5000},
        "/change-password",
    )
    assert r.status_code == 200  # rejected, not hashed


# ------------------------------------------------------------------ security
def test_insured_search_does_not_leak_policy_numbers(
    app,
):  # BUG: search matched policy_no => card numbers could be enumerated
    c = clinic(app)
    name = _main(app).execute("SELECT full_name FROM insureds WHERE id=?", (GOOD["insured_id"],)).fetchone()[0]
    find = lambda s: [x["id"] for x in c.get("/clinic/lookup/insureds?q=" + s.replace(" ", "+")).get_json()["rows"]]
    assert GOOD["insured_id"] not in find(GOOD["policy_no"]) and GOOD["insured_id"] not in find(GOOD["policy_no"][:9])
    assert GOOD["insured_id"] in find(name[:4])  # name search still works


@pytest.mark.parametrize("q", ["%%", "__", "%_", "\\"])
def test_search_wildcards_are_literal(app, q):  # BUG: '%%' dumped the member table
    c = clinic(app)
    assert c.get("/clinic/lookup/insureds?q=" + q.replace("%", "%25").replace("\\", "%5C")).get_json()["rows"] == []


def test_language_survives_login_and_logout(app):  # BUG: session.clear() dropped the Khmer choice
    c = app.test_client()
    c.get("/lang/km")
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    assert 'lang="km"' in c.get("/clinic/patients").get_data(as_text=True)
    post(c, "/logout", {}, "/clinic/patients")
    assert 'lang="km"' in c.get("/login").get_data(as_text=True)


@pytest.mark.parametrize("nxt", ["//evil.com", "/\\evil.com", "https://evil.com", "javascript:alert(1)", "/a\nb"])
def test_redirect_targets_are_local(app, nxt):
    c = app.test_client()
    r = c.get("/lang/en", query_string={"next": nxt})
    assert r.status_code == 302 and "evil" not in r.location.replace("%5C", "") and r.location.startswith("/")
    c2 = app.test_client()
    r = c2.post(
        "/login",
        query_string={"next": nxt},
        data={"username": "sunrise", "password": DEMO_CLINIC_PASSWORD, "csrf_token": token(c2)},
    )
    assert r.status_code == 302 and "evil" not in r.location.replace("%5C", "")


def test_password_reset_request_expires(app):  # BUG: an approved request stayed valid forever
    c = app.test_client()
    post(c, "/forgot", {"email": "mekong@example.com"}, "/forgot")
    db = _db(app)
    rid, tok = db.execute("SELECT id, token FROM password_requests").fetchone()
    db.execute("UPDATE password_requests SET status='approved', decided_at='2020-01-01 00:00:00' WHERE id=?", (rid,))
    db.commit()
    assert post(c, "/forgot/" + tok, {"new": "Zzzz1234x", "confirm": "Zzzz1234x"}, "/login").status_code == 403
    db.execute("UPDATE password_requests SET decided_at=datetime('now','+7 hours') WHERE id=?", (rid,))
    db.commit()
    assert (
        post(c, "/forgot/" + tok, {"new": "Zzzz1234x", "confirm": "Zzzz1234x"}, "/login").status_code == 302
    )  # fresh approval works


def test_stale_pending_request_cannot_be_approved(app):
    c = app.test_client()
    post(c, "/forgot", {"email": "mekong@example.com"}, "/forgot")
    db = _db(app)
    rid = db.execute("SELECT id FROM password_requests").fetchone()[0]
    db.execute("UPDATE password_requests SET created_at='2020-01-01 00:00:00' WHERE id=?", (rid,))
    db.commit()
    post(officer(app), "/officer/password-requests/%d/approve" % rid, {}, "/officer/notifications")
    assert db.execute("SELECT status FROM password_requests WHERE id=?", (rid,)).fetchone()[0] == "pending"


def test_password_reset_requests_are_throttled(app):  # NEW: stops flooding the officer's notification list
    c = app.test_client()
    for _ in range(8):
        assert post(c, "/forgot", {"email": "mekong@example.com"}, "/forgot").status_code == 302
    assert count(app, "SELECT COUNT(*) FROM password_requests") == 3
    assert count(app, "SELECT COUNT(*) FROM notifications WHERE type='password_request'") == 3


def test_reset_response_identical_for_unknown_email(app):
    c = app.test_client()
    a = post(c, "/forgot", {"email": "mekong@example.com"}, "/forgot")
    b = post(c, "/forgot", {"email": "nobody@example.com"}, "/forgot")
    assert a.status_code == b.status_code == 302 and a.location.split("/")[1] == b.location.split("/")[1]


def test_failed_login_and_logout_are_audited(app):
    c = app.test_client()
    login(c, "sunrise", "wrong-password")
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    post(c, "/logout", {}, "/clinic/patients")
    acts = [r[0] for r in _db(app).execute("SELECT action FROM audit_log")]
    assert "login.failed" in acts and "login" in acts and "logout" in acts


def test_no_inline_handlers_or_javascript_urls(
    app,
):  # BUG: CSP script-src 'self' blocks them => filters/back button did nothing
    base = Path(app.root_path, "templates")
    for f in base.rglob("*.html"):
        txt = f.read_text()
        assert not re.search(r"\son(change|click|submit|load|input)\s*=", txt), f
        assert "javascript:" not in txt, f


def test_security_headers_and_no_store(app):
    c = clinic(app)
    r = c.get("/clinic/patients")
    csp = r.headers["Content-Security-Policy"]
    assert (
        "script-src 'self'" in csp
        and "frame-ancestors 'none'" in csp
        and "form-action 'self'" in csp
        and "object-src 'none'" in csp
    )
    assert r.headers["Cache-Control"] == "no-store" and r.headers["X-Frame-Options"] == "DENY"
    assert "no-store" not in c.get("/static/css/app.css").headers.get("Cache-Control", "")


def test_csv_export_neutralises_formulas(app):
    o = officer(app)
    db = _db(app)
    for i, v in enumerate(["=1+1", "+cmd", "-2", "@SUM(A1)", "\t=x", "\r=x", "normal"]):
        db.execute("UPDATE claims SET diagnosis=? WHERE id=?", (v, i + 1))
    db.commit()
    rows = o.get("/officer/patients/export.csv").get_data(as_text=True)
    for bad in ("=1+1", "+cmd", "-2", "@SUM(A1)"):
        assert "'" + bad in rows and ("," + bad) not in rows


# ------------------------------------------------------------------ error pages
def test_error_pages_are_themed_and_json_aware(app):
    c = clinic(app)
    r = c.get("/logout")
    assert r.status_code == 405 and b"<html" in r.data and b"Method Not Allowed" not in r.data
    assert c.get("/nope").status_code == 404 and b"authcard" in c.get("/nope").data
    r = c.post("/clinic/verify-card", json={}, headers={"X-CSRF-Token": "bad"})
    assert r.status_code == 400 and r.is_json  # AJAX callers get JSON, not an HTML page
    big = c.post(
        "/clinic/patients/new",
        data={"csrf_token": token(c, TRACK), "files": (io.BytesIO(b"x" * (41 * 1024 * 1024)), "a.pdf")},
        content_type="multipart/form-data",
    )
    assert big.status_code == 413 and b"authcard" in big.data


def test_unhandled_exception_gives_safe_500(app, monkeypatch):
    import pccms.views_clinic as vc

    monkeypatch.setattr(vc, "paginate", lambda *a, **k: 1 / 0)
    c = clinic(app)
    r = c.get("/clinic/patients")
    assert r.status_code == 500 and b"ZeroDivision" not in r.data and b"Traceback" not in r.data


def test_fresh_start_creates_schema_without_init_db(
    tmp_path, monkeypatch
):  # BUG: python run.py on a clean checkout crashed with "no such table"
    monkeypatch.setenv("PCCMS_INSTANCE", str(tmp_path / "brand-new"))
    a = create_app({"TESTING": True})
    assert a.test_client().get("/login").status_code == 200


def test_create_officer_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("PCCMS_INSTANCE", str(tmp_path))
    a = create_app({"TESTING": True})
    runner = a.test_cli_runner()
    bad = runner.invoke(
        args=["create-officer", "--username", "x", "--email", "nope", "--password", "weak", "--password", "weak"]
    )
    assert bad.exit_code != 0
    ok = runner.invoke(
        args=[
            "create-officer",
            "--username",
            "boss",
            "--email",
            "boss@example.com",
            "--password",
            "Strong123",
            "--password",
            "Strong123",
        ]
    )
    assert ok.exit_code == 0, ok.output
    c = a.test_client()
    assert login(c, "boss", "Strong123").status_code == 302
    assert "/officer/" in c.get("/").location


# ------------------------------------------------------------------ records, duplicates, business rules
def test_identical_record_is_a_duplicate(app):  # NEW rule: prevent duplicate records
    c = clinic(app)
    assert post(c, NEW, claim_data(c), TRACK).status_code == 302
    assert post(c, NEW, claim_data(c), TRACK).status_code == 200
    assert count(app) == 1
    assert post(c, NEW, claim_data(c, diagnosis="Different illness"), TRACK).status_code == 302
    assert count(app) == 2


def test_double_submit_with_same_card_check_creates_one_record(app):  # unique index on card_verification_id
    c = clinic(app)
    d = claim_data(c)
    assert post(c, NEW, dict(d), TRACK).status_code == 302
    assert post(c, NEW, dict(d), TRACK).status_code in (200, 302)
    assert count(app) == 1
    with pytest.raises(sqlite3.IntegrityError):
        db = _db(app)
        vid = db.execute("SELECT card_verification_id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
        db.execute(
            "INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,contact_number,admit_date,amount_cents,status,created_at,updated_at,card_verification_id) "
            "VALUES ('x',1,'a','b','Male',3,'d','Outpatient','012345678','%s',100,'Pending','t','t',?)" % D1,
            (vid,),
        )


def test_many_records_in_the_same_second_get_unique_numbers(
    app,
):  # BUG: temp number was timestamp+clinic => IntegrityError (500)
    c = clinic(app)
    for i in range(6):
        assert post(c, NEW, claim_data(c, diagnosis="Case %d" % i), TRACK).status_code == 302
    nums = [r[0] for r in _db(app).execute("SELECT claim_no FROM claims WHERE card_verification_id IS NOT NULL")]
    assert len(nums) == len(set(nums)) == 6 and all(n.startswith("NTC-") for n in nums)


def test_form_stays_open_with_patient_after_validation_error(app):  # BUG: form was hidden again, errors invisible
    c = clinic(app)
    r = post(c, NEW, claim_data(c, amount="abc"), TRACK)
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and 'class="errmsg"' in html and "Enter an amount" in html
    assert (
        re.search(r'<form[^>]*id="rec"(?![^>]*\bhidden\b)', html)
        and 'name="verification_id" id="verification_id" value="' in html
    )
    vid = re.search(r'id="verification_id" value="(\d+)"', html).group(1)
    assert (
        post(c, NEW, claim_data(c, verification_id=vid), TRACK).status_code == 302
    )  # same card check is still usable, no re-verification


def test_edit_cannot_move_admit_date_outside_coverage(app):  # BUG: only create checked the coverage period
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    cid = _db(app).execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    page = "/clinic/patients/%d/edit" % cid
    base = dict(diagnosis="x", claim_type="Outpatient", contact_number="012345678", amount="5")
    for adm in ("%d-01-01" % (Y - 3), "%d-06-01" % (Y + 2)):
        assert post(c, page, dict(base, admit_date=adm), page).status_code == 200
    assert _db(app).execute("SELECT admit_date FROM claims WHERE id=?", (cid,)).fetchone()[0] == D1
    assert post(c, page, dict(base, admit_date=D2), page).status_code == 302


def test_edit_records_the_editor_in_tracking(app):
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    cid = _db(app).execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    page = "/clinic/patients/%d/edit" % cid
    post(
        c,
        page,
        dict(diagnosis="y", claim_type="Outpatient", contact_number="012345678", amount="5", admit_date=D1),
        page,
    )
    row = (
        _db(app)
        .execute("SELECT action_by_user_id FROM claim_trackings WHERE claim_id=? AND note='edited'", (cid,))
        .fetchone()
    )
    assert row and row[0] is not None


def test_edit_after_documents_sent_is_refused_without_history_noise(
    app,
):  # BUG: a late edit still wrote an 'edited' tracking row
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    db = _db(app)
    cid = db.execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    page = "/clinic/patients/%d/edit" % cid
    c.get(page)  # form was opened while Pending ...
    post(c, "/clinic/documents", {"claim_id": str(cid)}, "/clinic/documents")  # ... then the documents were sent
    n = db.execute("SELECT COUNT(*) FROM claim_trackings WHERE claim_id=?", (cid,)).fetchone()[0]
    assert (
        post(
            c,
            page,
            dict(diagnosis="late", claim_type="Outpatient", contact_number="012345678", amount="5", admit_date=D1),
            "/clinic/patients",
        ).status_code
        == 302
    )
    assert db.execute("SELECT diagnosis FROM claims WHERE id=?", (cid,)).fetchone()[0] == "Flu"
    assert db.execute("SELECT COUNT(*) FROM claim_trackings WHERE claim_id=?", (cid,)).fetchone()[0] == n


# ------------------------------------------------------------------ uploads
def upload(c, name, data, **over):
    d = claim_data(c, **over)
    d["csrf_token"] = token(c, TRACK)
    d["files"] = [(io.BytesIO(data), name)]
    return c.post(NEW, data=d, content_type="multipart/form-data")


def test_khmer_file_name_keeps_name_and_extension(app):  # BUG: secure_filename turned 'ឯកសារ.pdf' into 'pdf'
    c = clinic(app)
    assert upload(c, "ឯកសារ.pdf", b"%PDF-1.4 hi").status_code == 302
    row = _db(app).execute("SELECT id, original_name FROM claim_files").fetchone()
    assert row["original_name"] == "ឯកសារ.pdf"
    r = c.get("/files/%d" % row["id"])
    assert r.status_code == 200 and "filename*=UTF-8" in r.headers["Content-Disposition"]


def test_fake_office_files_are_rejected(app):  # BUG: any file starting with 'PK' passed as docx/xlsx
    c = clinic(app)
    upload(c, "evil.docx", b"PK\x03\x04 not a real docx at all")
    assert count(app, "SELECT COUNT(*) FROM claim_files") == 0
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w/>")
    upload(c, "real.docx", buf.getvalue(), diagnosis="with docx")
    assert count(app, "SELECT COUNT(*) FROM claim_files") == 1


def test_wrong_extension_or_magic_rejected(app):
    c = clinic(app)
    for name, data in (
        ("a.exe", b"MZ"),
        ("b.pdf", b"not a pdf"),
        ("c.png", b"%PDF-1.4"),
        ("d.jpg", b""),
        ("e.html", b"<script>"),
    ):
        upload(c, name, data, diagnosis="x" + name)
    assert count(app, "SELECT COUNT(*) FROM claim_files") == 0


def test_file_count_cap(app):
    c = clinic(app)
    d = claim_data(c)
    d["csrf_token"] = token(c, TRACK)
    d["files"] = [(io.BytesIO(b"%PDF-1.4 x"), "f%d.pdf" % i) for i in range(20)]
    c.post(NEW, data=d, content_type="multipart/form-data")
    assert count(app, "SELECT COUNT(*) FROM claim_files") == app.config["MAX_FILES_PER_CLAIM"]


def test_remove_file_only_while_pending_and_only_own_clinic(app):  # NEW function
    c = clinic(app)
    upload(c, "a.pdf", b"%PDF-1.4 hi")
    db = _db(app)
    f = db.execute("SELECT * FROM claim_files").fetchone()
    path = Path(app.config["UPLOAD_DIR"], f["stored_name"])
    assert path.exists()
    other = app.test_client()
    login(other, "angkor", DEMO_CLINIC_PASSWORD)
    assert post(other, "/clinic/files/%d/delete" % f["id"], {}, "/clinic/patients").status_code == 404
    assert post(c, "/clinic/files/%d/delete" % f["id"], {}, "/clinic/patients").status_code == 302
    assert not path.exists() and count(app, "SELECT COUNT(*) FROM claim_files") == 0


def test_cannot_remove_file_after_submission(app):
    c = clinic(app)
    upload(c, "a.pdf", b"%PDF-1.4 hi")
    db = _db(app)
    f = db.execute("SELECT * FROM claim_files").fetchone()
    post(c, "/clinic/documents", {"claim_id": str(f["claim_id"])}, "/clinic/documents")
    post(c, "/clinic/files/%d/delete" % f["id"], {}, "/clinic/patients")
    assert count(app, "SELECT COUNT(*) FROM claim_files") == 1


# ------------------------------------------------------------------ clinics (officer)
CLINIC = dict(
    clinic_name="Brand New Clinic",
    license_no="LIC-NEW",
    tin="TIN-NEW",
    address="Street 1",
    city_province="Phnom Penh",
    contact_name="A B",
    contact_position="Mgr",
    contact_phone="012 000 111",
    bank_name="Bank",
    bank_account_name="X",
    bank_account_number="123",
    username="brandnew",
    email="brandnew@example.com",
    pw_mode="manual",
    password="Initial123",
)


@pytest.mark.parametrize(
    "over",
    [
        dict(clinic_name="sunrise polyclinic"),
        dict(license_no="moh-01001"),
        dict(tin="k000003001"),
        dict(email="SUNRISE@example.com"),
        dict(username="SunRise"),
    ],
)
def test_duplicate_clinic_data_rejected(
    app, over
):  # BUG: duplicates were accepted; duplicate e-mail made password reset ambiguous
    o = officer(app)
    before = count(app, "SELECT COUNT(*) FROM clinics")
    r = post(o, "/officer/clinics/new", dict(CLINIC, **over), "/officer/clinics/new")
    assert (
        r.status_code == 200
        and count(app, "SELECT COUNT(*) FROM clinics") == before
        and count(app, "SELECT COUNT(*) FROM users") == 6
    )


def test_new_clinic_with_unique_data_is_created_and_welcome_mail_has_no_password(
    app,
):  # BUG: plaintext password was stored in outbox
    o = officer(app)
    r = post(o, "/officer/clinics/new", dict(CLINIC, welcome="1"), "/officer/clinics/new")
    assert r.status_code == 200 and b"PC-0005" in r.data and b"Initial123" in r.data  # shown once on screen
    assert all("Initial123" not in b[0] for b in _db(app).execute("SELECT body FROM outbox"))


@pytest.mark.parametrize(
    "over",
    [
        dict(username="a"),
        dict(username="bad name!"),
        dict(email="not-an-email"),
        dict(password="weak"),
        dict(contact_phone="abc"),
        dict(clinic_name=""),
        dict(address="x" * 300),
    ],
)
def test_clinic_form_validation(app, over):
    o = officer(app)
    assert post(o, "/officer/clinics/new", dict(CLINIC, **over), "/officer/clinics/new").status_code == 200
    assert count(app, "SELECT COUNT(*) FROM clinics") == 4


def test_clinic_edit_allows_own_values_but_not_another_clinics(app):
    o = officer(app)
    page = "/officer/clinics/1/edit"
    d = {k: v for k, v in CLINIC.items() if k not in ("username", "email", "pw_mode", "password")}
    assert (
        post(
            o, page, dict(d, clinic_name="Sunrise Polyclinic", license_no="MOH-01001", tin="K000003001"), page
        ).status_code
        == 302
    )  # unchanged key data is fine
    assert (
        post(o, page, dict(d, clinic_name="angkor family hospital"), page).status_code == 200
    )  # someone else's name is not


def test_unique_email_enforced_by_database(app):
    with pytest.raises(sqlite3.IntegrityError):
        db = _db(app)
        db.execute("UPDATE users SET email='sunrise@example.com' WHERE username='angkor'")


# ------------------------------------------------------------------ officer features
def test_officer_search_finds_notice_number_and_policy_no(app):
    o = officer(app)
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    db = _db(app)
    row = db.execute("SELECT id, claim_no, policy_no FROM claims WHERE card_verification_id IS NOT NULL").fetchone()
    assert row["claim_no"] in o.get("/officer/patients?s=" + row["claim_no"]).get_data(as_text=True)
    assert row["policy_no"] in o.get("/officer/patients?s=" + row["policy_no"]).get_data(as_text=True)


def test_sorting_works_and_ignores_unknown_columns(app):
    o = officer(app)
    asc = re.findall(
        r'<td class="num">\s*\$?([\d,\.]+)',
        o.get("/officer/patients?sort=amount&dir=asc&per_page=100").get_data(as_text=True),
    )
    assert asc and [float(x.replace(",", "")) for x in asc] == sorted(float(x.replace(",", "")) for x in asc)
    assert o.get("/officer/patients?sort=password_hash").status_code == 200
    c = clinic(app)
    assert c.get("/clinic/patients?sort=amount&dir=desc").status_code == 200


def test_officer_can_view_slip_clinics_cannot_cross_view(app):
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    cid = _db(app).execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    post(c, "/clinic/documents", {"claim_id": str(cid)}, "/clinic/documents")
    bid = _db(app).execute("SELECT id FROM transmittal_batches").fetchone()[0]
    assert c.get("/clinic/batches/%d/slip" % bid).status_code == 200
    o = officer(app)
    r = o.get("/officer/batches/%d" % bid)
    assert r.status_code == 200 and b"Medical Claims Department" in r.data and b"Print" in r.data
    other = app.test_client()
    login(other, "angkor", DEMO_CLINIC_PASSWORD)
    assert other.get("/clinic/batches/%d/slip" % bid).status_code == 404
    assert other.get("/officer/batches/%d" % bid).status_code == 403
    assert app.test_client().get("/officer/batches/%d" % bid).status_code == 302


def test_year_list_is_scoped_to_the_clinic(app):
    db = _db(app)
    other = db.execute("SELECT id FROM claims WHERE clinic_id!=1 LIMIT 1").fetchone()[0]
    db.execute("UPDATE claims SET admit_date='1999-05-05' WHERE id=?", (other,))
    db.commit()
    assert "1999" not in clinic(app).get("/clinic/analysis").get_data(as_text=True)
    assert "1999" in officer(app).get("/officer/dashboard").get_data(as_text=True)


def test_print_view_reports_truncation(app, monkeypatch):
    import pccms.views_officer as vo

    monkeypatch.setattr(vo, "PRINT_LIMIT", 5)
    r = officer(app).get("/officer/patients/print")
    assert r.status_code == 200 and "Only the first 5" in r.get_data(as_text=True)


def test_mobile_menu_contains_language_and_theme_switch(app):
    html = clinic(app).get("/clinic/patients").get_data(as_text=True)
    assert 'class="menu-prefs"' in html and html.count("data-theme-btn") >= 4 and "/lang/km" in html


def test_demo_data_is_valid_in_the_current_year(app):  # BUG: demo members were hard-wired to 2026
    db = _db(app)
    n = (
        _main(app)
        .execute(
            "SELECT COUNT(*) FROM policies WHERE status='active' AND period_start=? AND period_end=?",
            ("%d-01-01" % Y, "%d-12-31" % Y),
        )
        .fetchone()[0]
    )
    assert n >= 50  # the main database follows the current year
    assert (
        db.execute("SELECT COUNT(*) FROM claims WHERE admit_date<?", ("%d-01-01" % Y,)).fetchone()[0] == 0
    )  # demo claims are inside the policy year


# ------------------------------------------------------------------ concurrency
def _parallel(fns):
    import threading

    out, ts = [None] * len(fns), []
    for i, fn in enumerate(fns):
        t = threading.Thread(target=lambda i=i, fn=fn: out.__setitem__(i, fn()))
        ts.append(t)
        t.start()
    for t in ts:
        t.join()
    return out


def test_simultaneous_document_submissions_make_exactly_one_batch(app):  # double-click / two tabs
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    cid = _db(app).execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    clients = []
    for _ in range(4):
        x = app.test_client()
        login(x, "sunrise", DEMO_CLINIC_PASSWORD)
        token(x, "/clinic/documents")
        clients.append(x)

    def go(x):
        return lambda: (
            x.post(
                "/clinic/documents", data={"claim_id": str(cid), "csrf_token": token(x, "/clinic/documents")}
            ).status_code
        )

    codes = _parallel([go(x) for x in clients])
    assert all(c_ < 500 for c_ in codes), codes
    db = _db(app)
    assert (
        db.execute(
            "SELECT COUNT(*) FROM transmittal_batches WHERE batch_type='document_submission' AND id IN (SELECT batch_id FROM batch_claims WHERE claim_id=?)",
            (cid,),
        ).fetchone()[0]
        == 1
    )
    assert (
        db.execute("SELECT COUNT(*) FROM claim_trackings WHERE claim_id=? AND status='Send'", (cid,)).fetchone()[0] == 1
    )


def test_simultaneous_officer_clicks_change_a_claim_once(app):
    c = clinic(app)
    post(c, NEW, claim_data(c), TRACK)
    cid = _db(app).execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    post(c, "/clinic/documents", {"claim_id": cid}, "/clinic/documents")
    offs = []
    for _ in range(4):
        o = app.test_client()
        login(o, *DEMO_OFFICER)
        token(o, "/officer/dashboard")
        offs.append(o)
    codes = _parallel(
        [
            (
                lambda o=o: (
                    o.post(
                        "/officer/claims/review",
                        data={"csrf_token": token(o, "/officer/dashboard"), "claim_id": str(cid), "action": "received"},
                    ).status_code
                )
            )
            for o in offs
        ]
    )
    assert all(c_ < 500 for c_ in codes), codes
    db = _db(app)
    assert (
        db.execute("SELECT COUNT(*) FROM claim_trackings WHERE claim_id=? AND status='Received'", (cid,)).fetchone()[0]
        == 1
    )


def test_simultaneous_saves_with_the_same_card_check_create_one_record(app):
    c = clinic(app)
    d = claim_data(c)
    clients = []
    for _ in range(4):
        x = app.test_client()
        login(x, "sunrise", DEMO_CLINIC_PASSWORD)
        token(x, TRACK)
        clients.append(x)
    codes = _parallel(
        [(lambda x=x: x.post(NEW, data=dict(d, csrf_token=token(x, TRACK))).status_code) for x in clients]
    )
    assert all(c_ < 500 for c_ in codes), codes
    assert count(app) == 1
