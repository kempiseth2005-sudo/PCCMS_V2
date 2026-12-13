# Database

Two SQLite files live in the instance folder (`PCCMS_INSTANCE`, default `./instance`):

* `pccms.sqlite3` — the application database described here (`database/schema.sql`, identical to `pccms/schema.sql`).
* `main_insurance.sqlite3` — the **simulated** main insurance database (`database/main_insurance_schema.sql`, data in `database/main_insurance_data.sql`). PCCMS reads it only through `pccms/members.py`.

Diagrams: `docs/erd/PCCMS_ERD_A4_landscape.pdf` (page 1 conceptual ERD, page 2 physical ERD with every column).
Foreign keys are enforced (`PRAGMA foreign_keys = ON`); the database runs in WAL mode.

## Tables of `pccms.sqlite3`

| Table | Purpose | Key columns |
|---|---|---|
| `clinics` | Panel clinics | `clinic_code` (PC-0001…), `clinic_name`, `license_no`, `tin`, contact, `bank_name`, `bank_account_name`, `bank_account_number`, `status` (active / inactive) |
| `users` | All logins | `username`, `email`, `password_hash`, `role` (`clinic_admin`, `claims_officer`, `finance`, `system_admin`), `clinic_id` (only for clinic admins), `force_password_change`, `is_active`, `failed_attempts`, `locked_until` |
| `card_verifications` | One row per card check or Tracking → New Record | `clinic_id`, `user_id`, main-database ids (`insured_id`, `member_id`, `policy_id`), `policy_entered`, `result` (valid / expired / not_active / card_mismatch / not_found), `checked_at` |
| `claims` | The claim (called a "record" in the screens) | `claim_no` (`NTC-YYYY-NNNNNN`), `clinic_id`, patient / insured snapshot, `diagnosis`, `claim_type`, `admit_date`, `discharge_date`, `amount_cents` (billed), `status`, `card_verification_id`; deduction: `payable_cents`, `deduct_reason`, `deduct_status`, `deduct_note`; payment: `pay_date` (settle date), `pay_method`, `pay_ref`, `pay_amount_cents`, `settled_by`; `reject_reason`, `reviewed_by`, `received_at` |
| `doc_requests` | The officer's requests for more documents | `claim_id`, `message`, `requested_by`, `fulfilled_at`, `fulfilled_by`, `reply_note` (open request = `fulfilled_at IS NULL`) |
| `claim_files` | Uploaded documents | `claim_id`, `original_name`, `stored_name` (random), `size_bytes` |
| `transmittal_batches` | One slip per batch | `batch_no`, `clinic_id`, `batch_type` (`document_submission` Pending→Send, `payment_settlement` BringFromFinance→Paid), `claim_count`, `total_cents`, `signed_by` |
| `batch_claims` | The claims on a slip (snapshot of the amount for reprinting) | `batch_id`, `claim_id`, `amount_cents` |
| `claim_trackings` | Status history of a claim | `claim_id`, `status`, `action_date`, `action_by_user_id`, `transmittal_batch_id`, `note` |
| `notifications` | Messages for the officer (new record, documents sent, payment received, resubmitted, deduction answers, documents added) | `clinic_id`, `type`, `message`, `ref_type`, `ref_id`, `is_read` |
| `clinic_notifications` | Messages for a clinic (Received, Reject, deduction, document request, payment ready) | `clinic_id`, `type`, `claim_id`, `message`, `is_read` |
| `password_requests` | Approval-based password reset | `user_id`, `token`, `status` (pending / approved / rejected / used), `decided_by` |
| `audit_log` | Who did what | `user_id`, `action`, `entity`, `entity_id`, `detail`, `ip`, `created_at` |
| `settings` | Key / value texts | `key`, `value` |
| `outbox` | Every e-mail the system wrote | `to_email`, `subject`, `body`, `status` (saved / queued / sent / failed), `error`, `sent_at` |

### Relationships (summary)

* `clinics` 1—N `users`, `claims`, `card_verifications`, `transmittal_batches`, `notifications`, `clinic_notifications`
* `claims` 1—N `claim_files`, `claim_trackings`, `doc_requests`; `claims` N—M `transmittal_batches` through `batch_claims`; `claims` N—1 `card_verifications` (optional)
* `users` 1—N `audit_log`, `password_requests`, and are referenced as creator / reviewer / settler by claims, trackings, batches and requests

### Constraints worth knowing

* `claims.status` and `claim_trackings.status` are limited by a CHECK to the eight statuses (`Pending, Send, Received, Reject, BringToAcc, Settle, BringFromFinance, Paid`); `users.role` to the four roles. Older databases are rebuilt automatically by `flask init-db` (`db._rebuild_status_list`, `_rebuild_check`).
* Unique constraints: clinic code, username, `claim_no`, `batch_no`, stored file name, reset token, clinic name / licence / TIN (case-insensitive), clinic-admin e-mail, and **one claim per card verification**. Identical records of one patient (same admit date, claim type, diagnosis and amount) are refused by the application before the insert.
* Money columns end in `_cents` and hold integers.

## Legacy columns and endpoints (kept on purpose)

* `claims.reg_policy_id`, `reg_policy_no`, `reg_policy_type`, `reg_notified_on`, `reg_amount_cents`, `company_claim_no`, `company_claim_at`, `company_claim_by` belong to the former "officer registers a claim number in the main system" feature (removed in v9). Nothing writes them any more; they stay so old databases and the registration methods of the main-database gateway keep working.
* `/clinic/verify-card` (POST) and `/clinic/lookup/insureds/<id>`, `/clinic/lookup/beneficiaries/<id>` (GET) are JSON endpoints of the earlier Tracking screen. The current Tracking page uses `/clinic/lookup/insureds?q=` and `POST /clinic/tracking/new`. The old endpoints are still protected and tested; remove them together with their tests if they are not needed.

## Backup and reset

* Backup: copy the whole `instance/` folder while the app is stopped, or `sqlite3 pccms.sqlite3 ".backup copy.db"`.
* Start again from nothing: stop the app, delete `instance/`, then `flask init-db` (and `flask create-admin`).
