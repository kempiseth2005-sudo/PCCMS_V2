# User guide

Open the system in a browser (`http://127.0.0.1:5000` when run on your own computer) and sign in. Use the **Language** switch (English / ខ្មែរ) and **Light / Dark** at the top of every page. Screenshots are in `docs/screenshots/`.

New accounts must choose a new password at the first login (at least 8 characters with an upper-case letter, a lower-case letter and a digit). After 5 wrong passwords the account is locked for 10 minutes. **Forgot password** sends a request to the Claims Officer, who approves it; you then choose a new password on the status page.

## 1. How a claim travels

| Step | Status | Who | Screen |
|---|---|---|---|
| 1 | **Pending** | Clinic | Tracking → New Record, saved |
| 2 | **Send** | Clinic | Document to Insurance → Add → Generate slip, send the hard documents |
| 3 | **Received** | Officer | Patient Information → Add → *Received hard documents* |
| 4a | **Reject** | Officer | Reason required. The clinic edits and resubmits → back to Pending (same claim number) |
| 4b | **Bring To Acc** | Officer | After the payable amount is confirmed (see deduction) |
| 5 | **Settle** | Finance | To settle → Add → date, method, reference → Settle |
| 6 | **Bring from finance** | Officer | Payment done |
| 7 | **Paid** | Clinic | Payment from Insurance → Add → confirm receipt |

![Officer Patient Information with the Added records list](screenshots/02_officer_patients_add_list.png)

**Add buttons.** On every list press **Add** on a record (or **Add all**), check the *Added records* list (you can **Remove** a record), then press the action button. The action applies to all listed records or to none; if one of them is no longer in the right status, nothing changes and you see a message.

## 2. Panel Clinic (Clinic Admin)

* **Tracking** — type the insured name (policy holder) and/or the patient (beneficiary), at least 2 letters, **Search**. Every matching policy is listed with number, type, insured, patient, sex, birthday and period. Compare the row with the patient's card and press **New Record** on the matching, active policy. Expired or suspended policies cannot start a record. A card check is valid for one record, within one hour.
* **New Record form** — the patient, birthday, policy and company come from the main database and cannot be edited. Enter diagnosis, claim type, contact number, admit and discharge dates (the admit date must be inside the policy period), the billed amount, a remark, and upload documents (PDF, PNG, JPG, WEBP, DOCX, XLSX; up to 15 files, 10 MB each). An identical record of the same patient is refused as a duplicate.
* **Patient Information** — all your records with filters; open one to see its details, documents and status history. A record can be edited and its files removed only while it is **Pending** or **Rejected**.
* **Document to Insurance** — Add the Pending records, then **Generate slip**: they become *Send*. Print the slip and send it with the hard documents.
* **Payment from Insurance** — shows records that finance has paid (*Bring from finance*) with the **payable** amount. Add them and confirm: they become *Paid* and a payment slip is made.
* **Transmittal History** — all slips; filter by type, dates, batch number; download CSV; print.
* **Notifications** — the bell shows when the officer marks a record Received, rejects it, proposes a deduction, asks for documents, or when payment is ready.
* **Data Analysis** — filters (period, date basis, status, claim type, name), statistics, charts, the record list and **Download Excel**.

### When the insurer deducts an amount
The claim page shows *The insurer deducted part of this claim* with billed, deduction, reason and payable amount.
* **Confirm** — you agree; the officer can continue.
* **Dispute** — write why you disagree (required). The officer can change or cancel the deduction.

![Clinic view of a deduction](screenshots/09_claim_detail_deduction_clinic.png)

### When the insurer asks for documents
The claim page shows the request and an upload box. Add the files (and an optional note); the request closes and the officer is notified.

### When a claim is rejected
Open the claim, read the reason, press **Edit**, correct it and save: the claim goes back to **Pending** with the same number, and the rejection stays in its history.

## 3. Claims Officer

* **Dashboard** — amounts and counts by status, monthly figures, claim type, clinics.
* **Panel Clinics** — create a clinic (the clinic login is created with it and its first password is shown once), edit, switch on / off.
* **Patient Information** — records of all clinics: filters, print, CSV, download documents (single file or ZIP). Select records with **Add**, then press the action:
  * *Received hard documents* (Send → Received)
  * *Bring To Acc* (Received → Bring To Acc) — blocked while a document request is open or a deduction waits for the clinic
  * *Reject* (Received → Reject) with a reason
  * *Bring from finance* (Settle → Bring from finance)
* **Claim page** (click the claim number) while the claim is *Received*:
  * **Confirm payment / deduction** — enter the payable amount (lower than the billed amount) and the reason; the clinic is notified. Cancel it to pay the full amount.
  * **Request documents** — write what is needed; the clinic is notified.
* **Notifications** — new records, documents sent, payment received, resubmitted claims, deduction answers, added documents, password-reset requests (approve / reject).
* **Audit Trail** — who did what and when.

![Claim page for the officer](screenshots/03_claim_detail_deduction_officer.png)

## 4. Finance / Account

* **To settle** — claims the officer brought to Accounts, with the clinic's bank account and the amount to pay. **Add** the claims paid together (for example one cheque or one transfer for several claims), enter the **settle date**, the **payment method** (Cheque, E-payment ABA Bank USD, Bank transfer USD, Cash) and the **cheque number / transaction reference**, then **Settle**. All listed claims become *Settle* with the same date, method and reference.
* **Settled** — payments already recorded; filter by clinic, method, date; **Export CSV**.
* Finance never sees diagnosis or patient documents, and cannot open the claim page.

![Finance: To settle](screenshots/05_finance_to_settle.png)

## 5. System Admin

* **Users** — filter by role / status; **Add user** (Claims Officer, Finance, Clinic Admin for an existing clinic, or another System Admin); edit username and e-mail; switch on / off; **reset password** (a temporary password is shown once and must be changed at the next login). You cannot switch off or reset yourself, and the last active admin cannot be switched off.
* **Audit Trail** — all actions of all users.
* The Admin cannot open claims or patient data.
* The first Admin is created in the terminal with `flask create-admin`. Clinics are created by the Claims Officer, so create the officer first, then the clinics.

## 6. Quick answers

| Question | Answer |
|---|---|
| I cannot find a patient in Tracking | Type at least 2 letters of the insured's or the patient's name exactly as on the card; try the other field |
| New Record says the card check expired | Search again and press New Record; a check lasts one hour and works once |
| I cannot edit a record | Only *Pending* and *Rejected* records can be edited |
| The officer cannot Bring To Acc | A deduction is waiting for your Confirm / Dispute, or a document request is still open |
| Finance sees no claims | The officer has not brought any claim to Accounts yet (status *Bring To Acc*) |
| A mail was not received | Without SMTP settings nothing is sent; check the `outbox` table status and the `PCCMS_SMTP_*` variables in the README |
