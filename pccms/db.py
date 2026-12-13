"""Database initialisation and demo seed data."""

import logging
import random
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import click
from flask import current_app
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash

from . import maindb
from .core import CLAIM_TYPES, EMAIL_RE, TZ, USERNAME_RE, password_problem

log = logging.getLogger("pccms.db")

SCHEMA = Path(__file__).with_name("schema.sql")

# every status appears within a clinic's first 8 demo claims; index 9 = Send with an open document request, 10 = Received with a deduction waiting for
# the clinic, 11 = Received with an open document request, 12 = Bring To Acc with a confirmed deduction, 14 = Paid after a document request, 15 = Paid with a deduction
FIRST_STATUSES = [
    "Pending",
    "Send",
    "Received",
    "Reject",
    "BringToAcc",
    "Settle",
    "BringFromFinance",
    "Paid",
    "Pending",
    "Send",
    "Received",
    "Received",
    "BringToAcc",
    "Pending",
    "Paid",
    "Paid",
    "Settle",
    "BringFromFinance",
]
DEMO_FINANCE = ("finance", "Finance@2026")
BANKS = ["ABA Bank", "ACLEDA Bank", "Canadia Bank", "Wing Bank"]
REJECT_REASONS = [
    "Treatment not covered by the policy",
    "Missing or unreadable hard documents",
    "Policy exclusion applies",
    "Claim exceeds the sum insured",
]
DEMO_OFFICER = ("officer", "Officer@2026")
DEMO_CLINIC_PASSWORD = "Clinic@2026"

CLINICS = [
    ("Sunrise Polyclinic", "Phnom Penh", "sunrise"),
    ("Riverside International Clinic", "Phnom Penh", "riverside"),
    ("Angkor Family Hospital", "Siem Reap", "angkor"),
    ("Mekong Care Medical Center", "Kampong Cham", "mekong"),
]
FIRST = [
    "Sokha",
    "Dara",
    "Vanna",
    "Srey",
    "Rithy",
    "Chantha",
    "Bopha",
    "Sophea",
    "Pich",
    "Kosal",
    "Maly",
    "Vibol",
    "Sreymom",
    "Narith",
    "Channary",
]
LAST = ["Chea", "Sok", "Kim", "Heng", "Lim", "Ly", "Mao", "Ouk", "Pov", "Seng", "Tan", "Yim"]
DIAG = [
    "Acute gastroenteritis",
    "Upper respiratory infection",
    "Dengue fever",
    "Hypertension",
    "Type 2 diabetes follow-up",
    "Lower back pain",
    "Acute bronchitis",
    "Urinary tract infection",
    "Fractured wrist",
    "Annual health check",
    "Influenza vaccination",
]


