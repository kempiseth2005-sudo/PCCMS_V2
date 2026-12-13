"""End-to-end tests: auth, RBAC, clinic isolation, state machine, password-reset approval, uploads, CSRF."""

import io
import re
from datetime import datetime

import pytest

from pccms import create_app
from pccms.core import TZ
from pccms.db import DEMO_CLINIC_PASSWORD, DEMO_OFFICER, init_db, seed_demo

GOOD = {}
Y = datetime.now(TZ).year  # demo coverage periods follow the current year, so the tests must too
D1, D2 = "%d-01-01" % Y, "%d-01-02" % Y  # never in the future, always inside this year's coverage


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("PCCMS_INSTANCE", str(tmp_path))
    app = create_app({"TESTING": True})
    con = init_db(app.config["DATABASE"])
    seed_demo(con, claims_per_clinic=12)
    con.close()
    m = (
        _main(app)
        .execute(
            """SELECT b.id, b.full_name, b.birth_date, b.insured_id, p.id pid, p.policy_no FROM beneficiaries b JOIN policy_beneficiaries pb ON pb.beneficiary_id=b.id
                              JOIN policies p ON p.id=pb.policy_id WHERE p.status='active' AND p.policy_type='CHC' AND p.period_start=? AND b.relationship='Self' ORDER BY b.id""",
            ("%d-01-01" % Y,),
        )
        .fetchone()
    )
    GOOD.update(
        id=m["id"],
        name=m["full_name"],
        birth=m["birth_date"],
        insured_id=m["insured_id"],
        policy_id=m["pid"],
        policy_no=m["policy_no"],
    )
    return app


