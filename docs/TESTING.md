# Testing

```
pip install -r requirements-dev.txt
pytest -q          # 143 tests, about 2 minutes
```

Every test builds its own temporary instance folder with demo data (`flask init-db --seed` equivalent), so tests never touch your real `instance/`.

| File | Tests | What it covers |
|---|---|---|
| `tests/test_flow.py` | 24 | End-to-end business flow: login and roles, the full Pending → … → Paid chain, Reject and resubmit, deductions (confirm / dispute / cancel), document requests, the Finance role (cheque / ABA, batch settle, access limits), notifications, transmittal batches, card verification, tracking lookup, clinic isolation, rate limits |
| `tests/test_regression.py` | 52 | One test per defect found in QA: lenient dates, NaN amounts, non-ASCII CSRF tokens, huge or malformed ids, duplicate clinics / e-mails, password-reset expiry, upload checks, CSV / Excel formula injection, schema auto-creation, admin role rules, SMTP / outbox |
| `tests/test_v6.py` | 21 | Simulated main database rules, migration from an older schema (`tests/legacy_schema_v5.sql`) and from the pre-Finance statuses (`PaymentDone` / `Outstanding`), Tracking, Add buttons (no tick boxes), history filters and exports, Data Analysis filters and Excel |
| `tests/test_v15.py` | 5 | Open redirect through `next`, `²`-style ids that crashed `int()`, malformed dashboard year |

Shared helpers (`app` fixture, `login`, `post`, `token`, `claim_data`, `verify`) live in `tests/test_flow.py`.

## What the suite checks for every change
* Status machine: a claim can only move forward through the allowed step, by the allowed role; wrong role, wrong status, stale selections and duplicate submits are refused; a batch changes all claims or none.
* Money: amounts are integer cents; payable and paid amounts follow the confirmed deduction.
* Access: clinics never see another clinic's claims or files; Finance and System Admin cannot open claim details; every POST needs a CSRF token.
* Robustness: bad ids, dates, amounts, JSON and query strings give a normal error page, never HTTP 500.

## Known gaps (candidates for new tests)
* No automated browser (Playwright) tests are kept in the repository; the screenshots in `docs/screenshots/` were taken manually with Playwright.
* The three JSON endpoints listed in `docs/DATABASE.md` are tested although the screens no longer call them.

## Manual browser check (before a release)
1. `flask init-db --seed`, `python run.py`.
2. Log in as `officer`, `finance`, `sunrise`; open each menu item in English and Khmer, Light and Dark, and at phone width.
3. Run one claim through all eight statuses, including one deduction and one document request.