def connect(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


# Integrity rules that stop duplicate records at the database level (not only in the forms).
# Created separately so that an older database that already contains duplicates is reported instead of failing to start.
UNIQUE_INDEXES = (
    (
        "idx_claims_verification",
        "claims(card_verification_id) WHERE card_verification_id IS NOT NULL",
    ),  # one card check = one record
    ("idx_users_clinic_email", "users(email) WHERE role='clinic_admin'"),  # password reset finds the user by e-mail
    ("idx_clinics_license", "clinics(license_no COLLATE NOCASE)"),
    ("idx_clinics_tin", "clinics(tin COLLATE NOCASE)"),
    ("idx_clinics_name", "clinics(clinic_name COLLATE NOCASE)"),
)
PLAIN_INDEXES = (
    ("idx_claims_member", "claims(clinic_id, member_id)"),
    ("idx_claims_created", "claims(created_at)"),
    ("idx_notif_clinic", "notifications(clinic_id)"),
    ("idx_audit_created", "audit_log(created_at)"),
    ("idx_pwreq_user", "password_requests(user_id, status)"),
    ("idx_batches_clinic", "transmittal_batches(clinic_id, id)"),
)


NEW_COLUMNS = {
    "outbox": (("status", "TEXT NOT NULL DEFAULT 'saved'"), ("error", "TEXT"), ("sent_at", "TEXT")),
    "claims": (
        ("card_verification_id", "INTEGER REFERENCES card_verifications(id)"),
        ("member_id", "INTEGER"),
        ("insured_id", "INTEGER"),
        ("policy_id", "INTEGER"),
        ("policy_type", "TEXT"),
        ("company_name", "TEXT"),
        ("birth_date", "TEXT"),
        ("policy_no", "TEXT"),
        ("company_claim_no", "TEXT"),
        ("company_claim_at", "TEXT"),
        ("company_claim_by", "INTEGER REFERENCES users(id)"),
        ("reg_policy_id", "INTEGER"),
        ("reg_policy_no", "TEXT"),
        ("reg_policy_type", "TEXT"),
        ("reg_notified_on", "TEXT"),
        ("reg_amount_cents", "INTEGER"),
        ("received_at", "TEXT"),
        ("pay_date", "TEXT"),
        ("pay_amount_cents", "INTEGER"),
        ("pay_ref", "TEXT"),
        ("reject_reason", "TEXT"),
        ("reviewed_by", "INTEGER REFERENCES users(id)"),
    ),
    "card_verifications": (("insured_id", "INTEGER"), ("policy_id", "INTEGER")),
}


def _rebuild_without_legacy_fk(con):
    """Databases from the earlier version had a copy of the member list inside PCCMS (company_members) and foreign keys to it.
    The member data now lives in the main database, so those two tables are rebuilt without the foreign key. Old member ids are
    meaningless in the new database, so they are cleared; names, birthdays and policy numbers stay on every record."""
    legacy = [
        t
        for t in ("claims", "card_verifications")
        if any(r[2] == "company_members" for r in con.execute("PRAGMA foreign_key_list(%s)" % t))
    ]
    if not legacy:
        return
    text = SCHEMA.read_text()
    con.commit()
    con.execute("PRAGMA foreign_keys = OFF")
    for t in legacy:
        ddl = (
            re.search(r"CREATE TABLE IF NOT EXISTS %s \(.*?\n\);" % t, text, re.S)
            .group(0)
            .replace("IF NOT EXISTS %s" % t, "%s__new" % t)
        )
        con.execute("DROP TABLE IF EXISTS %s__new" % t)
        con.execute(ddl.rstrip(";"))
        old = [r[1] for r in con.execute("PRAGMA table_info(%s)" % t)]
        new = [r[1] for r in con.execute("PRAGMA table_info(%s__new)" % t)]
        cols = [c for c in new if c in old and c != "member_id"]
        con.execute("INSERT INTO %s__new(%s) SELECT %s FROM %s" % (t, ",".join(cols), ",".join(cols), t))
        con.execute("DROP TABLE %s" % t)
        con.execute("ALTER TABLE %s__new RENAME TO %s" % (t, t))
    con.execute("DROP TABLE IF EXISTS company_members")
    con.commit()
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(text)  # recreate the indexes that were dropped with the tables


def _rebuild_status_list(con):
    """Versions before v13 had other status lists. The CHECK constraint is rebuilt for the eight statuses;
    old Outstanding becomes Received and old PaymentDone becomes BringFromFinance."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='claims'").fetchone()
    if row is None or "BringToAcc" in row[0]:
        return
    text = SCHEMA.read_text()
    con.commit()
    con.execute("PRAGMA foreign_keys = OFF")
    for t in ("claims", "claim_trackings"):
        ddl = (
            re.search(r"CREATE TABLE IF NOT EXISTS %s \(.*?\n\);" % t, text, re.S)
            .group(0)
            .replace("IF NOT EXISTS %s" % t, "%s__new" % t)
        )
        con.execute("DROP TABLE IF EXISTS %s__new" % t)
        con.execute(ddl.rstrip(";"))
        old = [r[1] for r in con.execute("PRAGMA table_info(%s)" % t)]
        new = [r[1] for r in con.execute("PRAGMA table_info(%s__new)" % t)]
        cols = [c for c in new if c in old]
        sel = ",".join(
            "CASE status WHEN 'Outstanding' THEN 'Received' WHEN 'PaymentDone' THEN 'BringFromFinance' ELSE status END"
            if c == "status"
            else c
            for c in cols
        )
        con.execute("INSERT INTO %s__new(%s) SELECT %s FROM %s" % (t, ",".join(cols), sel, t))
        con.execute("DROP TABLE %s" % t)
        con.execute("ALTER TABLE %s__new RENAME TO %s" % (t, t))
    con.commit()
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(text)


def _rebuild_check(con, table, marker):
    """Rebuild one table from schema.sql when its stored CHECK constraint does not yet contain `marker` (a newly allowed value)."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None or marker in row[0]:
        return
    text = SCHEMA.read_text()
    con.commit()
    con.execute("PRAGMA foreign_keys = OFF")
    ddl = (
        re.search(r"CREATE TABLE IF NOT EXISTS %s \(.*?\n\);" % table, text, re.S)
        .group(0)
        .replace("IF NOT EXISTS %s" % table, "%s__new" % table)
    )
    con.execute("DROP TABLE IF EXISTS %s__new" % table)
    con.execute(ddl.rstrip(";"))
    old = [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
    new = [r[1] for r in con.execute("PRAGMA table_info(%s__new)" % table)]
    cols = ",".join(c for c in new if c in old)
    con.execute("INSERT INTO %s__new(%s) SELECT %s FROM %s" % (table, cols, cols, table))
    con.execute("DROP TABLE %s" % table)
    con.execute("ALTER TABLE %s__new RENAME TO %s" % (table, table))
    con.commit()
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(text)


def _rebuild_users(con):
    """Older versions had fewer roles / notification types. The CHECK constraints are rebuilt so the new values can be stored."""
    _rebuild_check(con, "users", "'finance'")  # v13: Finance role (v12: system_admin)
    _rebuild_check(con, "notifications", "deduction_disputed")  # v13: new officer notification types
    _rebuild_check(con, "clinic_notifications", "claim_doc_request")


def _migrate(con):
    _rebuild_without_legacy_fk(con)
    _rebuild_status_list(con)
    _rebuild_users(con)
    for table, cols in NEW_COLUMNS.items():
        have = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
        for col, ddl in cols:
            if col not in have:
                con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))