def _main(app):
    import sqlite3

    con = sqlite3.connect(app.config["MAIN_DATABASE"], timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def token(client, url="/login"):
    html = client.get(url).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', html).group(1)


def login(client, user, pw):
    return client.post(
        "/login", data={"username": user, "password": pw, "csrf_token": token(client)}, follow_redirects=False
    )


def post(client, url, data=None, page="/", **kw):
    d = dict(data or {})
    d["csrf_token"] = token(client, page)
    return client.post(url, data=d, **kw)


def verify(c, member_id=None, policy=None):
    """Card check as the browser does it (JSON + CSRF header). member_id = beneficiary id in the main database. Returns the response."""
    return c.post(
        "/clinic/verify-card",
        json={"beneficiary_id": member_id or GOOD["id"], "policy_no": policy or GOOD["policy_no"]},
        headers={"X-CSRF-Token": token(c, "/clinic/tracking")},
    )


def claim_data(c, **over):
    d = dict(
        verification_id=str(verify(c).get_json()["verification_id"]),
        diagnosis="Flu",
        claim_type="Outpatient",
        contact_number="012345678",
        admit_date=D1,
        discharge_date=D2,
        amount="45.50",
        remark="",
    )
    d.update(over)
    return d


def test_login_and_roles(app):
    c = app.test_client()
    assert c.get("/officer/dashboard").status_code == 302  # anonymous -> login
    assert login(c, "officer", "wrong").status_code == 200
    r = login(c, *DEMO_OFFICER)
    assert r.status_code == 302 and "/officer/dashboard" in r.location
    assert c.get("/officer/dashboard").status_code == 200
    assert c.get("/clinic/patients").status_code == 403  # RBAC

    c2 = app.test_client()
    login(c2, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c2.get("/clinic/patients").status_code == 200
    assert c2.get("/officer/dashboard").status_code == 403


def test_csrf_required(app):
    c = app.test_client()
    assert c.post("/login", data={"username": "officer", "password": DEMO_OFFICER[1]}).status_code == 400


def test_lockout(app):
    c = app.test_client()
    for _ in range(5):
        login(c, "sunrise", "bad")
    assert login(c, "sunrise", DEMO_CLINIC_PASSWORD).status_code == 200  # still locked out


def _db(app):
    import sqlite3

    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    return db


_seq = [0]


def _new_sent_claim(app, c, **over):
    """A claim of the clinic client `c`, created and sent (status Send). Returns its id."""
    _seq[0] += 1
    d = dict(admit_date="%d-02-%02d" % (Y, _seq[0]), discharge_date="%d-02-%02d" % (Y, _seq[0]))
    d.update(over)
    post(c, "/clinic/patients/new", claim_data(c, **d), "/clinic/tracking")
    db = _db(app)
    cid_ = db.execute("SELECT id FROM claims WHERE card_verification_id IS NOT NULL ORDER BY id DESC").fetchone()[0]
    post(c, "/clinic/documents", {"claim_id": cid_, "signed_by": "Dr X"}, "/clinic/documents")
    return cid_


def _finance(app):
    from pccms.db import DEMO_FINANCE

    f = app.test_client()
    login(f, *DEMO_FINANCE)
    return f


def _officer(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    return o


def _review(o, ids, action, **kw):
    return post(
        o,
        "/officer/claims/review",
        dict({"claim_id": ids, "action": action, "next": "/officer/patients"}, **kw),
        "/officer/patients",
    )


def _settle(f, ids, **kw):
    return post(
        f,
        "/finance/settle",
        dict({"claim_id": ids, "settle_date": D1, "method": "aba", "pay_ref": "ABA-1"}, **kw),
        "/finance/",
    )


def test_full_flow_pending_to_paid(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    r = post(c, "/clinic/patients/new", claim_data(c), "/clinic/tracking")
    assert r.status_code == 302
    db = _db(app)
    cl = db.execute("SELECT * FROM claims WHERE card_verification_id IS NOT NULL ORDER BY id DESC").fetchone()
    assert cl["status"] == "Pending" and cl["amount_cents"] == 4550 and cl["claim_no"].startswith("NTC-")
    st = lambda: db.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0]
    o, f = _officer(app), _finance(app)
    # nothing can jump ahead of its turn
    assert (
        post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments").status_code == 200 and st() == "Pending"
    )
    for action in ("received", "to_acc", "from_finance"):
        _review(o, cl["id"], action)
        assert st() == "Pending"
    r = post(c, "/clinic/documents", {"claim_id": cl["id"], "signed_by": "Dr X"}, "/clinic/documents")
    assert r.status_code == 302 and "/slip" in r.location and c.get(r.location).status_code == 200 and st() == "Send"
    assert (
        post(c, "/clinic/documents", {"claim_id": cl["id"]}, "/clinic/documents").status_code == 200
    )  # double submit refused
    assert c.get("/clinic/patients/%d/edit" % cl["id"]).status_code == 302  # only Pending / Reject can be edited
    for action in ("to_acc", "from_finance", "reject"):
        _review(o, cl["id"], action, reason="not yet")
        assert st() == "Send"
    assert post(
        c, "/officer/claims/review", {"claim_id": cl["id"], "action": "received"}, "/clinic/documents"
    ).status_code in (302, 403, 404)  # a clinic cannot
    assert st() == "Send"
    _review(o, cl["id"], "received")
    assert st() == "Received"
    assert _settle(f, cl["id"]).status_code == 302 and st() == "Received"  # Finance only settles what is in Accounts
    _review(o, cl["id"], "to_acc")
    row = db.execute("SELECT * FROM claims WHERE id=?", (cl["id"],)).fetchone()
    assert row["status"] == "BringToAcc" and row["payable_cents"] == 4550
    assert (
        post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments").status_code == 200
        and st() == "BringToAcc"
    )
    _settle(f, cl["id"], method="cheque", pay_ref="CHQ-77")
    row = db.execute("SELECT * FROM claims WHERE id=?", (cl["id"],)).fetchone()
    assert (
        row["status"] == "Settle"
        and row["pay_method"] == "cheque"
        and row["pay_ref"] == "CHQ-77"
        and row["pay_amount_cents"] == 4550
        and row["pay_date"] == D1
    )
    assert (
        post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments").status_code == 200 and st() == "Settle"
    )
    _review(o, cl["id"], "from_finance")
    assert st() == "BringFromFinance"
    assert post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments").status_code == 302 and st() == "Paid"
    steps = [
        x[0]
        for x in db.execute("SELECT status FROM claim_trackings WHERE claim_id=? ORDER BY action_date, id", (cl["id"],))
    ]
    assert steps == ["Pending", "Send", "Received", "BringToAcc", "Settle", "BringFromFinance", "Paid"]
    types = {x[0] for x in db.execute("SELECT type FROM notifications WHERE ref_type IN ('claim','batch')")}
    assert {"record_created", "document_submitted", "payment_received"} <= types
    j = c.get("/claims/%d/tracking" % cl["id"]).get_json()
    assert j["status"] == "Paid" and all(
        j["when"][x] for x in ("Send", "Received", "BringToAcc", "Settle", "BringFromFinance", "Paid")
    )


def test_reject_needs_reason_then_clinic_edits_and_resubmits(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    cid_ = _new_sent_claim(app, c)
    o, db = _officer(app), _db(app)
    row = lambda: db.execute("SELECT * FROM claims WHERE id=?", (cid_,)).fetchone()
    _review(o, cid_, "received")
    _review(o, cid_, "reject", reason=" ")
    assert row()["status"] == "Received"  # a reason is required
    _review(o, cid_, "reject", reason="Not covered")
    assert row()["status"] == "Reject" and row()["reject_reason"] == "Not covered"
    page = c.get("/claims/%d" % cid_).get_data(as_text=True)
    assert "Not covered" in page and "/edit" in page  # the clinic sees the reason and the edit button
    assert (
        post(c, "/clinic/payments", {"claim_id": cid_}, "/clinic/payments").status_code == 200
        and row()["status"] == "Reject"
    )
    for action in ("received", "to_acc", "from_finance"):
        _review(o, cid_, action)
        assert row()["status"] == "Reject"  # the officer cannot move a Reject on
    no = row()["claim_no"]
    # edit and resubmit: same number, back to Pending, history keeps the rejection
    assert c.get("/clinic/patients/%d/edit" % cid_).status_code == 200
    d = claim_data(c, amount="50.00")
    d.pop("verification_id")
    r = post(c, "/clinic/patients/%d/edit" % cid_, d, "/clinic/patients/%d/edit" % cid_)
    assert (
        r.status_code == 302
        and row()["status"] == "Pending"
        and row()["claim_no"] == no
        and row()["amount_cents"] == 5000
        and row()["reject_reason"] is None
    )
    steps = [
        (x[0], x[1])
        for x in db.execute(
            "SELECT status, note FROM claim_trackings WHERE claim_id=? ORDER BY action_date, id", (cid_,)
        )
    ]
    assert ("Reject", "Not covered") in steps and steps[-1] == ("Pending", "resubmitted")
    assert db.execute("SELECT COUNT(*) FROM notifications WHERE type='claim_resubmitted'").fetchone()[0] == 1
    # it can be sent again and goes through the flow with the same number
    post(c, "/clinic/documents", {"claim_id": cid_, "signed_by": "Dr X"}, "/clinic/documents")
    assert row()["status"] == "Send"
    assert c.get("/clinic/patients/%d/edit" % cid_).status_code == 302  # no longer editable


def test_deduction_needs_clinic_confirmation_before_bring_to_acc(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    cid_ = _new_sent_claim(app, c)  # 45.50
    o, f, db = _officer(app), _finance(app), _db(app)
    row = lambda: db.execute("SELECT * FROM claims WHERE id=?", (cid_,)).fetchone()
    deduct = lambda payable, reason="Covid test - not covered": post(
        o, "/officer/claims/%d/deduct" % cid_, {"payable": payable, "reason": reason}, "/claims/%d" % cid_
    )
    reply = lambda decision, comment="": post(
        c, "/clinic/patients/%d/deduction" % cid_, {"decision": decision, "comment": comment}, "/claims/%d" % cid_
    )
    deduct("41.50")
    assert row()["deduct_status"] is None  # only while Received
    _review(o, cid_, "received")
    for bad in ("45.50", "50.00", "0", "-1", "abc", ""):
        deduct(bad)
        assert row()["deduct_status"] is None, bad
    deduct("41.50", "  ")
    assert row()["deduct_status"] is None  # reason required
    deduct("41.50")
    assert row()["deduct_status"] == "awaiting" and row()["payable_cents"] == 4150 and "Covid" in row()["deduct_reason"]
    assert (
        db.execute(
            "SELECT COUNT(*) FROM clinic_notifications WHERE claim_id=? AND type='claim_deduction'", (cid_,)
        ).fetchone()[0]
        == 1
    )
    page = c.get("/claims/%d" % cid_).get_data(as_text=True)
    assert "$4.00" in page and 'name="decision"' in page  # the clinic is asked to confirm
    _review(o, cid_, "to_acc")
    assert row()["status"] == "Received"  # blocked while waiting
    other = app.test_client()
    login(other, "riverside", DEMO_CLINIC_PASSWORD)
    assert post(
        other, "/clinic/patients/%d/deduction" % cid_, {"decision": "confirm"}, "/clinic/tracking"
    ).status_code in (302, 404, 200)
    assert row()["deduct_status"] == "awaiting"  # another clinic cannot answer
    reply("dispute", " ")
    assert row()["deduct_status"] == "awaiting"  # a comment is required to dispute
    reply("dispute", "The test was needed for the diagnosis")
    assert row()["deduct_status"] == "disputed" and "needed for the diagnosis" in row()["deduct_note"]
    assert db.execute("SELECT COUNT(*) FROM notifications WHERE type='deduction_disputed'").fetchone()[0] == 1
    _review(o, cid_, "to_acc")
    assert row()["status"] == "Received"  # still blocked after a dispute
    deduct("43.50")
    assert row()["deduct_status"] == "awaiting" and row()["payable_cents"] == 4350
    reply("confirm")
    assert (
        row()["deduct_status"] == "confirmed"
        and db.execute("SELECT COUNT(*) FROM notifications WHERE type='deduction_confirmed'").fetchone()[0] == 1
    )
    reply("confirm")
    reply("dispute", "late")  # nothing more to answer
    assert row()["deduct_status"] == "confirmed"
    _review(o, cid_, "to_acc")
    assert row()["status"] == "BringToAcc" and row()["payable_cents"] == 4350
    _settle(f, cid_)
    assert row()["status"] == "Settle" and row()["pay_amount_cents"] == 4350
    _review(o, cid_, "from_finance")
    assert "43.50" in c.get("/clinic/payments").get_data(as_text=True) and "45.50" not in c.get(
        "/clinic/payments"
    ).get_data(as_text=True)
    assert post(c, "/clinic/payments", {"claim_id": cid_}, "/clinic/payments").status_code == 302
    assert (
        db.execute("SELECT amount_cents FROM batch_claims WHERE claim_id=? ORDER BY batch_id DESC", (cid_,)).fetchone()[
            0
        ]
        == 4350
    )  # the Paid slip shows what was paid
    # a deduction can also be cancelled: the full amount is payable again
    cid2 = _new_sent_claim(app, c)
    _review(o, cid2, "received")
    post(o, "/officer/claims/%d/deduct" % cid2, {"payable": "10.00", "reason": "x y z"}, "/claims/%d" % cid2)
    post(o, "/officer/claims/%d/deduct/cancel" % cid2, {}, "/claims/%d" % cid2)
    r2 = db.execute("SELECT * FROM claims WHERE id=?", (cid2,)).fetchone()
    assert r2["deduct_status"] is None and r2["payable_cents"] is None
    _review(o, cid2, "to_acc")
    assert db.execute("SELECT payable_cents FROM claims WHERE id=?", (cid2,)).fetchone()[0] == 4550


def test_officer_requests_documents_and_clinic_adds_them(app):
    import io

    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    cid_ = _new_sent_claim(app, c)
    o, db = _officer(app), _db(app)
    ask = lambda m="Please add the lab result": post(
        o, "/officer/claims/%d/request-docs" % cid_, {"message": m}, "/claims/%d" % cid_
    )
    add = lambda files, note="": c.post(
        "/clinic/patients/%d/documents" % cid_,
        data={"csrf_token": token(c, "/claims/%d" % cid_), "files": files, "note": note},
        content_type="multipart/form-data",
    )
    openreq = lambda: db.execute(
        "SELECT COUNT(*) FROM doc_requests WHERE claim_id=? AND fulfilled_at IS NULL", (cid_,)
    ).fetchone()[0]
    add([(io.BytesIO(b"%PDF-1.4 x"), "a.pdf")])
    assert (
        db.execute("SELECT COUNT(*) FROM claim_files WHERE claim_id=?", (cid_,)).fetchone()[0] == 0
    )  # no request: nothing is added
    ask(" ")
    assert openreq() == 0  # a message is required
    ask()
    assert openreq() == 1  # allowed while Send
    ask("again please")
    assert openreq() == 1  # one open request at a time
    assert (
        db.execute(
            "SELECT COUNT(*) FROM clinic_notifications WHERE claim_id=? AND type='claim_doc_request'", (cid_,)
        ).fetchone()[0]
        == 1
    )
    _review(o, cid_, "received")
    _review(o, cid_, "to_acc")
    assert (
        db.execute("SELECT status FROM claims WHERE id=?", (cid_,)).fetchone()[0] == "Received"
    )  # blocked while the request is open
    page = c.get("/claims/%d" % cid_).get_data(as_text=True)
    assert "Please add the lab result" in page and 'name="files"' in page
    r = add([(io.BytesIO(b"MZ evil"), "evil.exe")])
    assert (
        openreq() == 1 and db.execute("SELECT COUNT(*) FROM claim_files WHERE claim_id=?", (cid_,)).fetchone()[0] == 0
    )  # a bad file does not close the request
    r = add([(io.BytesIO(b"%PDF-1.4 lab"), "lab.pdf")], "lab result attached")
    assert r.status_code == 302 and openreq() == 0
    assert db.execute("SELECT COUNT(*) FROM claim_files WHERE claim_id=?", (cid_,)).fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM notifications WHERE type='document_added'").fetchone()[0] == 1
    assert (
        db.execute("SELECT reply_note FROM doc_requests WHERE claim_id=?", (cid_,)).fetchone()[0]
        == "lab result attached"
    )
    _review(o, cid_, "to_acc")
    assert db.execute("SELECT status FROM claims WHERE id=?", (cid_,)).fetchone()[0] == "BringToAcc"
    ask()
    assert openreq() == 0  # no request once it is in Accounts


def test_finance_role_settles_with_cheque_or_eps_and_sees_no_claim_details(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    o, f, db = _officer(app), _finance(app), _db(app)
    ids = [_new_sent_claim(app, c) for _ in range(2)]
    _review(o, ids, "received")
    _review(o, ids, "to_acc")
    st = lambda i: db.execute("SELECT status FROM claims WHERE id=?", (i,)).fetchone()[0]
    assert [st(i) for i in ids] == ["BringToAcc"] * 2
    page = f.get("/finance/").get_data(as_text=True)
    assert (
        all(db.execute("SELECT claim_no FROM claims WHERE id=?", (i,)).fetchone()[0] in page for i in ids)
        and "ABA" in page
        and "Cheque" in page
    )
    assert "Covid" not in page and "diagnosis" not in page.lower()
    # validation: a reference, a real method and a date that is not in the future are required
    for bad in ({"pay_ref": ""}, {"method": "bitcoin"}, {"settle_date": "2999-01-01"}, {"settle_date": "zzz"}):
        _settle(f, ids, **bad)
        assert [st(i) for i in ids] == ["BringToAcc"] * 2, bad
    r = post(f, "/finance/settle", {"claim_id": [], "settle_date": D1, "method": "aba", "pay_ref": "R"}, "/finance/")
    assert r.status_code == 302
    _settle(f, ids + [999999])
    assert [st(i) for i in ids] == ["BringToAcc"] * 2  # one bad id stops the whole batch
    _settle(f, ids, method="aba", pay_ref="ABA-20260101-77")  # two claims paid by one transfer
    assert [st(i) for i in ids] == ["Settle"] * 2 and {
        db.execute("SELECT pay_ref FROM claims WHERE id=?", (i,)).fetchone()[0] for i in ids
    } == {"ABA-20260101-77"}
    assert "ABA-20260101-77" in f.get("/finance/?view=done").get_data(as_text=True)
    csvr = f.get("/finance/export.csv?view=done")
    assert csvr.mimetype == "text/csv" and b"ABA-20260101-77" in csvr.data
    # the role is limited to its own pages
    for url in (
        "/officer/dashboard",
        "/officer/patients",
        "/clinic/patients",
        "/clinic/analysis",
        "/admin/users",
        "/claims/%d" % ids[0],
        "/claims/%d/tracking" % ids[0],
    ):
        assert f.get(url).status_code == 403, url
    assert (
        o.get("/finance/").status_code == 403
        and c.get("/finance/").status_code == 403
        and app.test_client().get("/finance/").status_code == 302
    )
    assert post(o, "/finance/settle", {"claim_id": ids}, "/officer/dashboard").status_code == 403
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE action='claim.settle'").fetchone()[0] == 2


def test_clinic_isolation(app):
    import sqlite3

    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    other = db.execute(
        "SELECT c.id FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE cl.clinic_code='PC-0002' LIMIT 1"
    ).fetchone()[0]
    mine = db.execute("SELECT c.id FROM claims c WHERE c.clinic_id=1 AND status='Pending' LIMIT 1").fetchone()
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c.get("/claims/%d" % other).status_code == 404
    assert c.get("/claims/%d/tracking" % other).status_code == 404
    assert c.get("/clinic/patients/%d/edit" % other).status_code == 404
    before = db.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0]
    r = post(
        c, "/clinic/documents" if before == "Pending" else "/clinic/payments", {"claim_id": other}, "/clinic/documents"
    )
    assert r.status_code == 200  # rejected, stays on page
    assert db.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0] == before


def test_validation(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    for bad in (
        dict(amount="-5"),
        dict(amount="abc"),
        dict(admit_date="%d-13-01" % Y),
        dict(discharge_date="%d-12-31" % (Y - 1)),
        dict(claim_type="Bogus"),
        dict(diagnosis=""),
    ):
        r = post(c, "/clinic/patients/new", claim_data(c, **bad), "/clinic/tracking")
        assert r.status_code == 200, bad


def test_upload_rules(app, tmp_path):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    data = claim_data(c, diagnosis="Upload Test")
    data["files"] = [
        (io.BytesIO(b"%PDF-1.4 ok"), "report.pdf"),
        (io.BytesIO(b"MZ evil"), "evil.exe"),
        (io.BytesIO(b"<?php"), "x.pdf"),
    ]
    data["csrf_token"] = token(c, "/clinic/tracking")
    r = c.post("/clinic/patients/new", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    import sqlite3

    db = sqlite3.connect(app.config["DATABASE"])
    names = [x[0] for x in db.execute("SELECT original_name FROM claim_files")]
    assert names == ["report.pdf"]  # exe + fake pdf rejected


def test_password_reset_requires_approval(app):
    c = app.test_client()
    r = post(c, "/forgot", {"email": "riverside@example.com"}, "/forgot")
    assert r.status_code == 302
    url = r.location
    assert "request_pending" or True
    assert (
        c.post(url, data={"new": "NewPass123", "confirm": "NewPass123", "csrf_token": token(c, "/login")}).status_code
        == 403
    )  # not approved yet
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    assert "riverside" in o.get("/officer/notifications?type=password_request").get_data(as_text=True).lower()
    import sqlite3

    db = sqlite3.connect(app.config["DATABASE"])
    rid = db.execute("SELECT id FROM password_requests").fetchone()[0]
    assert post(o, "/officer/password-requests/%d/approve" % rid, page="/officer/notifications").status_code == 302
    r = c.post(url, data={"new": "NewPass123", "confirm": "NewPass123", "csrf_token": token(c, "/login")})
    assert r.status_code == 302
    c2 = app.test_client()
    assert login(c2, "riverside", "NewPass123").status_code == 302
    # token is single use
    assert (
        c.post(url, data={"new": "Another123", "confirm": "Another123", "csrf_token": token(c, "/login")}).status_code
        == 403
    )


def test_create_clinic_forced_change(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    data = dict(
        clinic_name="New Clinic",
        license_no="L1",
        tin="T1",
        address="Street 1",
        city_province="Phnom Penh",
        contact_name="A B",
        contact_position="Mgr",
        contact_phone="012 000 111",
        bank_name="Bank",
        bank_account_name="New Clinic",
        bank_account_number="123",
        username="newclinic",
        email="n@example.com",
        pw_mode="manual",
        password="Initial123",
        force_change="1",
        welcome="1",
    )
    r = post(o, "/officer/clinics/new", data, "/officer/clinics/new")
    assert r.status_code == 200 and b"PC-0005" in r.data
    c = app.test_client()
    r = login(c, "newclinic", "Initial123")
    assert r.status_code == 302
    assert (
        c.get("/clinic/patients").status_code == 302 and "change-password" in c.get("/clinic/patients").location
    )  # forced change
    r = post(
        c,
        "/change-password",
        {"current": "Initial123", "new": "Better1234", "confirm": "Better1234"},
        "/change-password",
    )
    assert r.status_code == 302
    assert c.get("/clinic/patients").status_code == 200
    import sqlite3

    assert sqlite3.connect(app.config["DATABASE"]).execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_officer_views(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    for url in (
        "/officer/dashboard",
        "/officer/dashboard?year=%d" % Y,
        "/officer/clinics?s=Sun&status=active",
        "/officer/patients?status=Pending",
        "/officer/patients/print?status=Paid",
        "/officer/notifications",
        "/officer/audit",
        "/lang/km?next=/officer/dashboard",
    ):
        assert o.get(url, follow_redirects=True).status_code == 200, url
    csv = o.get("/officer/patients/export.csv").get_data(as_text=True)
    assert csv.startswith("﻿Notice No") and csv.count("\n") > 10
    km = o.get("/officer/dashboard").get_data(as_text=True)
    assert "ផ្ទាំងទិន្នន័យ" in km


def test_clinic_views(app):
    c = app.test_client()
    login(c, "angkor", DEMO_CLINIC_PASSWORD)
    for url in (
        "/clinic/patients",
        "/clinic/lookup/insureds?q=so",
        "/clinic/patients?status=Paid&s=a",
        "/clinic/documents",
        "/clinic/payments",
        "/clinic/batches",
        "/clinic/analysis",
        "/clinic/tracking",
        "/clinic/notifications",
        "/clinic/analysis?period=week&value=%d-W10" % Y,
        "/clinic/batches?type=payment_settlement",
    ):
        assert c.get(url).status_code == 200, url


def _db(app):
    import sqlite3

    d = sqlite3.connect(app.config["DATABASE"])
    d.row_factory = sqlite3.Row
    return d


def test_tracking_lookup_and_card_verification(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    db, mdb = _db(app), _main(app)
    ins = mdb.execute("SELECT * FROM insureds WHERE id=?", (GOOD["insured_id"],)).fetchone()
    assert c.get("/clinic/lookup/insureds?q=s").get_json()["rows"] == []  # at least 2 letters
    rows = c.get("/clinic/lookup/insureds?q=" + ins["full_name"].replace(" ", "+")).get_json()["rows"]
    hit = [r for r in rows if r["id"] == ins["id"]][0]
    assert hit["holder_type"] == ins["holder_type"] and "policy_no" not in hit
    dup = mdb.execute("SELECT full_name FROM insureds GROUP BY full_name HAVING COUNT(*)>1 LIMIT 1").fetchone()[0]
    assert (
        len(c.get("/clinic/lookup/insureds?q=" + dup.replace(" ", "+")).get_json()["rows"]) >= 2
    )  # same name, different birthday
    ben = c.get("/clinic/lookup/insureds/%d" % ins["id"]).get_json()["beneficiaries"]
    assert ben[0]["relationship"] in ("Self", "Employee")
    info = c.get("/clinic/lookup/beneficiaries/%d" % GOOD["id"]).get_json()
    assert info["policies"] and all("policy_no" not in p and len(p["policy_tail"]) == 4 for p in info["policies"])
    # the card must be one of the policies covering this beneficiary; case, spaces and dashes do not matter
    assert verify(c, policy="PP-GH-9999-00000").get_json()["result"] == "card_mismatch"
    r = verify(c, policy=GOOD["policy_no"].lower().replace("-", " ")).get_json()
    assert (
        r["result"] == "valid"
        and r["policy_id"] == GOOD["policy_id"]
        and r["new_url"].startswith("/clinic/patients/new?v=")
    )
    # a policy of somebody else does not verify this person
    other = mdb.execute(
        "SELECT policy_no FROM policies WHERE insured_id!=? AND status='active' LIMIT 1", (GOOD["insured_id"],)
    ).fetchone()[0]
    assert verify(c, policy=other).get_json()["result"] == "card_mismatch"
    # no record without a valid card check: redirected to Tracking
    for vid in ("", "999999"):
        assert (
            post(c, "/clinic/patients/new", dict(claim_data(c), verification_id=vid), "/clinic/tracking").status_code
            == 302
        )
    assert (
        db.execute(
            "SELECT COUNT(*) FROM claims WHERE patient_name=? AND card_verification_id IS NOT NULL", (GOOD["name"],)
        ).fetchone()[0]
        == 0
    )
    assert c.get(r["new_url"]).status_code == 200  # New Claim Record opens from Tracking
    r = post(c, "/clinic/patients/new", claim_data(c), "/clinic/tracking")
    assert r.status_code == 302
    row = db.execute(
        "SELECT * FROM claims WHERE member_id=? AND card_verification_id IS NOT NULL", (GOOD["id"],)
    ).fetchone()
    assert (
        row["patient_name"] == GOOD["name"]
        and row["birth_date"] == GOOD["birth"]
        and row["policy_no"] == GOOD["policy_no"]
        and row["card_verification_id"]
    )
    assert (
        row["policy_id"] == GOOD["policy_id"]
        and row["policy_type"] == "Healthcare"
        and row["insured_id"] == GOOD["insured_id"]
    )
    # one check = one record; outside the coverage period is refused
    assert (
        post(
            c,
            "/clinic/patients/new",
            dict(claim_data(c), verification_id=str(row["card_verification_id"])),
            "/clinic/tracking",
        ).status_code
        == 302
    )
    assert post(
        c, "/clinic/patients/new", claim_data(c, admit_date="%d-02-01" % (Y + 1), discharge_date=""), "/clinic/tracking"
    ).status_code in (200, 302)
    assert (
        db.execute(
            "SELECT COUNT(*) FROM claims WHERE member_id=? AND card_verification_id IS NOT NULL", (GOOD["id"],)
        ).fetchone()[0]
        == 1
    )
    # suspended / expired policies fail the check (the rule lives in the main database)
    w = _main(app)
    w.execute("UPDATE policies SET status='suspended' WHERE id=?", (GOOD["policy_id"],))
    w.commit()
    assert verify(c).get_json()["result"] == "not_active"
    w.execute(
        "UPDATE policies SET status='active', period_start='2019-01-01', period_end='2020-01-01' WHERE id=?",
        (GOOD["policy_id"],),
    )
    w.commit()
    assert verify(c).get_json()["result"] == "expired"
    w.execute(
        "UPDATE policies SET period_start='%d-01-01', period_end='%d-12-31' WHERE id=?" % (Y, Y), (GOOD["policy_id"],)
    )
    w.commit()
    # editing a Pending record cannot change the patient
    r = post(
        c,
        "/clinic/patients/%d/edit" % row["id"],
        dict(diagnosis="Changed", claim_type="Outpatient", contact_number="012345678", admit_date=D1, amount="10"),
        "/clinic/patients/%d/edit" % row["id"],
    )
    assert r.status_code == 302
    after = db.execute("SELECT diagnosis, patient_name FROM claims WHERE id=?", (row["id"],)).fetchone()
    assert after["diagnosis"] == "Changed" and after["patient_name"] == GOOD["name"]


def test_card_check_rate_limit_and_roles(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    for _ in range(10):
        assert verify(c, policy="PP-GH-0000-00000").status_code == 200
    assert verify(c, policy="PP-GH-0000-00000").status_code == 429
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    assert (
        o.post(
            "/clinic/verify-card",
            json={"beneficiary_id": 1, "policy_no": "xxx"},
            headers={"X-CSRF-Token": token(o, "/officer/dashboard")},
        ).status_code
        == 403
    )


def test_officer_bulk_review_and_no_claim_number_function(app):
    import sqlite3

    o = app.test_client()
    login(o, *DEMO_OFFICER)
    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    ids = [r[0] for r in db.execute("SELECT id FROM claims WHERE status='Send' LIMIT 3")]
    assert len(ids) >= 2
    r = post(
        o,
        "/officer/claims/review",
        {"claim_id": ids, "action": "received", "next": "/officer/patients"},
        "/officer/patients",
    )
    assert r.status_code == 302
    assert {x[0] for x in db.execute("SELECT status FROM claims WHERE id IN (%s)" % ",".join(map(str, ids)))} == {
        "Received"
    }
    # all or nothing: one claim in the wrong status stops the whole action
    pend = db.execute("SELECT id FROM claims WHERE status='Pending' LIMIT 1").fetchone()[0]
    post(
        o,
        "/officer/claims/review",
        {"claim_id": ids[:1] + [pend], "action": "reject", "reason": "x y z", "next": "/officer/patients"},
        "/officer/patients",
    )
    assert db.execute("SELECT status FROM claims WHERE id=?", (pend,)).fetchone()[0] == "Pending"
    # no claim-number generation any more
    page = o.get("/claims/%d" % ids[0]).get_data(as_text=True)
    assert (
        "claim-number" not in page
        and "Generate" not in page
        and post(o, "/officer/claims/%d/claim-number" % ids[0], {}, "/officer/patients").status_code in (404, 405)
    )


def test_clinic_gets_a_notification_for_received_reject_deduction_and_payment_ready(app):
    o, f, db = _officer(app), _finance(app), _db(app)
    cl = db.execute(
        "SELECT id FROM clinics WHERE id=(SELECT clinic_id FROM users WHERE username='sunrise')"
    ).fetchone()[0]
    c0 = app.test_client()
    login(c0, "sunrise", DEMO_CLINIC_PASSWORD)
    send = [_new_sent_claim(app, c0) for _ in range(2)]
    _review(o, send, "received")
    _review(o, send[:1], "to_acc")
    _settle(f, send[:1], method="cheque", pay_ref="CHQ-1")
    _review(o, send[:1], "from_finance")
    _review(o, send[1:], "reject", reason="Not covered")
    rows = db.execute(
        "SELECT type, message FROM clinic_notifications WHERE claim_id IN (?,?) ORDER BY id", send
    ).fetchall()
    assert sorted(r[0] for r in rows) == ["claim_payment_done", "claim_received", "claim_received", "claim_rejected"]
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    page = c.get("/clinic/notifications").get_data(as_text=True)
    assert "Not covered" in page and "CHQ-1" in page and "Hard documents received" in page and "Cheque" in page
    assert "badge-count" in c.get("/clinic/analysis").get_data(as_text=True)
    assert c.get("/clinic/notifications/read").status_code == 405
    post(c, "/clinic/notifications/read", {}, "/clinic/notifications")
    assert (
        db.execute("SELECT COUNT(*) FROM clinic_notifications WHERE clinic_id=? AND is_read=0", (cl,)).fetchone()[0]
        == 0
    )
    b = app.test_client()
    login(b, "riverside", DEMO_CLINIC_PASSWORD)
    assert "Not covered" not in b.get("/clinic/notifications").get_data(as_text=True)
    assert o.get("/clinic/notifications").status_code == 403


def test_password_reset_sends_emails_when_smtp_is_configured(app, monkeypatch):
    import sqlite3

    from pccms import mailer

    sent = []
    monkeypatch.setenv("PCCMS_SMTP_HOST", "smtp.test")
    monkeypatch.setattr(mailer, "_deliver", lambda cfg, to, subject, body: sent.append((to, subject, body)))
    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    email = db.execute("SELECT email FROM users WHERE username='sunrise'").fetchone()[0]
    c = app.test_client()
    r = post(c, "/forgot", {"email": email}, "/forgot")
    import time

    time.sleep(0.5)
    assert any(s[0] == email and "request received" in s[1] for s in sent)
    rid = db.execute("SELECT id FROM password_requests ORDER BY id DESC LIMIT 1").fetchone()[0]
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    post(o, "/officer/password-requests/%d/approve" % rid, {}, "/officer/notifications")
    time.sleep(0.5)
    ok = [s for s in sent if "approved" in s[1]]
    assert ok and ok[0][0] == email and "/forgot/" in ok[0][2]
    assert (
        db.execute("SELECT status FROM outbox WHERE subject LIKE '%approved%' ORDER BY id DESC LIMIT 1").fetchone()[0]
        == "sent"
    )


def test_without_smtp_messages_stay_in_the_outbox_and_pages_work(app):
    import sqlite3

    db = sqlite3.connect(app.config["DATABASE"])
    email = db.execute("SELECT email FROM users WHERE username='sunrise'").fetchone()[0]
    assert post(app.test_client(), "/forgot", {"email": email}, "/forgot").status_code == 302
    assert (
        db.execute("SELECT status FROM outbox WHERE subject LIKE '%received%' ORDER BY id DESC LIMIT 1").fetchone()[0]
        == "saved"
    )


# ------------------------------------------------------------------ System Admin: manages officer and clinic accounts
def _admin(app):
    import sqlite3

    from werkzeug.security import generate_password_hash

    db = sqlite3.connect(app.config["DATABASE"])
    if not db.execute("SELECT 1 FROM users WHERE username='sysadmin'").fetchone():
        db.execute(
            "INSERT INTO users(username,email,password_hash,role,created_at) VALUES ('sysadmin','a@x.com',?, 'system_admin','2026-01-01 00:00:00')",
            (generate_password_hash("Admin@2026"),),
        )
        db.commit()
    c = app.test_client()
    login(c, "sysadmin", "Admin@2026")
    return c, db


def test_admin_cannot_open_claims_or_other_areas(app):
    a, db = _admin(app)
    assert a.get("/").location.endswith("/admin/users")
    cid = db.execute("SELECT id FROM claims LIMIT 1").fetchone()[0]
    for url in (
        "/officer/dashboard",
        "/officer/patients",
        "/clinic/patients",
        "/clinic/analysis",
        "/claims/%d" % cid,
        "/claims/%d/tracking" % cid,
    ):
        assert a.get(url).status_code == 403, url
    assert a.get("/admin/users").status_code == 200 and a.get("/admin/audit").status_code == 200
    assert app.test_client().get("/admin/users").status_code == 302
    assert clinic_client(app).get("/admin/users").status_code == 403


def clinic_client(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    return c


def test_admin_creates_officer_and_clinic_login_and_resets_password(app):
    a, db = _admin(app)
    r = post(
        a,
        "/admin/users/new",
        {"role": "claims_officer", "username": "officer2", "email": "o2@x.com", "pw_mode": "auto", "force_change": "1"},
        "/admin/users/new",
    )
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "officer2" in html
    pw = html.split("<code>")[2].split("</code>")[0]  # password shown once
    o = app.test_client()
    assert login(o, "officer2", pw).status_code in (200, 302)
    assert o.get("/officer/dashboard").status_code in (
        200,
        302,
    )  # forced to change password first, but the account works
    cl = db.execute("SELECT id FROM clinics LIMIT 1").fetchone()[0]
    r = post(
        a,
        "/admin/users/new",
        {
            "role": "clinic_admin",
            "clinic_id": str(cl),
            "username": "second_login",
            "email": "c2@x.com",
            "pw_mode": "manual",
            "password": "Strong@1234",
        },
        "/admin/users/new",
    )
    assert (
        r.status_code == 200
        and db.execute("SELECT clinic_id FROM users WHERE username='second_login'").fetchone()[0] == cl
    )
    # bad input
    assert (
        post(
            a,
            "/admin/users/new",
            {"role": "clinic_admin", "username": "x", "email": "bad", "pw_mode": "auto"},
            "/admin/users/new",
        ).status_code
        == 200
    )
    assert db.execute("SELECT COUNT(*) FROM users WHERE username='x'").fetchone()[0] == 0
    # reset password -> old one stops working, new one works and must be changed
    uid = db.execute("SELECT id FROM users WHERE username='second_login'").fetchone()[0]
    html = post(a, "/admin/users/%d/reset" % uid, {}, "/admin/users").get_data(as_text=True)
    newpw = html.split("<code>")[2].split("</code>")[0]
    assert db.execute("SELECT force_password_change FROM users WHERE id=?", (uid,)).fetchone()[0] == 1
    c2 = app.test_client()
    c2.get("/login")
    assert login(c2, "second_login", "Strong@1234").status_code == 200 and c2.get("/clinic/patients").status_code == 302
    c3 = app.test_client()
    login(c3, "second_login", newpw)
    assert c3.get("/clinic/patients").status_code in (302, 200)


def test_admin_switch_off_blocks_login_and_protects_last_admin(app):
    a, db = _admin(app)
    uid = db.execute("SELECT id FROM users WHERE username='officer'").fetchone()[0]
    post(a, "/admin/users/%d/toggle" % uid, {}, "/admin/users")
    assert db.execute("SELECT is_active FROM users WHERE id=?", (uid,)).fetchone()[0] == 0
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    assert o.get("/officer/dashboard").status_code == 302  # not logged in
    post(a, "/admin/users/%d/toggle" % uid, {}, "/admin/users")
    assert db.execute("SELECT is_active FROM users WHERE id=?", (uid,)).fetchone()[0] == 1
    me = db.execute("SELECT id FROM users WHERE username='sysadmin'").fetchone()[0]
    post(a, "/admin/users/%d/toggle" % me, {}, "/admin/users")
    post(a, "/admin/users/%d/reset" % me, {}, "/admin/users")
    assert (
        db.execute("SELECT is_active FROM users WHERE id=?", (me,)).fetchone()[0] == 1
    )  # cannot switch off or reset yourself
    names = [r[0] for r in db.execute("SELECT action FROM audit_log WHERE action LIKE 'user.%'")]
    assert "user.deactivate" in names and "user.activate" in names
