> **Historical document.** This QA report describes the review of project version 5. The statuses, roles and screens it mentions were replaced in later versions; see `docs/CHANGELOG.md` and `docs/ARCHITECTURE.md` for the current system.

# PCCMS — QA, Debugging & Quality Improvement Report

Scope: the uploaded `PCCMS_project_5` (Flask + SQLite, Claims Officer and Clinic roles, English/Khmer).
Approach: read all ~3,100 lines, run the app, attack it with edge cases (test client **and** a real Chromium at three screen sizes), write a failing test for every defect, fix the root cause, re-run everything. The technology stack was not changed and no working feature was removed.

**Result:** 103 automated tests pass (14 original + 89 new), 17 browser checks pass, 39 page × screen-size combinations load without overflow, console errors or CSP violations, and the database upgrade path from the original version was verified. No known critical bug remains; see section 6 for limitations.

---

## 1. Bugs discovered and how they were fixed

Severity: **High** = security, wrong business result, or a feature that does not work · **Medium** = crash/500 on bad input or clear usability failure · **Low** = polish / hardening.
"Proof" shows the test that failed on the original code (a real, reproduced defect), not a guess.

| # | Sev | Problem (original code) | Root cause → fix | Proof |
|---|---|---|---|---|
| 1 | High | **Dashboard clinic/year filters and Data-Analysis year filter did nothing.** Print-view "Back" button also dead. | Pages send `Content-Security-Policy: script-src 'self'`, which blocks inline `onchange=` / `javascript:` handlers; those controls have no submit button. → Handlers moved to `app.js` (`data-autosubmit`, `data-back`). | Real browser: URL unchanged after selecting; `test_no_inline_handlers_or_javascript_urls` |
| 2 | High | **Card-number check could be bypassed.** Member search matched on *policy number*, with no rate limit, so a clinic could find a valid number one character at a time. | Search by policy number removed; name only. | `test_member_search_does_not_leak_policy_numbers` |
| 3 | High | **Edit let a clinic move the admit date outside the patient's coverage period** (only *create* checked it). | Coverage rule now applied on edit too. | `test_edit_cannot_move_admit_date_outside_coverage` |
| 4 | High | **Dates like `2026-1-5` were accepted** (`strptime` is lenient). String comparisons then break, bypassing the coverage and discharge-date checks and corrupting month grouping. | Strict `YYYY-MM-DD` regex + calendar check. | `test_non_canonical_dates_rejected` |
| 5 | High | **Approved password-reset requests never expired** — an approval from months ago still allowed a takeover. | Pending requests expire after 48 h, approvals after 24 h; stale requests cannot be approved. | `test_password_reset_request_expires`, `test_stale_pending_request_cannot_be_approved` |
| 6 | High | **Duplicate clinics / e-mail addresses allowed.** Two accounts with one e-mail made "forgot password" pick an arbitrary account. | Duplicate name / licence / TIN / e-mail / username rejected with a field message; database unique indexes as a second line of defence. | `test_duplicate_clinic_data_rejected`, `test_unique_email_enforced_by_database` |
| 7 | High | **Initial clinic password stored in plaintext** in the `outbox` table. | Password is shown once on screen and no longer written to the outbox. | `test_new_clinic_…_no_password` |
| 8 | High | **`python run.py` on a clean checkout crashed** (`no such table`) unless `init-db` was run first; demo members were hard-wired to 2026, so the demo (and the test-suite) would break on 1 Jan 2027. | Schema auto-created on start; demo and tests now follow the current year. | `test_fresh_start_creates_schema…`, `test_demo_data_is_valid_in_the_current_year` |
| 9 | Med | Amount `NaN` → HTTP 500 (`Decimal('NaN') <= 0` raises). | `Decimal.is_finite()` check. | `test_bad_amounts_are_rejected_not_500` |
| 10 | Med | Non-ASCII CSRF token → HTTP 500 (`hmac.compare_digest(str)`). | Compare as UTF-8 bytes. | `test_non_ascii_csrf_token_is_400_not_500` |
| 11 | Med | IDs such as `²` or 30-digit numbers → HTTP 500 (`isdigit()` / SQLite overflow) in forms, JSON, URLs and filters (`?clinic=999…`). | One `to_id()` helper and a bounded ASCII-digit `<id:>` URL converter everywhere. | `test_malformed_ids_never_500`, `test_huge_ids_in_filters_never_500` |
| 12 | Med | Malformed JSON body to `/clinic/verify-card` → 500. | Body validated. | `test_malformed_json_to_verify_card` |
| 13 | Med | Two records saved in the same second by one clinic could collide on the temporary notice number (timestamp-based) → 500. | Random temporary number. | `test_many_records_in_the_same_second…` |
| 14 | Med | **Validation errors were invisible**: the form re-hid itself, showing only the patient finder, and the patient had to be re-verified. | Form stays open with the verified patient and a message under each bad field. | `test_form_stays_open_…`; browser check |
| 15 | Med | Khmer language choice lost at login (`session.clear()`). | Language preserved across login/logout. | `test_language_survives_login_and_logout` |
| 16 | Med | **On phones the language and Light/Dark switches were squeezed to ~15 px** and unusable. | Moved into the user menu on small screens. | Browser measurement; `test_mobile_menu_…` |
| 17 | Med | Khmer file names destroyed: `ឯកសារ.pdf` was saved as `pdf`. | Unicode-preserving name cleaning. | `test_khmer_file_name_keeps_name_and_extension`; browser |
| 18 | Med | Any file starting with `PK` was accepted as .docx/.xlsx. | Must be a real Office zip (`[Content_Types].xml`). | `test_fake_office_files_are_rejected` |
| 19 | Med | No limit on files per record; password length unlimited. | 15 files per record; password ≤ 128 chars. | `test_file_count_cap`, `test_password_length_cap` |
| 20 | Med | LIKE wildcards in search boxes: `%%` listed every member; `_`/`%` behaved as patterns everywhere. | Wildcards escaped (`ESCAPE '\'`). | `test_search_wildcards_are_literal` |
| 21 | Med | Orphan file on disk when a record failed to save; late edit wrote a misleading "edited" history row; edit history had no user. | Cleanup on failure; `update_claim` checks `rowcount`; editor recorded. | `test_edit_records_the_editor_in_tracking` |
| 22 | Med | Races: two simultaneous submits could create two batches or duplicate numbers; same card check could create two records. | `BEGIN IMMEDIATE` for batch / claim-number creation; unique index on `card_verification_id`; WAL + busy timeout. | 3 threaded tests (run repeatedly) |
| 23 | Low | Unhandled errors/413/405 showed raw server pages; JSON calls got HTML. | Themed error pages, JSON for AJAX, safe 500 page, rollback. | `test_error_pages_…`, `test_unhandled_exception_…` |
| 24 | Low | Reset requests could flood the officer's notifications. | 3 per account per hour (response identical, no account enumeration). | `test_password_reset_requests_are_throttled` |
| 25 | Low | Failed logins, lock-outs and logouts not audited. | Audited (username truncated, control characters removed). | `test_failed_login_and_logout_are_audited` |
| 26 | Low | CSV guard missed tab / CR and added `'` to empty cells. | Fixed list `= + - @ \t \r`. | `test_csv_export_neutralises_formulas` |
| 27 | Low | Year list on a clinic's analysis page showed years from *other* clinics. | Scoped to the clinic. | `test_year_list_is_scoped_to_the_clinic` |
| 28 | Low | Print view silently cut off at 2,000 rows; overflowed on phones. | Visible warning; scrollable table. | `test_print_view_reports_truncation`; browser |
| 29 | Low | Tests hard-wired 2026 (time bomb). | Year-relative. | suite |
| 30 | Low | Stricter headers missing (`form-action`, `base-uri`, `object-src`, COOP, Permissions-Policy, `no-store`, HSTS under HTTPS). | Added. | `test_security_headers_and_no_store` |

