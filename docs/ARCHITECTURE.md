# Architecture

PCCMS is a classic server-rendered Flask application: Jinja templates, one SQLite file for PCCMS data, a second SQLite file that simulates the insurer's main database, and one JavaScript file.

## Modules (`pccms/`)

| Module | Responsibility |
|---|---|
| `__init__.py` | App factory, blueprint registration, security headers (CSP, no-store), error pages, JSON-vs-HTML error handling |
| `core.py` | `get_db` / `q`, CSRF, `login_required(role)` (a role or a tuple of roles), validators (`valid_date`, `parse_amount`, `to_id`, `safe_next`, `password_problem`), paging / sorting / `like` helpers, the constants `STATUSES`, `PAY_METHODS`, `CLAIM_TYPES` |
| `services.py` | All business rules that change claims: `create_claim`, `update_claim`, `make_batch`, `officer_review`, `propose_deduction`, `cancel_deduction`, `clinic_reply_deduction`, `request_documents`, `documents_added`, `finance_settle`, notifications and the analytics queries |
| `views_auth.py` | Login / logout, forced and voluntary password change, approval-based password reset |
| `views_clinic.py` | Clinic area (always filtered by `g.user["clinic_id"]`) |
| `views_officer.py` | Officer area: clinics, patient list, review actions, deduction, document request, dashboard, notifications, audit |
| `views_finance.py` | Finance area: To settle, Settled, settle action, CSV |
| `views_admin.py` | System Admin: users and audit trail |
| `views_common.py` | Claim detail page, tracking JSON, file download / ZIP, slips, language switch |
| `db.py` | Schema creation, migrations, demo seed, CLI commands |
| `maindb.py`, `members.py` | Simulated main insurance database and the single gateway the pages use (`members.source()`) |
| `mailer.py` | Writes every message to `outbox`, sends through SMTP when configured |
| `i18n.py` | `S = {key: (English, Khmer)}`; `tr()` falls back to English, then to the key |

## Request flow

1. `before_request` loads the user from the session, checks the account is active, and enforces CSRF on every POST (form field `csrf_token` or header `X-CSRF-Token`).
2. `login_required("role")` rejects other roles with 403. Clinic routes add `clinic_id = ?` to every query; the claim detail page checks the same.
3. A route validates input, calls a function in `services.py`, flashes a translated message (`flash_t(key)`) and redirects.
4. `services.py` functions that change several rows start `BEGIN IMMEDIATE`, re-check the claim status inside the transaction, and either commit everything or roll back and raise `Blocked(key)` (an i18n message key). A batch of 20 claims therefore changes all 20 or none.

## Status machine

```
Pending ──clinic: Document to Insurance (batch)──▶ Send ──officer──▶ Received
Received ──officer (reason required)──▶ Reject ──clinic edits──▶ Pending        (same claim number)
Received ──officer: Bring To Acc──▶ BringToAcc ──finance: Settle──▶ Settle
Settle ──officer: Bring from finance──▶ BringFromFinance ──clinic: Payment from Insurance (batch)──▶ Paid
```

| Transition | Done by | Condition |
|---|---|---|
| Pending → Send | Clinic (batch + slip) | Signed by a name; all selected claims still Pending |
| Send → Received | Officer | |
| Received → Reject | Officer | Reason required |
| Reject → Pending | Clinic edit | Claim number kept; history row "resubmitted"; officer is notified |
| Received → BringToAcc | Officer | No open document request; no deduction waiting for the clinic (`deduct_status` empty or `confirmed`); `payable_cents` is set to the amount to pay |
| BringToAcc → Settle | Finance (batch) | Settle date not in the future, valid method, non-empty reference; the paid amount is the payable amount |
| Settle → BringFromFinance | Officer | |
| BringFromFinance → Paid | Clinic (batch + slip) | |

Every transition adds a `claim_trackings` row (who, when, note), writes an `audit_log` entry and creates the notifications for the other side.

Deduction states (`claims.deduct_status`): empty → `awaiting` (officer proposed) → `confirmed` or `disputed` (clinic answered). The officer can cancel or propose again; only a `confirmed` deduction allows Bring To Acc.

## Money

All amounts are integer cents (`amount_cents`, `payable_cents`, `pay_amount_cents`, `total_cents`). `core.parse_amount` accepts at most two decimals and rejects NaN / negative / huge values; screens format with `money()`. The clinic payment pages and slips show the payable amount, not the billed amount.

## Member data and card verification

The pages never read the main-database tables directly. They call `members.source()`, which returns `SimulatedSource` (reads `instance/main_insurance.sqlite3`). To connect the real system, write a class with the same methods (`search_insureds`, `get_insured`, `beneficiaries_of`, `get_beneficiary`, `policies_of_beneficiary`, `get_policy`, `covers`, `search_coverage`, `register_claim`, `registration_by_notice`) and select it with `PCCMS_MEMBER_SOURCE`.

Clinic **Tracking** → search insured and/or beneficiary (at least 2 letters) → every matching policy is listed → the clinic compares the row with the patient's card → **New Record** (`POST /clinic/tracking/new`) stores a `card_verifications` row and opens the claim form. A card check can start one record, within one hour. `claims.member_id`, `insured_id` and `policy_id` are ids in the main database (not foreign keys); patient name, birthday, policy number and company are copied into the claim.

## Security design

* Sessions: signed cookie, `HttpOnly`, `SameSite=Lax`, `Secure` when `PCCMS_HTTPS=1`; the secret is `PCCMS_SECRET` or a random `instance/secret.key`.
* Passwords: PBKDF2 hashes; minimum 8 characters with upper-case, lower-case and a digit; new / reset accounts must change the password at first login; 5 failed logins lock the account for 10 minutes.
* CSP `script-src 'self'`: no inline scripts or handlers anywhere; behaviour is attached in `static/js/app.js` through `data-*` attributes.
* Uploads: extension allow-list, magic-byte check, random stored names, size and count limits, served through an authorised route (never from a public folder).
* Exports: CSV / Excel cells starting with `= + - @` are neutralised (`csv_safe`).
* Redirect targets from forms go through `safe_next` (local paths only). Numeric ids go through `to_id` and the `<id:...>` URL converter.
* Roles: System Admin and Finance cannot open the claim detail page; Finance lists show amounts and the clinic's bank account only.

## Front end

`templates/base.html` (layout, menu per role, language / theme switch), `_macros.html` (status pill, tracking dialog), page templates per role. `static/js/app.js` provides: menu, theme, auto-submit filters, the Add / Added records list (`#review-form`, `#batch-form`), tracking dialog, insured-name suggestions, double-submit protection (`data-once`). `static/css/app.css` has light and dark colour tokens and the responsive rules.