def init_db(path):
    con = connect(path)
    con.execute("PRAGMA journal_mode = WAL")  # readers do not block the single writer
    con.executescript(SCHEMA.read_text())
    _migrate(con)
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_company_no ON claims(company_claim_no)")
    for name, target in PLAIN_INDEXES:
        con.execute("CREATE INDEX IF NOT EXISTS %s ON %s" % (name, target))
    for name, target in UNIQUE_INDEXES:
        try:
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS %s ON %s" % (name, target))
        except sqlite3.IntegrityError:
            log.warning(
                "Could not enforce %s: the existing data already contains duplicates. Clean them up and restart.", name
            )
    defaults = {
        "company_name": "People & Partners Insurance PLC",
        "history": "Founded to protect individuals and organisations in Cambodia against unexpected medical and accident costs. "
        "Our Medical Claims Department works with panel clinics so insured members receive treatment with little or no upfront payment.",
        "hotline": "+855 23 000 000",
        "address": "Head Office, Phnom Penh, Kingdom of Cambodia",
        "services": "Group health insurance • Personal accident • Medical check-up programmes • Vaccination cover",
        "policy": "Coverage follows each member's policy schedule. Panel clinics must confirm coverage, deductible and diagnosis with Medical Claims before treatment, "
        "and send original hard documents for verification to prevent fraud.",
    }
    for k, v in defaults.items():
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (k, v))
    con.commit()
    return con


