"""Main database, Tracking page, Add buttons, transmittal filter/export, reports, policy registration, migration from the previous schema."""

import csv
import io
import re
import sqlite3
from pathlib import Path

import pytest
from test_flow import D1, D2, GOOD, Y, _db, _main, app, claim_data, login, post

from pccms import maindb
from pccms.core import parse_period
from pccms.db import DEMO_CLINIC_PASSWORD, DEMO_OFFICER, init_db

TRACK = "/clinic/tracking"


def clinic(app, user="sunrise"):
    c = app.test_client()
    login(c, user, DEMO_CLINIC_PASSWORD)
    return c


def officer(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    return o


def rows_of(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True).lstrip("﻿"))))


# ------------------------------------------------------------------ the main database
def test_main_database_is_a_separate_file_with_realistic_data(app):
    assert Path(app.config["MAIN_DATABASE"]).is_file() and app.config["MAIN_DATABASE"] != app.config["DATABASE"]
    m = _main(app)
    for table, minimum in (
        ("policy_types", 4),
        ("insureds", 40),
        ("beneficiaries", 200),
        ("policies", 70),
        ("policy_beneficiaries", 300),
    ):
        assert m.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0] >= minimum, table
    assert {r[0] for r in m.execute("SELECT DISTINCT relationship FROM beneficiaries")} == {
        "Self",
        "Employee",
        "Spouse",
        "Child",
        "Parent",
    }
    assert {r[0] for r in m.execute("SELECT DISTINCT status FROM policies")} >= {"active", "suspended"}
    assert (
        m.execute(
            "SELECT COUNT(*) FROM insureds i WHERE (SELECT COUNT(*) FROM policies p WHERE p.insured_id=i.id)>=2"
        ).fetchone()[0]
        > 10
    )  # several policy types per insured
    assert (
        m.execute(
            "SELECT COUNT(*) FROM insureds i WHERE i.holder_type='Individual' AND NOT EXISTS (SELECT 1 FROM beneficiaries b WHERE b.insured_id=i.id AND b.relationship='Self')"
        ).fetchone()[0]
        == 0
    )
    assert m.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not PCCMS_has_table(app, "company_members") and not PCCMS_has_table(
        app, "insureds"
    )  # no member data inside the PCCMS database


def PCCMS_has_table(app, name):
    return _db(app).execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None


def test_main_database_enforces_its_own_rules(app):
    m = _main(app)
    pol = m.execute("SELECT * FROM policies WHERE id=?", (GOOD["policy_id"],)).fetchone()
    with pytest.raises(sqlite3.IntegrityError):  # duplicate policy number
        m.execute(
            "INSERT INTO policies(policy_no,policy_type,insured_id,plan_name,period_start,period_end,sum_insured_cents) VALUES (?,?,?,?,?,?,?)",
            (pol["policy_no"], pol["policy_type"], pol["insured_id"], "x", D1, D2, 100),
        )
    with pytest.raises(sqlite3.IntegrityError):  # period end before start
        m.execute(
            "INSERT INTO policies(policy_no,policy_type,insured_id,plan_name,period_start,period_end,sum_insured_cents) VALUES ('CHC/PPI/C-9999','CHC',?,?,?,?,?)",
            (pol["insured_id"], "x", D2, D1, 100),
        )
    other = m.execute("SELECT id FROM beneficiaries WHERE insured_id!=? LIMIT 1", (pol["insured_id"],)).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):  # a claim can only be registered for a covered person
        m.execute(
            "INSERT INTO claim_register(claim_no,notice_no,policy_id,beneficiary_id,notification_date,amount_cents,status,registered_by,registered_at) "
            "VALUES ('CLM-X','NTC-X',?,?,?,100,'registered','u','t')",
            (pol["id"], other, D1),
        )


