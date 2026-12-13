-- =====================================================================================================
-- People & Partners Insurance PLC — MAIN DATABASE (simulated core system)
-- A separate database from PCCMS. PCCMS only reads policy data from it and writes claim registrations to it
-- (through members.py). When the real core system is available, only members.py changes; this file is
-- the contract: every table/column below is something the real system must be able to answer.
-- Money is stored as integer cents (USD). Dates are ISO text YYYY-MM-DD.
-- =====================================================================================================
PRAGMA foreign_keys = ON;

-- Product catalogue
CREATE TABLE IF NOT EXISTS policy_types (
    code        TEXT PRIMARY KEY,                      -- CHC, IHC, PA, WM (the prefix of the policy number)
    name        TEXT NOT NULL,                         -- Healthcare, International Healthcare, Personal Accident, Workman
    category    TEXT NOT NULL CHECK (category IN ('Health','International Health','Accident','Workman')),
    description TEXT
);

-- Plans a policy can be sold under (the list can grow)
CREATE TABLE IF NOT EXISTS policy_plans (
    name        TEXT PRIMARY KEY,                      -- Standard Care, Executive Care, Premium Care ...
    sort_order  INTEGER NOT NULL
);

-- The insured = the POLICY HOLDER: a company or a person who buys policies. One insured holds many policies
-- that cover many beneficiaries (the patients). Searched by name from the clinic's Tracking page.
CREATE TABLE IF NOT EXISTS insureds (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    insured_no  TEXT NOT NULL UNIQUE,                  -- internal id, not shown to clinics
    full_name   TEXT NOT NULL,                         -- company name or person name
    holder_type TEXT NOT NULL CHECK (holder_type IN ('Company','Individual')),
    phone       TEXT,
    address     TEXT,
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive'))
);
CREATE INDEX IF NOT EXISTS idx_insureds_name ON insureds(full_name COLLATE NOCASE);

-- Beneficiaries = the people who receive treatment (the patients) under an insured: employees, spouse, children, parents
-- (an individual holder who is also covered is 'Self'). Two different people may share a name (different birth date).
CREATE TABLE IF NOT EXISTS beneficiaries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    insured_id   INTEGER NOT NULL REFERENCES insureds(id),
    full_name    TEXT NOT NULL,
    birth_date   TEXT NOT NULL,
    gender       TEXT NOT NULL CHECK (gender IN ('Female','Male')),
    relationship TEXT NOT NULL CHECK (relationship IN ('Self','Employee','Spouse','Child','Parent')),
    UNIQUE (insured_id, full_name, birth_date)
);
CREATE INDEX IF NOT EXISTS idx_benef_insured ON beneficiaries(insured_id);
CREATE INDEX IF NOT EXISTS idx_benef_name ON beneficiaries(full_name COLLATE NOCASE);

-- A policy contract. One insured can hold several policies of different types.
CREATE TABLE IF NOT EXISTS policies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_no       TEXT NOT NULL UNIQUE,              -- printed on the member card: <CHC|IHC|PA|WM>/PPI/<C|CR|CRn|CRnn>-<4+ digits>, e.g. CHC/PPI/CR10-1085
    policy_type     TEXT NOT NULL REFERENCES policy_types(code),
    insured_id      INTEGER NOT NULL REFERENCES insureds(id),
    plan_name       TEXT NOT NULL,
    period_start    TEXT NOT NULL,
    period_end      TEXT NOT NULL,
    sum_insured_cents INTEGER NOT NULL CHECK (sum_insured_cents > 0),
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended','cancelled')),
    CHECK (period_end >= period_start),
    CHECK (policy_no LIKE policy_type || '/PPI/C%-%')
);
CREATE INDEX IF NOT EXISTS idx_policies_insured ON policies(insured_id);

-- Who is covered by which policy (the member card)
CREATE TABLE IF NOT EXISTS policy_beneficiaries (
    policy_id      INTEGER NOT NULL REFERENCES policies(id),
    beneficiary_id INTEGER NOT NULL REFERENCES beneficiaries(id),
    PRIMARY KEY (policy_id, beneficiary_id)
);

-- Claims that the Medical Claims Officer registered from a clinic notice (written by PCCMS through members.py)
CREATE TABLE IF NOT EXISTS claim_register (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no          TEXT NOT NULL UNIQUE,            -- CLM-2026-000001, issued by this system
    notice_no         TEXT NOT NULL UNIQUE,            -- NTC-2026-000123 from PCCMS (makes registering idempotent)
    policy_id         INTEGER NOT NULL REFERENCES policies(id),
    beneficiary_id    INTEGER NOT NULL REFERENCES beneficiaries(id),
    notification_date TEXT NOT NULL,
    amount_cents      INTEGER NOT NULL CHECK (amount_cents > 0),
    clinic_code       TEXT,
    clinic_name       TEXT,
    diagnosis         TEXT,
    admit_date        TEXT,
    status            TEXT NOT NULL DEFAULT 'registered' CHECK (status IN ('registered','under_review','approved','rejected','paid')),
    registered_by     TEXT NOT NULL,
    registered_at     TEXT NOT NULL,
    FOREIGN KEY (policy_id, beneficiary_id) REFERENCES policy_beneficiaries(policy_id, beneficiary_id)   -- only a covered person can be registered
);
CREATE INDEX IF NOT EXISTS idx_register_policy ON claim_register(policy_id);

-- Yearly counter for claim numbers
CREATE TABLE IF NOT EXISTS claim_sequences (
    year INTEGER PRIMARY KEY,
    last INTEGER NOT NULL
);