**Checked and found *not* to be a vulnerability:** an open redirect through `/\evil.com`. Werkzeug percent-encodes the backslash, so the redirect stays on the same site. `safe_next()` now rejects it anyway (hardening only; the test failing on the original code is a strict-check artefact, not an exploit).

## 2. Improvements and completed features

- **Duplicate prevention:** identical record for the same patient (same admit date, claim code, diagnosis, amount) is refused; clinics deduplicated on name / licence / TIN / e-mail; one card check = one record, enforced by the database.
- **Validation:** per-field messages (English + Khmer) on the record and clinic forms; admit date cannot be in the future or before birth; coverage rule on create and edit.
- **New functions:** remove a wrongly uploaded file (while Pending); officer read-only view of a transmittal slip (linked from notifications and claim history); `flask create-officer` command; sortable columns on both patient lists; audit-trail search; officer search now also finds company claim number and policy number.
- **Robustness:** database auto-created; WAL mode; extra indexes; upgrade path for existing databases (tested); optional reverse-proxy mode (`PCCMS_BEHIND_PROXY`) so audit IPs are real.
- **UX:** errors announced to screen readers (`role=alert`), keyboard focus outline, double-click protection on record/batch forms, AJAX failure messages, out-of-order search responses ignored, mobile menu preferences.
- **Housekeeping:** unused imports removed, runtime vs dev requirements split, `.gitignore`, README rewritten (setup, configuration, limitations), `database/schema.sql`.