def test_main_database_creation_is_idempotent_and_exportable(tmp_path):
    p = str(tmp_path / "m.sqlite3")
    maindb.create_main(p).close()
    before = sqlite3.connect(p).execute("SELECT COUNT(*) FROM insureds").fetchone()[0]
    maindb.create_main(p).close()
    assert (
        sqlite3.connect(p).execute("SELECT COUNT(*) FROM insureds").fetchone()[0] == before
    )  # second start does not duplicate
    out = tmp_path / "dump.sql"
    maindb.dump_sql(p, out)
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(out.read_text())  # the .sql file rebuilds the database
    assert (
        fresh.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        == sqlite3.connect(p).execute("SELECT COUNT(*) FROM policies").fetchone()[0]
    )


def test_register_claim_numbers_are_sequential_idempotent_and_validated(app):
    with app.app_context():
        m = _main(app)
        pol = m.execute("SELECT * FROM policies WHERE id=?", (GOOD["policy_id"],)).fetchone()
        reg = lambda n, **o: maindb.register_claim(
            n,
            o.get("pid", GOOD["policy_id"]),
            o.get("bid", GOOD["id"]),
            D2,
            o.get("cents", 1000),
            o.get("admit", D1),
            "PC-1",
            "C",
            "d",
            "off",
            "%d-05-01 10:00:00" % Y,
        )
        a, b = reg("NTC-T-1"), reg("NTC-T-2")
        assert int(b["claim_no"][-6:]) == int(a["claim_no"][-6:]) + 1
        assert reg("NTC-T-1")["claim_no"] == a["claim_no"]  # same notice -> same number
        for code, kw in (
            ("not_covered", dict(bid=999999)),
            ("outside_period", dict(admit="2001-01-01")),
            ("exceeds_sum_insured", dict(cents=pol["sum_insured_cents"] + 1)),
        ):
            with pytest.raises(maindb.MainDbError) as e:
                reg("NTC-T-%s" % code, **kw)
            assert e.value.code == code
        assert (
            maindb.db().execute("SELECT COUNT(*) FROM claim_register WHERE notice_no LIKE 'NTC-T-%'").fetchone()[0] == 2
        )  # refused ones left nothing behind


# ------------------------------------------------------------------ upgrade from the previous version
def test_upgrade_from_previous_schema_keeps_data(tmp_path):
    p = str(tmp_path / "old.sqlite3")
    con = sqlite3.connect(p)
    con.executescript(Path(__file__).with_name("legacy_schema_v5.sql").read_text())
    con.execute(
        "INSERT INTO clinics(clinic_code,clinic_name,license_no,tin,address,contact_name,contact_position,contact_phone,bank_name,bank_account_name,bank_account_number,created_at) "
        "VALUES ('PC-1','Old','L','T','A','n','p','012345','b','b','1','2025-01-01 00:00:00')"
    )
    con.execute(
        "INSERT INTO users(clinic_id,username,email,password_hash,role,created_at) VALUES (1,'old','o@x.com','x','clinic_admin','2025-01-01 00:00:00')"
    )
    con.execute(
        "INSERT INTO company_members(policy_no,member_name,birth_date,gender,insured_name,plan,period_start,period_end) VALUES ('PP-1','Old Member','1990-01-01','Male','Co','Plan A','2025-01-01','2025-12-31')"
    )
    con.execute(
        "INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,contact_number,admit_date,amount_cents,created_by,created_at,updated_at,member_id,birth_date,policy_no) "
        "VALUES ('NTC-2025-000001',1,'Co','Old Member','Male',35,'Flu','Outpatient','012345','2025-02-01',1000,1,'2025-02-01 00:00:00','2025-02-01 00:00:00',1,'1990-01-01','PP-1')"
    )
    con.commit()
    con.close()
    init_db(p).close()
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='company_members'").fetchone() is None
    assert not any(r[2] == "company_members" for r in con.execute("PRAGMA foreign_key_list(claims)"))
    cl = con.execute("SELECT * FROM claims").fetchone()
    assert (
        cl["patient_name"] == "Old Member" and cl["policy_no"] == "PP-1" and cl["member_id"] is None
    )  # snapshot kept, old member id cleared
    assert {"policy_id", "insured_id", "reg_policy_id", "company_name"} <= set(cl.keys())
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("UPDATE claims SET member_id=424242")  # ids of the main database are not foreign keys any more
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.rollback()
    con.close()
    init_db(p).close()  # running it again is harmless