def seed_demo(con, claims_per_clinic=45, seed=2026):
    """Create demo clinics, users and consistent claim histories. Passwords are DEMO ONLY."""
    main_path = maindb.default_path(con.execute("PRAGMA database_list").fetchone()[2])
    mcon = maindb.create_main(main_path)  # the simulated main database (idempotent)
    year_now = datetime.now(TZ).year
    pairs = mcon.execute(
        """SELECT p.id pid, p.policy_no, p.period_start, p.period_end, t.name type_name, b.id bid, b.full_name, b.birth_date, b.gender,
                            i.id iid, i.full_name insured_name, NULL company_name
                            FROM policies p JOIN policy_types t ON t.code=p.policy_type JOIN policy_beneficiaries pb ON pb.policy_id=p.id
                            JOIN beneficiaries b ON b.id=pb.beneficiary_id JOIN insureds i ON i.id=p.insured_id
                            WHERE p.status='active' AND p.policy_type='CHC' AND p.period_start=? ORDER BY p.id, b.id""",
        ("%d-01-01" % year_now,),
    ).fetchall()
    rnd = random.Random(seed)
    ts0 = datetime.now(TZ)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
    con.execute(
        "INSERT OR IGNORE INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
        (DEMO_OFFICER[0], "claims@example.com", generate_password_hash(DEMO_OFFICER[1]), "claims_officer", fmt(ts0)),
    )
    officer_id = con.execute("SELECT id FROM users WHERE username=?", (DEMO_OFFICER[0],)).fetchone()["id"]
    con.execute(
        "INSERT OR IGNORE INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
        (DEMO_FINANCE[0], "finance@example.com", generate_password_hash(DEMO_FINANCE[1]), "finance", fmt(ts0)),
    )
    finance_id = con.execute("SELECT id FROM users WHERE username=?", (DEMO_FINANCE[0],)).fetchone()["id"]
    for idx, (name, city, uname) in enumerate(CLINICS, 1):
        code = "PC-%04d" % idx
        con.execute(
            """INSERT OR IGNORE INTO clinics(clinic_code,clinic_name,license_no,tin,address,city_province,contact_name,contact_position,
                       contact_phone,bank_name,bank_account_name,bank_account_number,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?)""",
            (
                code,
                name,
                "MOH-%05d" % (1000 + idx),
                "K00%07d" % (3000 + idx),
                "No. %d, Street %d" % (10 * idx, 100 + idx),
                city,
                rnd.choice(FIRST) + " " + rnd.choice(LAST),
                "Claims Coordinator",
                "012 345 %03d" % (100 + idx),
                BANKS[(idx - 1) % len(BANKS)],
                name,
                "000100%06d" % (200 + idx),
                fmt(ts0 - timedelta(days=200)),
            ),
        )
        cid = con.execute("SELECT id FROM clinics WHERE clinic_code=?", (code,)).fetchone()["id"]
        con.execute(
            "INSERT OR IGNORE INTO users(clinic_id,username,email,password_hash,role,created_at) VALUES (?,?,?,?,?,?)",
            (
                cid,
                uname,
                "%s@example.com" % uname,
                generate_password_hash(DEMO_CLINIC_PASSWORD),
                "clinic_admin",
                fmt(ts0),
            ),
        )
        uid = con.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone()["id"]
        if con.execute("SELECT COUNT(*) FROM claims WHERE clinic_id=?", (cid,)).fetchone()[0]:
            continue
        batches = {}
        for k in range(claims_per_clinic):
            pr = rnd.choice(pairs)
            created = ts0 - timedelta(days=rnd.randint(1, 170), hours=rnd.randint(0, 20))
            admit = created - timedelta(days=rnd.randint(0, 3))
            start = datetime.strptime(pr["period_start"], "%Y-%m-%d").replace(tzinfo=TZ)
            admit = min(max(admit, start), ts0)  # inside the policy period and never in the future
            created = max(created, admit)
            disch = min(admit + timedelta(days=rnd.choice([0, 0, 1, 2, 4])), ts0)
            ctype = rnd.choices(CLAIM_TYPES, weights=[40, 15, 12, 8, 15, 10])[0]
            amount = int(rnd.uniform(15, 150 if ctype == "Outpatient" else 1800) * 100)
            age_days = (ts0 - created).days
            if k < len(FIRST_STATUSES):
                status = FIRST_STATUSES[k]  # every clinic shows every status
            else:
                status = (
                    "Pending"
                    if age_days < 20 and rnd.random() < 0.8
                    else rnd.choices(
                        ["Pending", "Send", "Received", "Reject", "BringToAcc", "Settle", "BringFromFinance", "Paid"],
                        [12, 14, 10, 8, 6, 6, 8, 40],
                    )[0]
                )
            born = pr["birth_date"]
            age = int(admit.strftime("%Y")) - int(born[:4]) - (1 if admit.strftime("%m-%d") < born[5:] else 0)
            cur = con.execute(
                """INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,contact_number,
                admit_date,discharge_date,amount_cents,status,remark,created_by,created_at,updated_at,member_id,insured_id,policy_id,policy_type,company_name,
                birth_date,policy_no) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "tmp%d" % rnd.getrandbits(40),
                    cid,
                    pr["insured_name"],
                    pr["full_name"],
                    pr["gender"],
                    max(age, 0),
                    rnd.choice(DIAG),
                    ctype,
                    "01%d %03d %03d" % (rnd.randint(0, 9), rnd.randint(0, 999), rnd.randint(0, 999)),
                    admit.strftime("%Y-%m-%d"),
                    disch.strftime("%Y-%m-%d"),
                    amount,
                    status,
                    None,
                    uid,
                    fmt(created),
                    fmt(created),
                    pr["bid"],
                    pr["iid"],
                    pr["pid"],
                    pr["type_name"],
                    pr["company_name"],
                    born,
                    pr["policy_no"],
                ),
            )
            clid = cur.lastrowid
            con.execute("UPDATE claims SET claim_no=? WHERE id=?", ("NTC-%s-%06d" % (created.year, clid), clid))
            con.execute(
                "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)",
                (clid, "Pending", fmt(created), uid, "created"),
            )
            steps = []
            sent_at = min(created + timedelta(days=rnd.randint(2, 12)), ts0 - timedelta(hours=5))
            rec_at = min(sent_at + timedelta(days=rnd.randint(1, 4)), ts0 - timedelta(hours=4))
            acc_at = min(rec_at + timedelta(days=rnd.randint(2, 8)), ts0 - timedelta(hours=3))
            set_at = min(acc_at + timedelta(days=rnd.randint(1, 4)), ts0 - timedelta(hours=2))
            bff_at = min(set_at + timedelta(days=rnd.randint(1, 3)), ts0 - timedelta(hours=1))
            T = lambda st, when, who, note="": con.execute(
                "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)",
                (clid, st, fmt(when), who, note),
            )
            special = k if k < len(FIRST_STATUSES) else -1
            ded = 400 if special in (10, 12, 15) else 0  # e.g. a Covid test the policy does not cover
            payable = amount - ded
            if status != "Pending":
                steps.append(("document_submission", "Send", sent_at))
            if status in ("Received", "Reject", "BringToAcc", "Settle", "BringFromFinance", "Paid"):
                con.execute("UPDATE claims SET received_at=? WHERE id=?", (fmt(rec_at), clid))
                T("Received", rec_at, officer_id)
            if special in (9, 11, 14):
                msg = [
                    "Original hospital invoice is missing",
                    "Please add the laboratory result",
                    "Doctor's prescription is not readable",
                ][(0, 1, 2)[(9, 11, 14).index(special)]]
                req_at = min(rec_at + timedelta(hours=6), ts0 - timedelta(hours=3))
                done = special == 14
                con.execute(
                    "INSERT INTO doc_requests(claim_id,message,requested_by,requested_at,fulfilled_at,fulfilled_by,reply_note) VALUES (?,?,?,?,?,?,?)",
                    (
                        clid,
                        msg,
                        officer_id,
                        fmt(req_at),
                        fmt(req_at + timedelta(days=1)) if done else None,
                        uid if done else None,
                        "Added as requested" if done else None,
                    ),
                )
                T("Send" if special == 9 else "Received", req_at, officer_id, "Documents requested: %s" % msg)
                if done:
                    T("Received", req_at + timedelta(days=1), uid, "Documents added (1 file(s)) - Added as requested")
            if ded:
                dstat = "awaiting" if special == 10 else "confirmed"
                con.execute(
                    "UPDATE claims SET payable_cents=?, deduct_reason=?, deduct_status=? WHERE id=?",
                    (payable, "Covid test is not covered by the policy", dstat, clid),
                )
                T(
                    "Received",
                    rec_at + timedelta(hours=8),
                    officer_id,
                    "Deduction proposed: $%.2f not payable (Covid test is not covered by the policy) - payable $%.2f"
                    % (ded / 100, payable / 100),
                )
                if dstat == "confirmed":
                    T("Received", rec_at + timedelta(hours=20), uid, "Clinic confirmed the deduction")
            if status == "Reject":
                con.execute(
                    "UPDATE claims SET reject_reason=?, reviewed_by=? WHERE id=?",
                    (rnd.choice(REJECT_REASONS), officer_id, clid),
                )
                T(
                    "Reject",
                    acc_at,
                    officer_id,
                    con.execute("SELECT reject_reason FROM claims WHERE id=?", (clid,)).fetchone()[0],
                )
            if status in ("BringToAcc", "Settle", "BringFromFinance", "Paid"):
                con.execute("UPDATE claims SET payable_cents=?, reviewed_by=? WHERE id=?", (payable, officer_id, clid))
                T("BringToAcc", acc_at, officer_id, "payable $%.2f" % (payable / 100))
            if status in ("Settle", "BringFromFinance", "Paid"):
                method = rnd.choices(["cheque", "aba", "bank_transfer", "cash"], [3, 6, 1, 1])[0]
                ref = {"cheque": "CHQ-%06d", "aba": "ABA-%010d", "bank_transfer": "BT-%08d", "cash": "VCH-%05d"}[
                    method
                ] % rnd.randint(1, 99999)
                con.execute(
                    "UPDATE claims SET pay_date=?, pay_amount_cents=?, pay_ref=?, pay_method=?, settled_by=? WHERE id=?",
                    (set_at.strftime("%Y-%m-%d"), payable, ref, method, finance_id, clid),
                )
                T(
                    "Settle",
                    set_at,
                    finance_id,
                    "%s · %s · %s · $%.2f" % (set_at.strftime("%Y-%m-%d"), method, ref, payable / 100),
                )
            if status in ("BringFromFinance", "Paid"):
                T("BringFromFinance", bff_at, officer_id, "$%.2f" % (payable / 100))
            if status == "Paid":
                steps.append(("payment_settlement", "Paid", bff_at + timedelta(days=rnd.randint(1, 6))))
            for btype, st, when in steps:
                when = min(when, ts0 - timedelta(hours=1))
                key = (btype, when.strftime("%Y-%m-%d"))
                if key not in batches:
                    n = sum(1 for k in batches if k[0] == btype and k[1][:10] == key[1]) + 1
                    prefix = "DOC" if btype == "document_submission" else "PAY"
                    bno = "%s-%s-%s-%02d" % (prefix, code, key[1].replace("-", ""), n)
                    bc = con.execute(
                        "INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,0,0,?,?,?)",
                        (bno, cid, btype, "Demo Clinic Staff", uid, fmt(when)),
                    )
                    batches[key] = bc.lastrowid
                bid = batches[key]
                snap = payable if btype == "payment_settlement" else amount
                con.execute(
                    "INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, clid, snap)
                )
                con.execute(
                    "UPDATE transmittal_batches SET claim_count=claim_count+1,total_cents=total_cents+? WHERE id=?",
                    (snap, bid),
                )
                con.execute(
                    "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,transmittal_batch_id,note) VALUES (?,?,?,?,?,?)",
                    (clid, st, fmt(when), uid, bid, ""),
                )
    # clinic-panel messages for what the officer already did
    con.execute("""INSERT INTO clinic_notifications(clinic_id,type,claim_id,message,is_read,created_at)
        SELECT c.clinic_id,
               CASE WHEN c.status='Reject' THEN 'claim_rejected' WHEN c.status='BringFromFinance' THEN 'claim_payment_done'
                    WHEN c.deduct_status='awaiting' THEN 'claim_deduction' ELSE 'claim_received' END,
               c.id,
               c.claim_no || ' (' || c.patient_name || '): ' ||
               CASE WHEN c.status='Reject' THEN 'Rejected · ' || COALESCE(c.reject_reason,'') || ' · you can edit and resubmit'
                    WHEN c.status='BringFromFinance' THEN 'Payment done · $' || printf('%.2f', COALESCE(c.pay_amount_cents,c.amount_cents)/100.0) || ' · ' ||
                         CASE c.pay_method WHEN 'cheque' THEN 'Cheque' WHEN 'aba' THEN 'E-payment ABA Bank (USD)' WHEN 'bank_transfer' THEN 'Bank transfer (other bank, USD)' ELSE 'Cash' END || ' · ' || COALESCE(c.pay_ref,'')
                    WHEN c.deduct_status='awaiting' THEN 'Billed $' || printf('%.2f', c.amount_cents/100.0) || ', payable $' || printf('%.2f', c.payable_cents/100.0) || ', deducted $' || printf('%.2f', (c.amount_cents-c.payable_cents)/100.0) || ' (' || c.deduct_reason || '). Please confirm or dispute.'
                    ELSE 'Hard documents received' END,
               CASE WHEN c.id % 3 = 0 THEN 0 ELSE 1 END, c.updated_at
        FROM claims c WHERE c.status IN ('Received','Reject','BringFromFinance')""")
    con.execute("""INSERT INTO clinic_notifications(clinic_id,type,claim_id,message,is_read,created_at)
        SELECT c.clinic_id,'claim_doc_request',c.id, c.claim_no || ' (' || c.patient_name || '): Please add documents: ' || r.message, 0, r.requested_at
        FROM doc_requests r JOIN claims c ON c.id=r.claim_id WHERE r.fulfilled_at IS NULL""")
    con.commit()
    mcon.close()


@click.command("init-db")
@click.option("--seed", is_flag=True, help="Also create demo clinics, users and claims (demo passwords!).")
@with_appcontext
def init_db_command(seed):
    con = init_db(current_app.config["DATABASE"])
    if seed:
        seed_demo(con)
        click.echo(
            "Demo data created. Officer: %s / %s ; Finance: %s / %s ; clinics (sunrise, riverside, angkor, mekong): %s"
            % (*DEMO_OFFICER, *DEMO_FINANCE, DEMO_CLINIC_PASSWORD)
        )
    con.close()
    click.echo("Database ready.")


@click.command("create-officer")
@click.option("--username", prompt=True)
@click.option("--email", prompt=True)
@click.password_option()
@with_appcontext
def create_officer_command(username, email, password):
    """Create an internal Claims Officer account (use this on an empty database instead of --seed)."""
    from .core import now

    problems = []
    if not USERNAME_RE.match(username):
        problems.append("username: 3-32 characters (letters, digits, . _ -)")
    if not EMAIL_RE.match(email):
        problems.append("email is not valid")
    if password_problem(password):
        problems.append("password: at least 8 characters with upper-case, lower-case and a digit")
    if problems:
        raise click.ClickException("; ".join(problems))
    con = connect(current_app.config["DATABASE"])
    try:
        con.execute(
            "INSERT INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
            (username, email, generate_password_hash(password), "claims_officer", now()),
        )
        con.commit()
    except sqlite3.IntegrityError:
        raise click.ClickException("that username already exists")
    finally:
        con.close()
    click.echo("Claims Officer '%s' created." % username)


@click.command("create-admin")
@click.option("--username", prompt=True)
@click.option("--email", prompt=True)
@click.password_option()
@with_appcontext
def create_admin_command(username, email, password):
    """Create the first System Admin (manages officer and clinic accounts; cannot open claims)."""
    from .core import now

    problems = []
    if not USERNAME_RE.match(username):
        problems.append("username: 3-32 characters (letters, digits, . _ -)")
    if not EMAIL_RE.match(email):
        problems.append("email is not valid")
    if password_problem(password):
        problems.append("password: at least 8 characters with upper-case, lower-case and a digit")
    if problems:
        raise click.ClickException("; ".join(problems))
    con = connect(current_app.config["DATABASE"])
    try:
        con.execute(
            "INSERT INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
            (username, email, generate_password_hash(password), "system_admin", now()),
        )
        con.commit()
    except sqlite3.IntegrityError:
        raise click.ClickException("that username already exists")
    finally:
        con.close()
    click.echo("System Admin '%s' created." % username)


@click.command("init-main-db")
@click.option(
    "--reset", is_flag=True, help="Delete and recreate the simulated main database (all claim registrations are lost!)."
)
@with_appcontext
def init_main_db_command(reset):
    """Create the simulated main insurance database with fictional insureds, beneficiaries and policies."""
    path = Path(current_app.config["MAIN_DATABASE"])
    if reset:
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
    con = maindb.create_main(str(path))
    for t in ("insureds", "beneficiaries", "policies", "claim_register"):
        click.echo("%-14s %d" % (t, con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]))
    con.close()
    click.echo("Main database ready: %s" % path)


@click.command("export-main-sql")
@click.argument("out", default="database/main_insurance_data.sql")
@with_appcontext
def export_main_sql_command(out):
    """Write the main database (schema + data) as a plain .sql file."""
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    maindb.dump_sql(current_app.config["MAIN_DATABASE"], out)
    click.echo("Written %s" % out)