## 3. Testing report

### 3.1 Automated tests — `pytest` (103 tests)

| Suite | Tests | Passed | Failed |
|---|---|---|---|
| Original end-to-end (`tests/test_flow.py`; made year-relative, one case adapted for the new duplicate rule) | 14 | 14 | 0 |
| New regression tests (`tests/test_regression.py`) | 89 | 89 | 0 |

Those 89 cover: login/roles/RBAC across clinics, CRUD, search/filter/pagination/sorting incl. hostile input, form validation (valid + invalid + empty + duplicate), upload/download, password-reset flow, CSV/print, error pages, security headers, 3 concurrency scenarios.

**Baseline:** the first 86 of the new tests were run against the *original, untouched* code: **50 failed, 36 passed** (list in `docs/qa/baseline_failures_original_code.txt`). Failures are the defects above plus tests for the new rules/functions (duplicates, file removal, officer slip view, `create-officer`, sorting, throttling, truncation notice). The 3 concurrency tests were added afterwards.

### 3.2 Real-browser checks (Chromium, desktop 1366 / tablet 820 / phone 390)

| Check | Result |
|---|---|
| 13 pages (incl. the print view) × 3 sizes: no horizontal overflow, no console errors, no CSP violations | **Passed** (39 combinations; first run found the print-view overflow, fixed and re-run) |
| Dashboard clinic filter and year filter submit | **Passed** (failed on original) |
| Print-view Back button; sortable header | **Passed** |
| Phone: language switch → Khmer, dark theme | **Passed** |
| New record end-to-end: name search → wrong card number rejected → correct number opens form → bad amount shows message, form and patient stay → fix → saved with Khmer-named PDF | **Passed** |
| Remove uploaded file; create document batch → slip; officer opens slip and sees it in notifications | **Passed** |

Screenshots: `docs/qa/`.

### 3.3 Other
| Check | Result |
|---|---|
| Original version's database opens with the new code, integrity check OK, new indexes created | **Passed** |
| Database already containing duplicates: app starts and logs a warning | **Passed** |
| `database/schema.sql` loads into an empty SQLite database | **Passed** |
| Clean-setup run from the final ZIP (extract → `init-db --seed` → `pytest`) | **Passed** (see section 5) |

## 4. Module status

| Module | Status |
|---|---|
| Login / logout / lock-out / forced change / forgot-password approval | Working, tested |
| RBAC and clinic data isolation | Working, tested (cross-clinic file, claim, slip, edit, delete → 403/404) |
| Clinics (list, search, add, edit, activate) | Working, tested |
| Patient list (officer + clinic): search, filters, pagination, sorting | Working, tested |
| New record / card check / edit / files | Working, tested |
| Document to Insurance, Payment from Insurance, slips, history | Working, tested incl. concurrency |
| Notifications, company claim number | Working, tested incl. concurrency |
| Dashboard / data analysis / print / CSV | Working, tested (filters were broken, fixed) |
| English / Khmer, light / dark, responsive layout | Working, browser-verified |

## 5. Installation

See `README.md` ("Run (clean setup)"). In short: `pip install -r requirements.txt`, `flask init-db --seed` (or `flask init-db` + `flask create-officer`), `python run.py`.

## 6. Remaining issues and limitations

1. **E-mail is a stub.** The outbox records messages but nothing is sent. A real SMTP sender is needed before relying on welcome e-mails.
2. **Password reset trusts the officer.** Approval is only as safe as the officer's identity check (e.g. calling the clinic back). Requests expire and are rate-limited, but a request for someone else's e-mail still reaches the officer's queue.
3. **Card-number guessing.** With the simulated member data the policy-number space is small; 10 failed checks / 10 min per clinic user is the only brake. Real policy numbers are much longer, but consider a per-member limit and alerts.
4. **Lock-out trade-offs.** After 5 failures an account locks for 10 min (anyone who knows a username can lock it) and the message reveals the username exists. Kept for usability; change if your policy differs.
5. **Khmer text added in this pass** (35 new messages) was written by me and should be reviewed by a native speaker.
6. **No UI to manage officer accounts** (create via `flask create-officer`; no officer self-service password recovery — an administrator must reset it in the database).
7. **Not tested:** real SMTP, a production WSGI server under load, Windows/macOS, browsers other than Chromium, screen readers. SQLite suits one office with moderate concurrency, not many simultaneous writers.
8. **Member data is simulated** (fictional); all lookups go through `pccms/members.py` for replacement.
9. The browser checks were run with a throw-away script; they are not part of the shipped `pytest` suite.
