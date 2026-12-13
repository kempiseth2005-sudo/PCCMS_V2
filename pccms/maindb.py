"""The MAIN DATABASE of People & Partners Insurance PLC (simulated).

The real core system is not available for testing yet, so PCCMS ships with a separate database file that has the same
shape (see main_schema.sql): policy types, insureds (policy holders), beneficiaries, policies and a claim register.
PCCMS never touches these tables directly; everything goes through members.py, so replacing this module with a
connector to the real system does not change any page.
"""

import random
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from flask import current_app, g

from .core import TZ

SCHEMA = Path(__file__).with_name("main_schema.sql")

COMPANIES = [
    ("World Vision International", "023 000 101"),
    ("Marie Stopes International Cambodia", "023 000 102"),
    ("Asia-Pacific Development Bank Plc.", "023 000 103"),
    ("People and Partner Insurance PLC", "023 000 104"),
    ("Mengly J. Quach Education PLC", "023 000 105"),
    ("Angkor Logistics Co., Ltd.", "023 000 106"),
    ("Mekong Textile Group", "023 000 107"),
    ("Khmer Digital Solutions Co., Ltd.", "023 000 108"),
    ("Sunrise Hotel & Resort", "023 000 109"),
    ("Bayon Construction PLC", "023 000 110"),
    ("Tonle Sap Fisheries Co., Ltd.", "023 000 111"),
    ("Cambodia Dairy Trading Co., Ltd.", "023 000 112"),
]
POLICY_TYPES = [
    ("CHC", "Healthcare", "Health", "Inpatient and outpatient medical expenses."),
    ("IHC", "International Healthcare", "International Health", "Medical expenses inside and outside Cambodia."),
    ("PA", "Personal Accident", "Accident", "Medical expenses and benefits after an accident."),
    ("WM", "Workman", "Workman", "Work-related injury and illness of employees."),
]
PLAN_NAMES = ["Standard Care", "Executive Care", "Premium Care", "Platinum Care"]
# <TYPE>/PPI/<C | CR | CR + 1-2 digits>-<4 or more digits>   e.g. CHC/PPI/CR10-1085, PA/PPI/C-1050, WM/PPI/CR-1095
POLICY_NO_RE = re.compile(r"^(CHC|IHC|PA|WM)/PPI/(C|CR\d{0,2})-\d{4,}$")


def valid_policy_no(no, ptype=None):
    m = POLICY_NO_RE.match(no or "")
    return bool(m) and (ptype is None or m.group(1) == ptype)


FIRST_F = [
    "Srey",
    "Chantha",
    "Bopha",
    "Sophea",
    "Maly",
    "Sreymom",
    "Channary",
    "Sokunthea",
    "Vanna",
    "Kunthea",
    "Rattana",
    "Sreyleak",
]
FIRST_M = [
    "Sokha",
    "Dara",
    "Rithy",
    "Pich",
    "Kosal",
    "Vibol",
    "Narith",
    "Sovann",
    "Veasna",
    "Sambath",
    "Piseth",
    "Bunthoeun",
]
LAST = [
    "Chea",
    "Sok",
    "Kim",
    "Heng",
    "Lim",
    "Ly",
    "Mao",
    "Ouk",
    "Pov",
    "Seng",
    "Tan",
    "Yim",
    "Keo",
    "Chhun",
    "Nhem",
    "Hout",
]
SUM_INSURED = {
    "Standard Care": 1000000,
    "Executive Care": 2000000,
    "Premium Care": 3000000,
    "Platinum Care": 5000000,
}  # cents (USD 10,000 ...)