def test_upgrade_from_pre_finance_statuses_maps_old_values(tmp_path):
    """Databases from before v13 have Outstanding / PaymentDone: they become Received / BringFromFinance and the new statuses work."""
    from pccms.db import SCHEMA

    p = str(tmp_path / "v12.sqlite3")
    new_list = "'Pending','Send','Received','Reject','BringToAcc','Settle','BringFromFinance','Paid'"
    old_list = "'Pending','Send','Received','Outstanding','PaymentDone','Reject','Paid'"
    text = SCHEMA.read_text()
    assert text.count(new_list) == 2
    con = sqlite3.connect(p)
    con.executescript(text.replace(new_list, old_list))
    con.execute(
        "INSERT INTO clinics(clinic_code,clinic_name,license_no,tin,address,contact_name,contact_position,contact_phone,bank_name,bank_account_name,bank_account_number,created_at) "
        "VALUES ('PC-1','Old','L','T','A','n','p','012345','b','b','1','2025-01-01 00:00:00')"
    )
    con.execute(
        "INSERT INTO users(clinic_id,username,email,password_hash,role,created_at) VALUES (1,'old','o@x.com','x','clinic_admin','2025-01-01 00:00:00')"
    )
    for i, st in enumerate(("Outstanding", "PaymentDone", "Paid", "Pending"), 1):
        con.execute(
            "INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,contact_number,admit_date,amount_cents,status,created_by,created_at,updated_at) "
            "VALUES (?,1,'Co','Pat','Male',35,'Flu','Outpatient','012345','2025-02-01',1000,?,1,'2025-02-01 00:00:00','2025-02-01 00:00:00')",
            ("NTC-2025-%06d" % i, st),
        )
        con.execute(
            "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id) VALUES (?,?,'2025-02-01 00:00:00',1)",
            (i, st),
        )
    con.commit()
    con.close()
    init_db(p).close()
    con = sqlite3.connect(p)
    assert [r[0] for r in con.execute("SELECT status FROM claims ORDER BY id")] == [
        "Received",
        "BringFromFinance",
        "Paid",
        "Pending",
    ]
    assert [r[0] for r in con.execute("SELECT status FROM claim_trackings ORDER BY id")] == [
        "Received",
        "BringFromFinance",
        "Paid",
        "Pending",
    ]
    con.execute("UPDATE claims SET status='BringToAcc' WHERE id=1")  # the new statuses are accepted now
    con.execute("UPDATE claims SET status='Settle' WHERE id=2")
    con.commit()
    con.close()
    init_db(p).close()  # running it again changes nothing
    con = sqlite3.connect(p)
    assert [r[0] for r in con.execute("SELECT status FROM claims ORDER BY id")] == [
        "BringToAcc",
        "Settle",
        "Paid",
        "Pending",
    ]
    con.close()


# ------------------------------------------------------------------ Tracking page
def test_tracking_page_and_new_record_flow(app):
    c = clinic(app)
    html = c.get(TRACK).get_data(as_text=True)
    assert (
        'name="insured"' in html and 'name="beneficiary"' in html and "Tracking" in html
    )  # two inputs: insured and beneficiary
    assert (
        'href="/clinic/tracking"' in html and 'href="/clinic/analysis"' in html and 'href="/clinic/reports"' not in html
    )  # menu entries
    assert (
        c.get("/clinic/patients/new").status_code == 302
        and "/clinic/tracking" in c.get("/clinic/patients/new").location
    )  # no record without Tracking
    v = verify(c)
    assert v["result"] == "valid"
    page = c.get(v["new_url"]).get_data(as_text=True)
    assert 'id="rec"' in page and GOOD["name"] in page and GOOD["policy_no"] in page and "Policy period" in page
    assert c.get("/clinic/home").status_code == 404
    assert (
        c.get("/clinic/patients").get_data(as_text=True).count('href="/clinic/tracking"') >= 2
    )  # '+ New Record' leads to Tracking
    # search lists every policy of the beneficiary (full number, type, period) with a New Record button
    h = c.get(TRACK + "?insured_id=%d&beneficiary=%s" % (GOOD["insured_id"], GOOD["name"].split()[0])).get_data(
        as_text=True
    )
    assert GOOD["policy_no"] in h and "New Record" in h and 'action="/clinic/tracking/new"' in h
    import re

    ids = re.search(r'name="beneficiary_id" value="(\d+)"><input type="hidden" name="policy_id" value="(\d+)"', h)
    from test_flow import post

    r = post(c, "/clinic/tracking/new", dict(beneficiary_id=ids.group(1), policy_id=ids.group(2)), TRACK)
    assert r.status_code == 302 and "/clinic/patients/new?v=" in r.location
    assert post(c, "/clinic/tracking/new", dict(beneficiary_id="1", policy_id="999999"), TRACK).status_code == 302
    assert "Type at least 2" in c.get(TRACK + "?insured=a").get_data(as_text=True)
    # recent checks are listed
    assert "Recent card checks" in c.get(TRACK).get_data(as_text=True)


