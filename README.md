# PCCMS — Partner Clinic Claim Management System (version 16)

A Flask + SQLite web application that lets the panel clinics of an insurer (People & Partners Insurance PLC, fictional use case)
verify a patient's insurance card, register and send medical claims, and follow every claim until the money is paid.
Developed as a Year-4 research project at Norton University (Computer Studies Dept., 2026-2027).

* English / Khmer interface, Light / Dark mode, works on phones.
* Four roles: **Panel Clinic (Clinic Admin)**, **Medical Claims Officer**, **Finance / Account**, **System Admin**.
* Money is stored as integer cents (US dollars). Every important action is written to an audit trail.

## Claim workflow (8 statuses)

```
Pending → Send → Received ─┬→ Reject ──(clinic edits and resubmits, same claim number)──→ Pending
                           └→ Bring To Acc → Settle → Bring from finance → Paid
```

| Status | Who moves it | Meaning |
|---|---|---|
| Pending | Clinic | Record registered after the card check; can still be edited |
| Send | Clinic | Hard documents sent to the insurer in a batch (printable transmittal slip) |
| Received | Officer | Documents received |
| Reject | Officer | Rejected with a reason; the clinic edits and resubmits (back to Pending, history kept) |
| Bring To Acc | Officer | Payable amount confirmed and sent to Accounts |
| Settle | Finance | Paid by cheque / ABA e-payment / bank transfer / cash (date + reference recorded) |
| Bring from finance | Officer | Payment done, brought back from Finance |
| Paid | Clinic | The clinic confirms it received the money (in a batch) |

Special rules
* **Deduction** — while a claim is *Received* the officer may set a lower payable amount with a reason (for example total $200, payable $196 because a $4 Covid test is not covered). The clinic must **Confirm** or **Dispute** (with a comment). *Bring To Acc* is blocked until it is confirmed.
* **Document request** — the officer can ask for more documents; the clinic uploads them; *Bring To Acc* is blocked while a request is open.
* **Payment methods** — Cheque, E-payment ABA Bank (USD), Bank transfer (other bank, USD), Cash. One payment can settle many claims.
* **Selecting claims** — officer, finance and clinic lists use an **Add** button per row and an *Added records* list (no tick boxes); one action button then applies to the whole list, all-or-nothing.

## What each role can do

| Role | Pages |
|---|---|
| Panel Clinic | Tracking (find the insured / beneficiary, compare the policy with the card, **New Record**) · Patient Information · Document to Insurance · Payment from Insurance · Transmittal History · Notifications · Data Analysis (filters, statistics, charts, Excel download) |
| Claims Officer | Dashboard · Panel Clinics (create / edit / switch on-off, clinic login is created with the clinic) · Patient Information (all clinics: filters, print, CSV, file download/ZIP, review actions, deduction, document request) · Notifications (incl. password-reset requests) · Audit Trail |
| Finance | To settle · Settled (CSV export). Sees amounts and the clinic's bank details only — never medical details |
| System Admin | Users (create, edit, switch on/off, reset password) · Audit Trail. Cannot open claims |

Screenshots: `docs/screenshots/`. Walk-through for each role: `docs/USER_GUIDE.md`.

## Run it (first time)

Requires Python 3.10+ (tested on 3.13).

```
python -m venv .venv
source .venv/bin/activate                  # Windows: .venv\Scripts\activate
pip install -r requirements.txt            # Flask + openpyxl
export FLASK_APP=run.py                    # PowerShell: $env:FLASK_APP="run.py"
flask init-db --seed                       # DEMO data (see below)
python run.py                              # http://127.0.0.1:5000
```

Run these commands from the folder that contains `run.py`.

Demo logins (**DEMO ONLY** — never use them for real data)

| Role | Username | Password |
|---|---|---|
| Claims Officer | `officer` | `Officer@2026` |
| Finance | `finance` | `Finance@2026` |
| Panel Clinics | `sunrise`, `riverside`, `angkor`, `mekong` | `Clinic@2026` |
| System Admin | none in the demo — create with `flask create-admin` | |

### Start with no data (real use)

```
flask init-db                  # empty database, no demo users
flask create-admin             # the first System Admin (asks for username, e-mail, password)
python run.py
```