class MainDbError(Exception):
    """A rule of the main system refused the request. .code is a translation key suffix."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def norm(s):
    return re.sub(r"[\s\-]", "", (s or "")).upper()


# ------------------------------------------------------------------ connection
def connect(path):
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 15000")
    return con


def db():
    if "main_db" not in g:
        g.main_db = connect(current_app.config["MAIN_DATABASE"])
    return g.main_db


def close_main(_exc=None):
    con = g.pop("main_db", None)
    if con is not None:
        con.close()


def rows(sql, args=(), one=False):
    r = db().execute(sql, args).fetchall()
    return (r[0] if r else None) if one else r


# ------------------------------------------------------------------ create + seed
def init_main(path):
    con = connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA.read_text())
    con.commit()
    return con


def seed_main(con, n=30, seed=7):
    """Fictional but realistic data. Insureds are policy holders: 12 companies (employees + their families are the beneficiaries)
    and `n` individual customers. Some names repeat for different people (different birth dates), a few even inside one insured,
    and some policies are suspended, cancelled or expired."""
    if con.execute("SELECT COUNT(*) FROM insureds").fetchone()[0]:
        return
    rnd = random.Random(seed)
    year = datetime.now(TZ).year
    con.executemany("INSERT OR IGNORE INTO policy_types(code,name,category,description) VALUES (?,?,?,?)", POLICY_TYPES)
    con.executemany(
        "INSERT OR IGNORE INTO policy_plans(name,sort_order) VALUES (?,?)",
        [(x, i) for i, x in enumerate(PLAN_NAMES, 1)],
    )
    seq = {"policy": 0, "ins": 0}

    def birth(lo, hi):
        return datetime(rnd.randint(lo, hi), rnd.randint(1, 12), rnd.randint(1, 28)).strftime("%Y-%m-%d")

    def phone():
        return "01%d %03d %03d" % (rnd.randint(0, 9), rnd.randint(0, 999), rnd.randint(0, 999))

    def new_insured(name, htype, tel):
        seq["ins"] += 1
        return con.execute(
            "INSERT INTO insureds(insured_no,full_name,holder_type,phone,address) VALUES (?,?,?,?, 'Phnom Penh')",
            ("INS-%06d" % (100000 + seq["ins"]), name, htype, tel),
        ).lastrowid

    def person(iid, rel, name=None, gender=None, born=None, last=None):
        gender = gender or rnd.choice(["Female", "Male"])
        last = last or rnd.choice(LAST)
        name = name or "%s %s" % (rnd.choice(FIRST_F if gender == "Female" else FIRST_M), last)
        born = born or birth(1960, 2000)
        return (
            con.execute(
                "INSERT INTO beneficiaries(insured_id,full_name,birth_date,gender,relationship) VALUES (?,?,?,?,?)",
                (iid, name, born, gender, rel),
            ).lastrowid,
            name,
            gender,
            born,
            name.split()[-1],
        )

    def family(iid, gender, born, last, p_spouse=0.55):
        out = []
        if rnd.random() < p_spouse:
            sg = "Male" if gender == "Female" else "Female"
            by = int(born[:4])
            out.append(person(iid, "Spouse", gender=sg, born=birth(max(1955, by - 6), min(2002, by + 6)), last=last)[0])
            for _ in range(rnd.choice([0, 1, 1, 2, 3])):
                out.append(person(iid, "Child", born=birth(max(2004, by + 20), 2024), last=last)[0])
        return out

    def new_policy(ptype, insured_id, covered):
        seq["policy"] += 1
        plan = rnd.choices(PLAN_NAMES, weights=[5, 3, 2, 1])[0]
        renewal = rnd.choice(
            ["C", "CR", "CR1", "CR2", "CR3", "CR5", "CR9", "CR10", "CR12"]
        )  # C = new, CR = renewal, CRn = n-th renewal
        roll = rnd.random()
        status, start, end = "active", "%d-01-01" % year, "%d-12-31" % year
        if roll > 0.96:
            status = rnd.choice(["suspended", "cancelled"])
        elif roll > 0.92:
            start, end = "%d-01-01" % (year - 1), "%d-12-31" % (year - 1)  # last year's policy, not renewed
        cur = con.execute(
            """INSERT INTO policies(policy_no,policy_type,insured_id,plan_name,period_start,period_end,sum_insured_cents,status)
                             VALUES (?,?,?,?,?,?,?,?)""",
            (
                "%s/PPI/%s-%d" % (ptype, renewal, 1000 + seq["policy"]),
                ptype,
                insured_id,
                plan,
                start,
                end,
                SUM_INSURED[plan],
                status,
            ),
        )
        for bid in covered:
            con.execute("INSERT INTO policy_beneficiaries(policy_id,beneficiary_id) VALUES (?,?)", (cur.lastrowid, bid))

    # ---- companies: employees (+ family) are the beneficiaries
    shared = []  # names reused by other people
    for ci, (cname, tel) in enumerate(COMPANIES, 1):
        iid = new_insured(cname, "Company", tel)
        emps, everyone = [], []
        for k in range(rnd.randint(6, 11)):
            if shared and k == 0 and ci % 2 == 0:
                name, gender = rnd.choice(shared)  # same name as a person in another company
                bid, name, gender, born, last = person(iid, "Employee", name=name, gender=gender)
            else:
                bid, name, gender, born, last = person(iid, "Employee")
            shared.append((name, gender))
            emps.append(bid)
            everyone.append(bid)
            everyone += family(iid, gender, born, last, 0.45)
        if ci % 4 == 0:  # rare: two different employees with one name in the same company
            nm, g = shared[-1]
            bid = person(iid, "Employee", name=nm, gender=g)[0]
            emps.append(bid)
            everyone.append(bid)
        new_policy("CHC", iid, everyone)
        if rnd.random() < 0.6:
            new_policy("WM", iid, emps)
        if rnd.random() < 0.5:
            new_policy("PA", iid, emps)
        if rnd.random() < 0.4:
            new_policy("IHC", iid, emps[:3])
    # ---- individual customers: they buy for themselves and their family
    prev = None
    for i in range(1, n + 1):
        gender = rnd.choice(["Female", "Male"])
        name = "%s %s" % (rnd.choice(FIRST_F if gender == "Female" else FIRST_M), rnd.choice(LAST))
        if prev and i % 6 == 0:
            name, gender = prev  # same name, different person
        prev = (name, gender)
        iid = new_insured(name, "Individual", phone())
        sb, _, _, born, last = person(iid, "Self", name=name, gender=gender)
        fam = family(iid, gender, born, last)
        if rnd.random() < 0.08 or i == 3:
            fam.append(person(iid, "Parent", gender="Male", born=birth(1940, 1958), last=last)[0])
        new_policy("CHC", iid, [sb] + fam)
        if rnd.random() < 0.45:
            new_policy("PA", iid, [sb] + fam[:1])
        if rnd.random() < 0.20:
            new_policy("IHC", iid, [sb] + fam[:1])
    con.commit()


def create_main(path, seed=True, n=30):
    con = init_main(path)
    if seed:
        seed_main(con, n)
    return con


def dump_sql(path, out):
    """Write the schema and data of the main database as plain SQL (importable into MySQL/PostgreSQL with small edits)."""
    con = sqlite3.connect(path)
    Path(out).write_text("\n".join(con.iterdump()) + "\n", encoding="utf-8")
    con.close()


# ------------------------------------------------------------------ lookups (read only)
def like(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search_insureds(text, limit=20):
    """Name search only. Searching by policy number would let a clinic discover card numbers one character at a time."""
    return rows(
        """SELECT * FROM insureds WHERE full_name LIKE ? ESCAPE '\\' ORDER BY full_name COLLATE NOCASE LIMIT ?""",
        (like(text), limit),
    )


def get_insured(iid):
    return rows("SELECT * FROM insureds WHERE id=?", (iid,), one=True)


def beneficiaries_of(iid):
    return rows(
        """SELECT b.*, (SELECT COUNT(*) FROM policy_beneficiaries pb WHERE pb.beneficiary_id=b.id) n_policies FROM beneficiaries b
                   WHERE b.insured_id=? ORDER BY CASE b.relationship WHEN 'Self' THEN 0 WHEN 'Employee' THEN 0 WHEN 'Spouse' THEN 1 WHEN 'Child' THEN 2 ELSE 3 END, b.full_name, b.birth_date""",
        (iid,),
    )


def get_beneficiary(bid):
    return rows(
        """SELECT b.*, i.full_name AS insured_name, i.holder_type FROM beneficiaries b JOIN insureds i ON i.id=b.insured_id WHERE b.id=?""",
        (bid,),
        one=True,
    )


def search_coverage(insured_q, beneficiary_q, limit=100):
    """Tracking search: by insured (policy holder) name, by beneficiary (patient) name, or both. One row per matching beneficiary + policy."""
    where, args = [], []
    if insured_q:
        where.append("i.full_name LIKE ? ESCAPE '\\'")
        args.append(like(insured_q))
    if beneficiary_q:
        where.append("b.full_name LIKE ? ESCAPE '\\'")
        args.append(like(beneficiary_q))
    if not where:
        return []
    return rows(
        """SELECT i.id AS insured_id, i.full_name AS insured_name, i.holder_type, b.id AS beneficiary_id, b.full_name AS beneficiary_name,
                          b.birth_date, b.gender, b.relationship, p.id AS policy_id, p.policy_no, p.plan_name, p.period_start, p.period_end, p.status, t.name AS type_name
                   FROM beneficiaries b JOIN insureds i ON i.id=b.insured_id
                   JOIN policy_beneficiaries pb ON pb.beneficiary_id=b.id JOIN policies p ON p.id=pb.policy_id JOIN policy_types t ON t.code=p.policy_type
                   WHERE """
        + " AND ".join(where)
        + """ ORDER BY i.full_name COLLATE NOCASE, b.full_name COLLATE NOCASE, b.birth_date, t.code, p.period_start DESC LIMIT ?""",
        (*args, limit),
    )


def policies_of_beneficiary(bid):
    return rows(
        """SELECT p.*, t.name AS type_name, t.category FROM policies p JOIN policy_types t ON t.code=p.policy_type
                   JOIN policy_beneficiaries pb ON pb.policy_id=p.id WHERE pb.beneficiary_id=? ORDER BY t.code, p.period_start DESC""",
        (bid,),
    )


def get_policy(pid):
    return rows(
        "SELECT p.*, t.name AS type_name FROM policies p JOIN policy_types t ON t.code=p.policy_type WHERE p.id=?",
        (pid,),
        one=True,
    )


def covers(pid, bid):
    return (
        rows("SELECT 1 FROM policy_beneficiaries WHERE policy_id=? AND beneficiary_id=?", (pid, bid), one=True)
        is not None
    )


def registration_by_notice(notice_no):
    return rows("SELECT * FROM claim_register WHERE notice_no=?", (notice_no,), one=True)


def registration(claim_no):
    return rows("SELECT * FROM claim_register WHERE claim_no=?", (claim_no,), one=True)


# ------------------------------------------------------------------ the only write: register a claim
def default_path(pccms_db_path):
    import os

    return os.environ.get("PCCMS_MAIN_DB") or str(Path(pccms_db_path).with_name("main_insurance.sqlite3"))


def register_claim(
    notice_no,
    policy_id,
    beneficiary_id,
    notification_date,
    amount_cents,
    admit_date,
    clinic_code,
    clinic_name,
    diagnosis,
    registered_by,
    when,
    con=None,
):
    """Register a clinic notice under a policy and return the row (with the new CLM number). Idempotent per notice number,
    so a retry after a half-finished attempt returns the same claim number instead of making a second one."""
    con = con or db()
    if con.in_transaction:
        con.rollback()
    con.execute("BEGIN IMMEDIATE")  # claim numbers are handed out one at a time
    try:
        old = con.execute("SELECT * FROM claim_register WHERE notice_no=?", (notice_no,)).fetchone()
        if old:
            con.rollback()
            return old
        pol = con.execute("SELECT * FROM policies WHERE id=?", (policy_id,)).fetchone()
        if (
            pol is None
            or not con.execute(
                "SELECT 1 FROM policy_beneficiaries WHERE policy_id=? AND beneficiary_id=?", (policy_id, beneficiary_id)
            ).fetchone()
        ):
            raise MainDbError("not_covered")
        if pol["status"] != "active":
            raise MainDbError("policy_inactive")
        if not pol["period_start"] <= admit_date <= pol["period_end"]:
            raise MainDbError("outside_period")
        if amount_cents > pol["sum_insured_cents"]:
            raise MainDbError("exceeds_sum_insured")
        year = int(when[:4])
        con.execute("INSERT OR IGNORE INTO claim_sequences(year,last) VALUES (?,0)", (year,))
        con.execute("UPDATE claim_sequences SET last=last+1 WHERE year=?", (year,))
        n = con.execute("SELECT last FROM claim_sequences WHERE year=?", (year,)).fetchone()[0]
        con.execute(
            """INSERT INTO claim_register(claim_no,notice_no,policy_id,beneficiary_id,notification_date,amount_cents,clinic_code,clinic_name,
                       diagnosis,admit_date,status,registered_by,registered_at) VALUES (?,?,?,?,?,?,?,?,?,?, 'registered', ?,?)""",
            (
                "CLM-%d-%06d" % (year, n),
                notice_no,
                policy_id,
                beneficiary_id,
                notification_date,
                amount_cents,
                clinic_code,
                clinic_name,
                diagnosis,
                admit_date,
                registered_by,
                when,
            ),
        )
        row = con.execute("SELECT * FROM claim_register WHERE notice_no=?", (notice_no,)).fetchone()
        con.commit()
        return row
    except Exception:
        con.rollback()
        raise