def verify(c, **kw):
    from test_flow import verify as v

    return v(c, **kw).get_json()


def test_clinics_cannot_use_each_others_card_checks(app):
    a, b = clinic(app), clinic(app, "riverside")
    v = verify(a)
    assert b.get(v["new_url"]).status_code == 302  # another clinic's check is not valid for it
    assert b.get(v["new_url"], follow_redirects=True).status_code == 200


def test_lookup_endpoints_are_json_and_robust(app):
    c = clinic(app)
    for url in (
        "/clinic/lookup/insureds",
        "/clinic/lookup/insureds?q=",
        "/clinic/lookup/insureds?q=" + "a" * 500,
        "/clinic/lookup/insureds?q=%00%00",
    ):
        assert c.get(url).status_code == 200 and "rows" in c.get(url).get_json()
    for url in (
        "/clinic/lookup/insureds/999999",
        "/clinic/lookup/beneficiaries/999999",
        "/clinic/lookup/insureds/abc",
        "/clinic/lookup/beneficiaries/99999999999999999999999",
    ):
        r = c.get(url)
        assert r.status_code == 404 and r.is_json, url
    assert officer(app).get("/clinic/lookup/insureds?q=so").status_code == 403


# ------------------------------------------------------------------ Documents / Payments: Add button
def test_document_page_uses_add_buttons_not_checkboxes(app):
    html = clinic(app).get("/clinic/documents").get_data(as_text=True)
    assert "data-add" in html and 'id="add-all"' in html and 'id="basket"' in html
    assert 'type="checkbox" name="claim_id"' in html and " hidden" in html  # the form still posts claim_id
    assert 'id="select-all"' not in html
    form_tag = re.search(r'<form\b[^>]*\bid="batch-form"[^>]*>', html).group(0)
    assert "data-add=" not in form_tag  # labels must not collide with the button attribute


def test_added_records_make_one_batch(app):
    c = clinic(app)
    db = _db(app)
    ids = [
        r[0]
        for r in db.execute(
            "SELECT c.id FROM claims c JOIN clinics cl ON cl.id=c.clinic_id JOIN users u ON u.clinic_id=cl.id WHERE u.username='sunrise' AND c.status='Pending' LIMIT 2"
        )
    ]
    assert len(ids) == 2
    r = post(c, "/clinic/documents", {"claim_id": [str(i) for i in ids], "signed_by": "Dr X"}, "/clinic/documents")
    assert r.status_code == 302 and "/slip" in r.location
    assert (
        db.execute("SELECT COUNT(*) FROM claims WHERE id IN (%d,%d) AND status='Send'" % tuple(ids)).fetchone()[0] == 2
    )