Then sign in as the Admin → **Users** → create the Claims Officer(s) and Finance user(s). The officer creates each Panel Clinic under
**Panel Clinics → New clinic** (the clinic login is created with it). `flask create-officer` creates an officer from the terminal instead.
Delete the `instance/` folder first if you want to throw away earlier demo data.

### Commands

| Command | Purpose |
|---|---|
| `flask init-db [--seed]` | Create / upgrade the database; `--seed` adds demo data. Older databases (including the pre-Finance statuses) are migrated automatically |
| `flask create-admin` | Create a System Admin |
| `flask create-officer` | Create a Claims Officer |
| `flask init-main-db [--reset]` | (Re)create the simulated main insurance database |
| `flask export-main-sql` | Export the simulated main database to `database/main_insurance_data.sql` |

### Configuration (environment variables)

| Variable | Meaning |
|---|---|
| `PCCMS_INSTANCE` | Folder for the databases, uploads and secret key (default `./instance`) |
| `PCCMS_SECRET` | Session signing key (default: random key stored in `instance/secret.key`) |
| `PCCMS_HTTPS=1` | Secure cookies + HSTS (set when served over HTTPS) |
| `PCCMS_BEHIND_PROXY=1` | Trust one reverse proxy's `X-Forwarded-*` headers (real client IPs in the audit log) |
| `PCCMS_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FROM`, `_SECURITY` | Real e-mail (`_SECURITY` = `starttls`, `ssl` or `none`). Without `PCCMS_SMTP_HOST` nothing is sent; messages stay in the `outbox` table as *saved* |
| `PCCMS_MEMBER_SOURCE`, `PCCMS_MAIN_DB` | Member data source (default `simulated`) and the path of the simulated main database |
| `HOST`, `PORT`, `PCCMS_DEBUG` | Development server only |

For production use HTTPS and a WSGI server, for example `pip install waitress && waitress-serve --call pccms:create_app`, and back up
the whole `instance/` folder (SQLite is in WAL mode: copy `pccms.sqlite3*` together or use `sqlite3 pccms.sqlite3 ".backup copy.db"`).

## Tests

```
pip install -r requirements-dev.txt
pytest                         # 143 tests, about 2 minutes
```

`docs/TESTING.md` explains what is covered.

## Project layout

```
run.py                  development entry point
pccms/                  the application package
  __init__.py           app factory, security headers, error pages
  core.py               DB access, CSRF, login decorators, validation and formatting helpers
  services.py           business logic: status machine, deductions, document requests, notifications, analytics
  views_*.py            routes: auth, clinic, officer, finance, admin, common
  db.py                 schema creation, migrations, demo seed, CLI commands
  maindb.py, members.py simulated main insurance database and the gateway used by the pages
  mailer.py             outbox + optional SMTP sending
  i18n.py               English / Khmer texts
  templates/, static/   Jinja pages, CSS, JavaScript (all JS in static/js/app.js because of the strict CSP)
database/               schema.sql (PCCMS) and the main-database schema / data
tests/                  pytest suite
docs/                   architecture, database, user guide, testing, changelog, screenshots, ERD (PDF)
```

## Security notes

CSRF tokens, hashed passwords (PBKDF2), login lock-out (5 failures → 10 minutes), forced password change for new accounts,
approval-based password reset (requests expire after 48 h / 24 h), row-level clinic isolation, role checks on every route,
parameterised SQL (LIKE wildcards escaped), upload allow-list (PDF, PNG, JPG, WEBP, DOCX, XLSX; max 10 MB each, 15 per claim) with a magic-byte check and
random stored names, strict Content-Security-Policy (no inline scripts), `no-store` caching of data pages, CSV/Excel formula-injection guard,
all-or-nothing batch changes in write-locked transactions, unique constraints and duplicate checks, redirect targets validated (`safe_next`).

Known limitations: the member database is simulated; the e-mail contains no passwords (a new password is shown once on screen or chosen by the user on the status page);
password-reset approval depends on the officer verifying the caller; no real bank integration — Finance records what was paid, it does not pay.

## More documentation

* `docs/ARCHITECTURE.md` — modules, request flow, status machine, security design
* `docs/DATABASE.md` — every table and relationship (ERD in `docs/erd/`)
* `docs/USER_GUIDE.md` — how each role uses the system
* `docs/TESTING.md` — test strategy
* `docs/CHANGELOG.md` — what changed in each version
* `docs/archive/` — historical QA report of version 5
