-- PCCMS database schema (SQLite). Money is stored as integer cents (USD).
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS clinics (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_code         TEXT NOT NULL UNIQUE,            -- e.g. PC-0001 (Clinic ID)
    clinic_name         TEXT NOT NULL,
    license_no          TEXT NOT NULL,                   -- Ministry of Health licence
    tin                 TEXT NOT NULL,                   -- Tax Identification Number
    address             TEXT NOT NULL,
    city_province       TEXT NOT NULL DEFAULT 'Phnom Penh',
    contact_name        TEXT NOT NULL,
    contact_position    TEXT NOT NULL,
    contact_phone       TEXT NOT NULL,
    bank_name           TEXT NOT NULL,
    bank_account_name   TEXT NOT NULL,
    bank_account_number TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_id             INTEGER REFERENCES clinics(id),  -- NULL for internal claims officers
    username              TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email                 TEXT NOT NULL COLLATE NOCASE,
    password_hash         TEXT NOT NULL,
    role                  TEXT NOT NULL CHECK (role IN ('claims_officer','clinic_admin')),
    force_password_change INTEGER NOT NULL DEFAULT 0,
    is_active             INTEGER NOT NULL DEFAULT 1,
    failed_attempts       INTEGER NOT NULL DEFAULT 0,
    locked_until          TEXT,
    created_at            TEXT NOT NULL,
    CHECK ((role = 'clinic_admin' AND clinic_id IS NOT NULL) OR (role = 'claims_officer' AND clinic_id IS NULL))
);

-- Simulated read-only copy of the insurer's member database (fictional data; replaced by a real connector later, see members.py).
CREATE TABLE IF NOT EXISTS company_members (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_no     TEXT NOT NULL,
    item_no       TEXT NOT NULL DEFAULT '001',
    member_name   TEXT NOT NULL,
    birth_date    TEXT NOT NULL,
    gender        TEXT NOT NULL CHECK (gender IN ('Female','Male')),
    insured_name  TEXT NOT NULL,
    plan          TEXT NOT NULL,
    period_start  TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended','cancelled')),
    UNIQUE (policy_no, item_no)
);
CREATE INDEX IF NOT EXISTS idx_members_name ON company_members(member_name COLLATE NOCASE);

-- Every time a clinic checks a patient's insurance card against the member database.
CREATE TABLE IF NOT EXISTS card_verifications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_id      INTEGER NOT NULL REFERENCES clinics(id),
    user_id        INTEGER NOT NULL REFERENCES users(id),
    member_id      INTEGER REFERENCES company_members(id),
    policy_entered TEXT NOT NULL,
    result         TEXT NOT NULL CHECK (result IN ('valid','card_mismatch','not_found','not_active','expired')),
    source         TEXT NOT NULL DEFAULT 'simulated',
    checked_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cardver_user ON card_verifications(user_id, checked_at);

CREATE TABLE IF NOT EXISTS claims (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no         TEXT NOT NULL UNIQUE,               -- NTC-2026-000001
    clinic_id        INTEGER NOT NULL REFERENCES clinics(id),
    insured_name     TEXT NOT NULL,                      -- policyholder / insured company
    patient_name     TEXT NOT NULL,
    gender           TEXT NOT NULL CHECK (gender IN ('Female','Male')),
    age              INTEGER NOT NULL CHECK (age BETWEEN 0 AND 130),
    diagnosis        TEXT NOT NULL,
    claim_type       TEXT NOT NULL,                      -- claim code type
    contact_number   TEXT NOT NULL,
    admit_date       TEXT NOT NULL,
    discharge_date   TEXT,
    amount_cents     INTEGER NOT NULL CHECK (amount_cents > 0),
    status           TEXT NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending','Outstanding','Paid')),
    remark           TEXT,
    card_verification_id INTEGER REFERENCES card_verifications(id),
    member_id        INTEGER REFERENCES company_members(id),
    birth_date       TEXT,
    policy_no        TEXT,
    company_claim_no TEXT UNIQUE,                        -- new claim number made by the officer: CLM-YYYY-NNNNNN
    company_claim_at TEXT,
    company_claim_by INTEGER REFERENCES users(id),
    created_by       INTEGER REFERENCES users(id),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_clinic_status ON claims(clinic_id, status);
CREATE INDEX IF NOT EXISTS idx_claims_admit ON claims(admit_date);

CREATE TABLE IF NOT EXISTS claim_files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id      INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    original_name TEXT NOT NULL,
    stored_name   TEXT NOT NULL UNIQUE,
    size_bytes    INTEGER NOT NULL,
    uploaded_by   INTEGER REFERENCES users(id),
    uploaded_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transmittal_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT NOT NULL UNIQUE,
    clinic_id   INTEGER NOT NULL REFERENCES clinics(id),
    batch_type  TEXT NOT NULL CHECK (batch_type IN ('document_submission','payment_settlement')),
    claim_count INTEGER NOT NULL,
    total_cents INTEGER NOT NULL,
    signed_by   TEXT,
    created_by  INTEGER REFERENCES users(id),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_claims (
    batch_id     INTEGER NOT NULL REFERENCES transmittal_batches(id) ON DELETE CASCADE,
    claim_id     INTEGER NOT NULL REFERENCES claims(id),
    amount_cents INTEGER NOT NULL,                      -- snapshot at the time of the batch
    PRIMARY KEY (batch_id, claim_id)
);

CREATE TABLE IF NOT EXISTS claim_trackings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id           INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    status             TEXT NOT NULL CHECK (status IN ('Pending','Outstanding','Paid')),
    action_date        TEXT NOT NULL,
    action_by_user_id  INTEGER REFERENCES users(id),
    transmittal_batch_id INTEGER REFERENCES transmittal_batches(id),
    note               TEXT
);
CREATE INDEX IF NOT EXISTS idx_tracking_claim ON claim_trackings(claim_id);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_id  INTEGER REFERENCES clinics(id),
    type       TEXT NOT NULL CHECK (type IN ('record_created','document_submitted','payment_received','password_request')),
    message    TEXT NOT NULL,
    ref_type   TEXT,
    ref_id     INTEGER,
    is_read    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_read ON notifications(is_read, created_at);

CREATE TABLE IF NOT EXISTS password_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    token       TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','used')),
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER REFERENCES users(id),
    action     TEXT NOT NULL,
    entity     TEXT,
    entity_id  INTEGER,
    detail     TEXT,
    ip         TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Simulated e-mail outbox (welcome credentials / guides). Replace with SMTP in production.
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    to_email   TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