# ------------------------------------------------------------------ Transmittal History
def test_transmittal_history_filter_by_type_date_and_text(app):
    c = clinic(app)
    db = _db(app)
    cid = db.execute("SELECT clinic_id FROM users WHERE username='sunrise'").fetchone()[0]
    nd = db.execute(
        "SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type='document_submission'", (cid,)
    ).fetchone()[0]
    np_ = db.execute(
        "SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type='payment_settlement'", (cid,)
    ).fetchone()[0]
    assert nd and np_
    html = c.get("/clinic/batches?type=payment_settlement").get_data(as_text=True)
    assert html.count("PAY-PC-") == min(np_, 20) and "DOC-PC-" not in html
    html = c.get("/clinic/batches?type=document_submission").get_data(as_text=True)
    assert "PAY-PC-" not in html and "DOC-PC-" in html
    assert "DOC-PC-" not in c.get("/clinic/batches?from=2999-01-01").get_data(as_text=True)
    assert "DOC-PC-" in c.get("/clinic/batches?s=DOC").get_data(as_text=True) and "PAY-PC-" not in c.get(
        "/clinic/batches?s=DOC"
    ).get_data(as_text=True)
    assert (
        c.get("/clinic/batches?type=bogus&from=zzz&to=2026-1-1").status_code == 200
    )  # bad filter values are ignored, never 500
    assert "Download report" in c.get("/clinic/batches").get_data(as_text=True)


def test_transmittal_export_respects_filter_and_clinic(app):
    c = clinic(app)
    allr = rows_of(c.get("/clinic/batches/export.csv"))
    pay = rows_of(c.get("/clinic/batches/export.csv?type=payment_settlement"))
    assert allr[0][0] == "Batch No" and len(allr) > len(pay) > 1
    assert {r[1] for r in pay[1:]} == {"Payment"} and all(
        r[0].startswith("PAY-PC-0001") for r in pay[1:]
    )  # Sunrise = PC-0001 only
    r = c.get("/clinic/batches/export.csv")
    assert r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
    assert sum(float(x[9]) for x in allr[1:]) > 0
    # totals in the export equal the totals in the history
    db = _db(app)
    cid = db.execute("SELECT clinic_id FROM users WHERE username='sunrise'").fetchone()[0]
    assert (
        round(sum(float(x[9]) for x in allr[1:]) * 100)
        == db.execute("SELECT SUM(total_cents) FROM transmittal_batches WHERE clinic_id=?", (cid,)).fetchone()[0]
    )
    assert officer(app).get("/clinic/batches/export.csv").status_code == 403


# ------------------------------------------------------------------ Data Analysis (replaces Reports): filters, statistics, Excel
def xlsx_rows(resp, sheet="Records"):
    import io

    from openpyxl import load_workbook

    assert (
        resp.status_code == 200
        and "spreadsheetml" in resp.mimetype
        and "attachment" in resp.headers["Content-Disposition"]
    )
    return [list(r) for r in load_workbook(io.BytesIO(resp.data))[sheet].iter_rows(values_only=True)]


def test_reports_page_is_gone_and_analysis_has_filters_and_excel(app):
    import datetime

    c = clinic(app)
    db = _db(app)
    assert c.get("/clinic/reports").status_code == 404
    cid = db.execute("SELECT clinic_id FROM users WHERE username='sunrise'").fetchone()[0]
    day = db.execute(
        "SELECT admit_date FROM claims WHERE clinic_id=? GROUP BY admit_date ORDER BY COUNT(*) DESC LIMIT 1", (cid,)
    ).fetchone()[0]
    d = datetime.date.fromisoformat(day)
    y, w, _ = d.isocalendar()
    for kind, val in (("day", day), ("week", "%d-W%02d" % (y, w)), ("month", day[:7]), ("year", day[:4])):
        _, _, s, e = parse_period(kind, val)
        expect = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_cents),0) FROM claims WHERE clinic_id=? AND admit_date BETWEEN ? AND ?",
            (cid, s, e),
        ).fetchone()
        r = xlsx_rows(c.get("/clinic/analysis/export.xlsx?period=%s&value=%s" % (kind, val)))
        assert len(r) - 1 == expect[0] and round(sum(x[13] for x in r[1:]) * 100) == expect[1], (kind, val)
        assert c.get("/clinic/analysis?period=%s&value=%s" % (kind, val)).status_code == 200
    assert xlsx_rows(c.get("/clinic/analysis/export.xlsx?period=day&value=1999-01-01"))[1:] == []
    assert xlsx_rows(c.get("/clinic/analysis/export.xlsx"))[0][:2] == ["Notice No", "Insured"]
    stats = xlsx_rows(c.get("/clinic/analysis/export.xlsx"), "Statistics")
    assert stats[0][0] == "Status" and stats[-1][0] == "Total" or any(r[0] == "Total" for r in stats)
    page = c.get("/clinic/analysis").get_data(as_text=True)
    assert "export.xlsx" in page and 'name="status"' in page and "Statistics" in page


def test_analysis_status_claimcode_and_text_filters(app):
    c = clinic(app)
    db = _db(app)
    cid = db.execute("SELECT clinic_id FROM users WHERE username='sunrise'").fetchone()[0]
    allr = xlsx_rows(c.get("/clinic/analysis/export.xlsx"))
    two = xlsx_rows(c.get("/clinic/analysis/export.xlsx?status=Pending&status=Paid"))
    assert len(allr) == db.execute("SELECT COUNT(*) FROM claims WHERE clinic_id=?", (cid,)).fetchone()[0] + 1
    assert 1 < len(two) < len(allr) and {r[14] for r in two[1:]} <= {"Pending", "Paid"}
    one = db.execute("SELECT patient_name, claim_type FROM claims WHERE clinic_id=? LIMIT 1", (cid,)).fetchone()
    r = xlsx_rows(c.get("/clinic/analysis/export.xlsx?type=%s&s=%s" % (one["claim_type"], one["patient_name"][:4])))
    assert len(r) > 1 and all(x[9] == one["claim_type"] for x in r[1:])
    page = c.get("/clinic/analysis?status=Reject").get_data(as_text=True)
    assert "Reject" in page


def test_analysis_is_scoped_to_the_clinic_and_survives_bad_input(app):
    a, b = clinic(app), clinic(app, "riverside")
    na = {r[0] for r in xlsx_rows(a.get("/clinic/analysis/export.xlsx"))[1:]}
    nb = {r[0] for r in xlsx_rows(b.get("/clinic/analysis/export.xlsx"))[1:]}
    assert na and nb and not (na & nb)
    for q in (
        "period=zzz",
        "value=%27",
        "period=week&value=2026-W99",
        "period=month&value=2026-13",
        "basis=zzz",
        "period=day&value=" + "9" * 400,
        "type=%27",
        "s=%25%5F",
    ):
        assert (
            a.get("/clinic/analysis?" + q).status_code == 200
            and a.get("/clinic/analysis/export.xlsx?" + q).status_code == 200
        ), q
    assert (
        officer(app).get("/clinic/analysis").status_code == 403
        and officer(app).get("/clinic/analysis/export.xlsx").status_code == 403
    )


def test_excel_blocks_formula_injection(app):
    c = clinic(app)
    db = _db(app)
    db.execute(
        "UPDATE claims SET diagnosis='=HYPERLINK(\"http://x\")' WHERE id=(SELECT MIN(id) FROM claims WHERE clinic_id=(SELECT clinic_id FROM users WHERE username='sunrise'))"
    )
    db.commit()
    assert any(str(x[8]).startswith("'=HYPERLINK") for x in xlsx_rows(c.get("/clinic/analysis/export.xlsx"))[1:])


# ------------------------------------------------------------------ officer: no claim number generation any more
def test_officer_has_no_claim_number_form(app):
    c = clinic(app)
    post(c, "/clinic/patients/new", claim_data(c), TRACK)
    o = officer(app)
    db = _db(app)
    cid = db.execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL").fetchone()[0]
    page = o.get("/claims/%d" % cid).get_data(as_text=True)
    assert "Generate claim number" not in page and 'id="register"' not in page and "Main system" not in page
    assert o.get("/officer/claims/%d/main-payload.json" % cid).status_code == 404


def test_demo_claims_are_consistent_with_the_main_database(app):
    db, m = _db(app), _main(app)
    bad = 0
    for c in db.execute("SELECT * FROM claims"):
        p = m.execute("SELECT * FROM policies WHERE id=?", (c["policy_id"],)).fetchone()
        covered = m.execute(
            "SELECT 1 FROM policy_beneficiaries WHERE policy_id=? AND beneficiary_id=?",
            (c["policy_id"], c["member_id"]),
        ).fetchone()
        b = m.execute("SELECT * FROM beneficiaries WHERE id=?", (c["member_id"],)).fetchone()
        if not (
            p
            and covered
            and b
            and b["full_name"] == c["patient_name"]
            and b["birth_date"] == c["birth_date"]
            and p["policy_no"] == c["policy_no"]
            and p["period_start"] <= c["admit_date"] <= p["period_end"]
        ):
            bad += 1
        assert c["company_claim_no"] is None  # the main system is not involved in this version
    assert bad == 0


# ------------------------------------------------------------------ v7: policy numbers, types, plans, admit date, report status filter
def test_main_db_policy_types_numbers_and_plans(app):
    from pccms import maindb

    m = _main(app)
    assert [r[0] for r in m.execute("SELECT code FROM policy_types ORDER BY code")] == ["CHC", "IHC", "PA", "WM"]
    nos = m.execute("SELECT policy_no, policy_type, plan_name FROM policies").fetchall()
    assert nos and all(maindb.valid_policy_no(r["policy_no"], r["policy_type"]) for r in nos)
    assert {r["policy_type"] for r in nos} == {"CHC", "IHC", "PA", "WM"}
    assert {r["plan_name"] for r in nos} <= {"Standard Care", "Executive Care", "Premium Care", "Platinum Care"}
    for ok in (
        "CHC/PPI/CR10-1085",
        "CHC/PPI/C-1050",
        "CHC/PPI/CR1-1000",
        "PA/PPI/CR-1095",
        "IHC/PPI/CR10-1085",
        "WM/PPI/C-10500",
    ):
        assert maindb.valid_policy_no(ok), ok
    for bad in (
        "CHC/PPI/C1-1050",
        "CHC/PPI/CR100-1000",
        "CHC/PPI/CR1-100",
        "XX/PPI/C-1000",
        "CHC/PPI/CR-10a0",
        "PA/PPI/CR1-1000 ",
    ):
        assert not maindb.valid_policy_no(bad), bad
    with pytest.raises(sqlite3.IntegrityError):
        m.execute(
            "INSERT INTO policies(policy_no,policy_type,insured_id,plan_name,period_start,period_end,sum_insured_cents) VALUES ('PA/PPI/C-9998','CHC',1,'x','2026-01-01','2026-12-31',100)"
        )


def test_new_record_shows_policy_and_checks_admit_date(app):
    c = clinic(app)
    m = _main(app)
    pol = m.execute("SELECT * FROM policies WHERE id=?", (GOOD["policy_id"],)).fetchone()
    h = c.get(TRACK + "?insured_id=%d&beneficiary=%s" % (pol["insured_id"], GOOD["name"].split()[0])).get_data(
        as_text=True
    )
    assert (
        'action="/clinic/tracking/new"' in h
        and pol["policy_no"] in h
        and pol["plan_name"] in h
        and 'name="admit_date"' not in h
    )  # no admit date on Tracking
    from test_flow import post

    r = post(c, "/clinic/tracking/new", dict(beneficiary_id=GOOD["id"], policy_id=GOOD["policy_id"]), TRACK)
    page = c.get(r.location).get_data(as_text=True)
    assert (
        pol["policy_no"] in page
        and pol["period_start"] in page
        and pol["period_end"] in page
        and pol["plan_name"] in page
    )
    assert (
        'min="%s"' % pol["period_start"] in page and "data-period-msg" in page
    )  # the form alerts on an admit date outside the period
    d = claim_data(c, verification_id=r.location.split("v=")[1], admit_date="1999-01-01")
    bad = post(c, "/clinic/patients/new", d, r.location)
    assert bad.status_code == 200 and "outside the policy period" in bad.get_data(
        as_text=True
    )  # and the server refuses to save it
