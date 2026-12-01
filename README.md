<div align="center">

<br/>

```text
   █████╗ ██╗  ██╗██████╗ ██╗████████╗██╗    ██████╗  █████╗ ████████╗██╗  ██╗██╗      █████╗ ██████╗ 
  ██╔══██╗██║ ██╔╝██╔══██╗██║╚══██╔══╝██║    ██╔══██╗██╔══██╗╚══██╔══╝██║  ██║██║     ██╔══██╗██╔══██╗
  ███████║█████╔╝ ██████╔╝██║   ██║   ██║    ██████╔╝███████║   ██║   ███████║██║     ███████║██████╔╝
  ██╔══██║██╔═██╗ ██╔══██╗██║   ██║   ██║    ██╔═══╝ ██╔══██║   ██║   ██╔══██║██║     ██╔══██║██╔══██╗
  ██║  ██║██║  ██╗██║  ██║██║   ██║   ██║    ██║     ██║  ██║   ██║   ██║  ██║███████╗██║  ██║██████╔╝
  ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝╚═╝   ╚═╝   ╚═╝    ╚═╝     ╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝╚═════╝ 
```

### **Obsidian Dark (`#030407`) · Volt Accent (`#D4FF24`) · Electric Cobalt (`#1558C9`) · Clinical Light Parity**

**Akriti Diagnostics Center — PathLab OS** is a production-hardened, full-stack Diagnostic Laboratory Management System engineered for high-throughput clinical intake (10M+ scale keyset & RLS architecture), merchant-hosted **Cashfree Dynamic UPI QR** checkout, structured diagnostic PDF reporting, GST corporate bulk billing, zero-knowledge **AES-256-GCM** document vaulting, isolated **WhatsApp Baileys** automation, and a globally rate-limited **AI Clinical Copilot**.

![FastAPI](https://img.shields.io/badge/API-FastAPI%20%2B%20SQLAlchemy%202.0-1558C9?style=for-the-badge&labelColor=0B0E17)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL%2016%20%2B%20RLS-60A5FA?style=for-the-badge&labelColor=0B0E17)
![Redis](https://img.shields.io/badge/Limiter-Redis%207%20Lua%20100%2F60s-EF4444?style=for-the-badge&labelColor=0B0E17)
![Cashfree](https://img.shields.io/badge/Payments-Cashfree%20v3%20upiQr-10B981?style=for-the-badge&labelColor=0B0E17)
![Vault](https://img.shields.io/badge/Vault-Zero--Knowledge%20AES--256--GCM-D4FF24?style=for-the-badge&labelColor=0B0E17)
![Theme](https://img.shields.io/badge/UI-Obsidian%20Dark%20%23030407-0B0E17?style=for-the-badge&labelColor=0B0E17)

[Design System](#-visual-design-system--spa-architecture) · [Core Modules](#-complete-feature-encyclopedia) · [Cashfree UPI](#-cashfree-gateway--webhook-setup) · [Architecture](#-repository-structure) · [Quick Start](#-quick-start--database-migrations) · [Health Checks](#-production-health--syntax-checks)

</div>

---

## 🎨 Visual Design System & SPA Architecture

Every Admin and Staff workspace shares a unified token-driven design system ([`tokens.css`](frontend/assets/css/tokens.css), [`components.css`](frontend/assets/css/components.css), [`layout.css`](frontend/assets/css/layout.css), [`theme.js`](frontend/assets/js/theme.js), [`shell.js`](frontend/assets/js/shell.js)):

| Design Token | Obsidian Dark (`[data-theme="dark"]`) | Clinical Light (`:root:not([data-theme="dark"])`) | Surface Role |
|---|---|---|---|
| **Canvas Background** | `#030407` | `#FFFFFF` | Zero-flash viewport canvas & transition-safe background |
| **Card / Panel Surface** | `#0B0E17` | `#ECEEF2` | Telemetry cards, forms, modals, copilot drawer, vault cards |
| **Elevated / Input** | `#111624` / `#06080E` | `#E3E6EC` / `#FFFFFF` | Inputs, dropzones, table headers (`#0F1422`), hover states |
| **Hairline Borders** | `#1C2438` | `#C0C0C0` | Crisp structural dividers, badges, QR frames |
| **Primary Accent** | `#D4FF24` (Volt) / `#60A5FA` (Cobalt) | `#1558C9` (Electric Cobalt) | Primary actions, active filters, focus rings, key badges |
| **Semantic Status** | `#10B981` · `#F59E0B` · `#EF4444` · `#38BDF8` | `#059669` · `#D97706` · `#DC2626` · `#1558C9` | Paid/Success, Pending, Cancelled (`.badge-danger-solid`), Info |
| **Typography** | `Plus Jakarta Sans` · `Inter` · `IBM Plex Mono` | `Plus Jakarta Sans` · `Inter` · `IBM Plex Mono` | Display headers, clinical UI copy, `tabular-nums` currency/IDs |

### Reactive Live-Update & PWA Shell
- **Zero-Refresh Live Data Sync:** [`api-client.js`](frontend/assets/js/api-client.js) invalidates domain-prefixed response caches on every mutation (`POST`/`PUT`/`PATCH`/`DELETE`) and dispatches `akriti:data-mutated`, while [`table.js`](frontend/assets/js/table.js) automatically queues and re-fetches active tables and panels without `F5`.
- **Responsive Modals, Tables & Notifications:** Shared [`modal.js`](frontend/assets/js/modal.js) (`Modal.confirm`, `720p`-safe & Android-safe scrollable bodies, `Esc`/backdrop dismiss), [`toast.js`](frontend/assets/js/toast.js), [`skeleton.css`](frontend/assets/css/skeleton.css) loading placeholders, and Android/mobile responsive layout tuning ([`layout.css`](frontend/assets/css/layout.css), [`components.css`](frontend/assets/css/components.css)) while preserving every data table as a native `<table>`.
- **Installable PWA:** [`manifest.json`](frontend/manifest.json), [`service-worker.js`](frontend/service-worker.js) (`akriti-v20` cache lifecycle), and [`offline.html`](frontend/offline.html) fallback.

---

## 🧩 Complete Feature Encyclopedia

### 1. Patient Registration & Cashfree Dynamic UPI QR
> **Pages:** [`admin/add-patient.html`](frontend/admin/add-patient.html) · [`staff/add-patient.html`](frontend/staff/add-patient.html) · **Scripts:** [`patient-form.js`](frontend/assets/js/patient-form.js) · [`cashfree-due-collector.js`](frontend/assets/js/cashfree-due-collector.js)

- **3-Step Clinical Intake Wizard:**
  1. **Patient Details & Returning Lookup:** Full name, age/gender, 10-digit mobile with returning-patient auto-lookup, **5-hour duplicate-patient & same-test detection window** (staff/admin override supported with audit-logged reason inside 5 hours; clean registration after 5 hours), optional HMAC-hashed Aadhaar (`AADHAAR_PEPPER` domain-separated), address, and referring doctor assignment.
  2. **Test Selection & Live Billing:** Alphabetical diagnostic test search & multi-select, live subtotal calculation, discount support, and **20% minimum upfront payment enforcement** with real-time due balance preview.
  3. **Payment Mode & Finalization:** Seamless **Cash** or **Cashfree UPI QR** settlement without leaving the Patient Add screen.
- **Official Cashfree Merchant-Hosted `upiQr` (`https://sdk.cashfree.com/js/v3/cashfree.js`):**
  - Renders Cashfree's real `upiQr` component via Web Elements SDK (`redirect: "if_required"`) — zero external checkout redirects, popups, or simulated `upi://pay` strings.
  - **Idempotent Draft Locking (`UPI ↔ Cash ↔ UPI`):** Persistent `akriti_patient_draft_id` paired with PostgreSQL advisory locks and partial unique indexes (`uq_payment_attempts_active_draft`, `uq_payment_attempts_success_draft`) guarantees toggling modes, double-clicking, or refreshing the page reuses the exact active Cashfree order instead of creating duplicate orders.
  - **Amount-Change Order Supersession:** Modifying selected tests, discount, or payable amount safely cancels the superseded unpaid Cashfree order and provisions a fresh QR for the server-recalculated amount.
  - **Double-Collection & Late-Payment Guard:** Blocks accidental Cash finalization when a UPI QR is active or already paid (`ACTIVE_UPI_PENDING` / `UPI_ALREADY_PAID`), and flags any secondary real payment (`overpayment_flag=True`) for admin reconciliation rather than discarding funds.
- **Offline Intake Queue & Atomic Failed-Registration Recovery:**
  - [`offline-queue.js`](frontend/assets/js/offline-queue.js) queues Cash/offline drafts locally when disconnected (`offline_patient_router.py`) and syncs automatically on reconnect.
  - Lease-fenced atomic `SYNCING` claims (`claim_token` + `lease_expires_at`, stale-sync recovery on startup) prevent duplicate retries across workers, with dedicated recovery queues on [`admin/failed-patients.html`](frontend/admin/failed-patients.html) and [`staff/failed-patients.html`](frontend/staff/failed-patients.html).

---

### 2. High-Scale Patient Directory, Dues Collection & Report Pipeline
> **Pages:** [`admin/patients.html`](frontend/admin/patients.html) · [`staff/patients.html`](frontend/staff/patients.html) · **Routers:** [`patient_router.py`](backend/app/routers/patient_router.py) · [`report_router.py`](backend/app/routers/report_router.py)

- **50M-Row Scale Query Engine:**
  - Keyset `(created_at, id)` cursor pagination (`e6f7a8b9c0d1` covering `INCLUDE` indexes) + `text_pattern_ops` SARGable prefix search on `PAT...` IDs, mobile prefixes, and `lower(name)`.
  - **16-Shard Trigger-Maintained KPI Summary (`patient_global_summary`):** PostgreSQL `SECURITY DEFINER` triggers (`f7a8b9c0d1e2`) maintain O(1) total patients, pending reports, and outstanding dues without full-table `COUNT(*)`.
  - **Role-Based View Scopes:** Staff with `view_scope=own` see only their registered patients; `view_scope=all` and Admins see center-wide records (enforced at both API and PostgreSQL RLS layers).
- **Pending Dues Collection & Report Release Gate (`cashfree-due-collector.js`):**
  - Patients with unpaid balances trigger the **Pending Dues Collection** modal before report upload/download/release.
  - Staff/Admin can settle the exact outstanding balance via **Cashfree Dynamic `upiQr`** (`POST /api/payments/patient-due/{patient_id}/order`) or **Cash** (`POST /api/payments/patient-due/{patient_id}/settle`), or record an audit-logged **Release Without Payment** override (`POST /api/payments/patient-due/{patient_id}/release-without-payment`).
- **Structured Clinical Entry, PDF Generation & Malware Defense:**
  - Parameter-wise diagnostic result entry (`POST /api/v1/reports/{patient_id}/entry`), per-test file attachments (`test-attachment/{test_id}`), and automated diagnostic report PDFs ([`pdf_generator.py`](backend/app/services/pdf_generator.py), [`structured_report_pdf.py`](backend/app/services/structured_report_pdf.py)) with embedded authenticity QR verification (`GET /api/v1/reports/verify/{report_id}`).
  - **Upload Security Gate ([`upload_security.py`](backend/app/core/upload_security.py)):** Magic-byte validation, path-traversal sanitization, compressed PDF `/FlateDecode` JavaScript/Launch/URI inspection via **PyMuPDF (`fitz`)** & **`pikepdf`**, optional fail-closed **ClamAV** `INSTREAM` scanning (`CLAMAV_REQUIRED_IN_PROD=true`), and S3 (`joy.services`) or local storage with compensating rollback.
  - **Full vs. Partial Patient Refunds:** Full refund initiation/completion automatically cancels the patient record (`is_cancelled=True`, blocking result entry, report download, and WhatsApp dispatch with high-contrast `.badge-danger-solid` badges), while partial refunds retain active status with explicit **Partial Refund** badges and recorded reasons across Patient Overview and Track Payments (automatically restored on failed refunds).

---

### 3. Track Payments, Cashfree Refunds & Financial Analytics
> **Pages:** [`admin/payments.html`](frontend/admin/payments.html) · [`admin/revenue.html`](frontend/admin/revenue.html) · [`admin/expenses.html`](frontend/admin/expenses.html) · [`admin/dashboard.html`](frontend/admin/dashboard.html)

- **Unified Cashfree Transactions Workbench (`admin/payments.html`):**
  - Separate tabs for **Patient UPI Orders** and **Corporate Payment Links** with Obsidian Dark & Clinical Light token parity, plus status filters (`CREATED`, `PENDING`, `SUCCESS`, `REFUND_PENDING`, `REFUNDED`, `FAILED`, `EXPIRED`, `CANCELLED`).
  - One-click **Bulk Sync Pending** (`sync-pending`), individual **Reconcile** / **Cancel**, and bounded **CSV Export**.
  - **Full & Partial Cashfree Refunds:** Scrollable refund modal (`POST /api/payments/{payment_id}/refund`) with quick-select reasons, per-attempt refund idempotency keys (safe retries without stale-key collisions), automatic full/partial refund accounting, failed-refund balance restoration, webhook-driven `REFUND_PENDING -> REFUNDED` completion, **autonomous scheduled orphan auto-refund sweep** (`ORPHAN_PAYMENT_AUTO_REFUND_HOURS=36`, cluster-wide Redis mutex), and automated patient WhatsApp + admin email alerts on auto-refund initiation/success/failure.
- **Revenue, Expenses & Admin Dashboard:**
  - Exact `Numeric` / `Decimal` (`ROUND_HALF_UP`) accounting — zero floating-point drift.
  - Cash vs UPI payment split charts, daily revenue & expense trend charts, expense categorization CRUD (`admin/expenses.html`), and 15-day bounded financial CSV exports.

---

### 4. Corporate & Government Bulk Billing
> **Page:** [`admin/corporate-billing.html`](frontend/admin/corporate-billing.html) · **Router:** [`corporate_billing_router.py`](backend/app/routers/corporate_billing_router.py)

- **Organizations & Camp Work Orders:** Maintain corporate/government clients (encrypted sensitive company fields via `c4d5e6f7a8b9`), PIN-code auto-lookup (`/pincode/{pincode}`), and health-camp work orders.
- **Full Invoice Lifecycle (`Draft -> Issued -> Cancelled` + `Duplicate`):**
  - Save editable Drafts (`POST /invoices/draft`, `PUT /invoices/{id}/draft`), issue immutable sequential tax invoices (`ADC/CB/{FY}/{SEQ}`), calculate **CGST / SGST / IGST**, and generate branded PDF invoices ([`corporate_pdf_service.py`](backend/app/services/corporate_pdf_service.py)).
- **Cashfree Payment Links & Automated Email Notifications:**
  - Generate **Cashfree Corporate Payment Links** (`POST /invoices/{id}/payment-link`, `h9d0e1f2a3b4`) without `return_url` redirect — clients stay on Cashfree's own payment-success experience while Cashfree webhooks (`PAYMENT_LINK_EVENT`) and manual/periodic reconciliation settle invoices automatically.
  - **Automatic Corporate Emails ([`corporate_email_service.py`](backend/app/services/corporate_email_service.py)):** Brevo dispatch with official PDF invoice attachment on invoice send and payment success, plus dedicated branded **Refund Initiated**, **Refund Completed** (with UTR/ARN), and **Refund Failed** emails with delivery logs & retry (`POST /email-logs/{log_id}/retry`).
  - **Full vs. Partial Corporate Refunds:** Full refunds automatically cancel the corporate invoice (`status="cancelled"`, `cancellation_reason`, `outstanding_amount=0.00`), whereas partial refunds keep the invoice open (`partially_paid`) with clear **Partial Refund** indicators and reasons across Corporate Billing, Invoice Preview, generated PDFs, and Track Payments (`admin/payments.html`). Failed refunds automatically restore pre-refund invoice status and amounts.

---

### 5. Admin Zero-Knowledge Private Vault
> **Page:** [`admin/vault.html`](frontend/admin/vault.html) · **Crypto:** [`vault-crypto.js`](frontend/assets/js/vault-crypto.js) · **Router:** [`vault_router.py`](backend/app/routers/vault_router.py)

- **True Client-Side Zero-Knowledge Cryptography:**
  - Keys are derived strictly inside the browser via **Web Crypto API** (**PBKDF2-HMAC-SHA256**, `100,000` iterations) into a non-extractable **AES-256-GCM** `CryptoKey` after verifying the admin's account password (`POST /api/v1/admin/vault/verify-unlock`). The server stores only ciphertext + IV metadata (`admin_vault_items`).
- **Vault Security Gate & Workspace:**
  - Passphrase reveal toggle, live **Caps Lock** warning, inline unlock error banner, and instant **Lock Vault** wipe (`#lock-vault-btn`).
  - **4-Card Telemetry Strip:** Total Items, Encrypted Documents, Encrypted Notes, and Storage Used.
  - **Discovery & Views:** Category chips with live item counts (`All`, `Documents`, `Private Notes`, `Financial`, `Legal`), `All / Docs / Notes` segmented filter, `Newest / Title / Largest` sorting, `Grid / List` toggle, and instant search across locally decrypted titles and note bodies.
- **Encrypted Notes & 15 MB Document Storage:**
  - **Notes:** One-click template pills (NABL, Bank/UPI, Server Secrets, Vendor Agreement), live character count, quick-copy button, and in-viewer **Edit**.
  - **Documents:** Drag-and-drop upload (`#vault-dropzone`) with client-side encryption progress bar, **CSP-safe In-App Decrypted Preview** (images via `blob:` `<img>`, text via escaped `<pre>`, PDFs via safe new-tab `blob:` link), decrypted file download, and permanent cryptographic erase (`Modal.confirm`).

---

### 6. Test Catalog, Referring Doctors & Staff Governance
> **Pages:** [`admin/tests.html`](frontend/admin/tests.html) · [`staff/tests.html`](frontend/staff/tests.html) · [`admin/doctors.html`](frontend/admin/doctors.html) · [`admin/staff.html`](frontend/admin/staff.html)

- **Test Catalog & Parameters:** Manage lab tests, pricing, price history, categories, active/inactive flags, and structured reference-range parameter schemas.
- **Referring Doctors:** Directory of doctors/clinics with configurable commission percentages (`commission_pct`).
- **Staff & Admin Governance:** Create/update staff (`STAFF26...`) and multi-admin accounts, assign `own` vs `all` `view_scope`, enforce canonical email uniqueness, lock/unlock accounts, and trigger OTP/password resets.

---

### 7. Isolated WhatsApp Automation Microservice
> **Page:** [`admin/settings.html`](frontend/admin/settings.html) · **Service:** [`WHATSAPP/service`](WHATSAPP/service) · **Router:** [`whatsapp_router.py`](backend/app/routers/whatsapp_router.py)

- **Node.js 20 + Baileys Multi-Device Container (`akriti_whatsapp_service`, port `8005`):**
  - Strictly isolated internal microservice authenticated with timing-safe `WHATSAPP_SERVICE_TOKEN` Bearer verification (`crypto.timingSafeEqual`) and hardened Signal session (`Bad MAC`) recovery handling.
  - Admin Settings QR pairing, live connection status (`GET /api/v1/whatsapp/status`), disconnect, and test-message verification.
  - Automated transactional messages for patient registration confirmation, OTP login/reset, Cashfree & automatic orphan-refund updates, and **1-click Diagnostic PDF Report delivery**.

---

### 8. Global Rate-Limited AI Clinical Copilot
> **Limiter:** [`ai_limiter.py`](backend/app/core/ai_limiter.py) · **Router:** [`copilot_router.py`](backend/app/routers/copilot_router.py) · **UI:** [`copilot.js`](frontend/assets/js/copilot.js)

- **Strict Global Sliding-Window Admission (`100 req / 60s`):**
  - Atomic Redis Lua scripts driven by Redis server `TIME` enforce a **hard ceiling of 100 AI requests per rolling 60 seconds** across all staff, admins, and workers.
  - **Managed FIFO Queue & Fail-Closed Design:** Queues bursts (`AI_MAX_QUEUE_SIZE=500`) with idempotency dedupe, user cancellation (`/chat/{request_id}/cancel`), dead-worker eviction, provider concurrency cap (`AI_PROVIDER_MAX_INFLIGHT=12`), circuit breaker, and strict HTTP `503` fail-closed rejection if Redis is unavailable.
- **Multi-Provider LLM & Clinical RAG:**
  - Automatic failover across **Groq** (`qwen/qwen3.8-27b`), **NVIDIA** (`nemotron-3.5-lightning-30b-a3b`), and **OpenAI**, grounded by [`copilot_retriever.py`](backend/app/services/copilot_retriever.py) with persistent conversation history and real-time `/copilot/metrics`.

---

### 9. Enterprise Security, PostgreSQL RLS & Audit Observability
> **Pages:** [`admin/sessions.html`](frontend/admin/sessions.html) · [`admin/audit-log.html`](frontend/admin/audit-log.html) · [`profile.html`](frontend/profile.html) · [`index.html`](frontend/index.html)

- **Authentication & Session Hygiene:**
  - `HttpOnly`, `SameSite` JWT `access_token` & `refresh_token` cookies + double-submit `X-CSRF-Token` validation, **Argon2id** hashing with `PASSWORD_PEPPER`, HMAC-bound single-use OTPs, refresh-token replay detection, active session revocation (`admin/sessions.html`), and optional Google reCAPTCHA v3.
  - Per-IP SlowAPI rate limiting with `TRUSTED_PROXY_CIDRS` resolution (prevents global account lockout DoS).
- **PostgreSQL Row-Level Security (RLS) & High-Scale Indexing:**
  - Non-permissive RLS policies (`d5e6f7a8b9c0`, `j1f2a3b4c5d6`) across clinical, billing, payment, and summary tables bound per transaction via `app.current_user_id`, `app.current_role`, `app.current_view_scope`, and `app_is_trusted_backend()`.
  - Tuned for 10M+ patient datasets with keyset cursor pagination, covering prefix indexes, partial refund/lease indexes (`l3b4c5d6e7f8`, `m4c5d6e7f8a9`), and fail-closed Redis distributed locks (`akriti:pay_reconciler:*`).
- **Tamper-Evident Audit Outbox & Durable Workers:**
  - Transactional `audit_outbox` + hash-chained `audit_logs` (`admin/audit-log.html`), lease-fenced `SKIP LOCKED` [`background_jobs.py`](backend/app/services/background_jobs.py) (`claim_token` + `lease_expires_at` + stale job recovery), per-request CSP nonces ([`main.py`](backend/app/main.py)), automatic secret/PII log redaction ([`log_filter.py`](backend/app/core/log_filter.py)), normalized JSON errors with `request_id`, and `/api/v1/security/ops-metrics`.

---

## 🗂 Repository Structure

```text
anti pathlab/
├── alembic/versions/                              # 19 forward-only schema, RLS, index, lease & Cashfree migrations
│   ├── 6742aa9f0232_initial_migration.py          # Base clinical, staff, test & report tables
│   ├── 5ce8dc2ce415_add_trigram_indexes.py        # pg_trgm fuzzy patient search indexes
│   ├── 7a8b9c0d1e2f_offline_sync_and_security_hardening.py
│   ├── 8b9c0d1e2f3a_supabase_security_and_index_hardening.py
│   ├── 9c0d1e2f3a4b_admin_important_documents_vault.py
│   ├── a2b3c4d5e6f7_enterprise_database_hardening_and_indexes.py
│   ├── b3c4d5e6f7a8_corporate_and_government_bulk_billing.py
│   ├── c4d5e6f7a8b9_widen_encrypted_corporate_company_columns.py
│   ├── d5e6f7a8b9c0_enterprise_security_outbox_counters_rls.py
│   ├── e6f7a8b9c0d1_scale_50m_covering_prefix_indexes.py
│   ├── f7a8b9c0d1e2_patient_global_summary_sharded_trigger.py
│   ├── a8b9c0d1e2f3_cashfree_upi_payments.py
│   ├── g8c9d0e1f2a3_patient_refund_and_cancelled_status.py
│   ├── h9d0e1f2a3b4_corporate_cashfree_payment_links.py
│   ├── i0e1f2a3b4c5_merge_alembic_heads.py        # Unified payment & corporate heads
│   ├── j1f2a3b4c5d6_corporate_payment_links_rls.py
│   ├── k2a3b4c5d6e7_admin_management_and_otp.py
│   ├── l3b4c5d6e7f8_refund_50m_partial_indexes.py
│   └── m4c5d6e7f8a9_worker_leases_offline_recovery_and_indexes.py  # Lease fencing, offline SYNCING leases & partial indexes (head)
├── backend/app/
│   ├── core/                                      # config, db/RLS, redis_client, ai_limiter, limiter, security, upload_security, log_filter
│   ├── middleware/                                # Normalized JSON error middleware with request_id
│   ├── models/                                    # User, Patient, Test, PaymentAttempt, PaymentWebhookEvent, AdminVaultItem, CorporateBilling, Reliability
│   ├── repositories/                              # Keyset pagination, atomic counters, audit outbox, session repo
│   ├── routers/                                   # 13 FastAPI routers (auth, patients, offline_patient, payments/webhooks, reports, tests, corporate, finance, vault, copilot, whatsapp, staff, security)
│   ├── schemas/                                   # Pydantic v2 contracts (Decimal finance, Cashfree orders/webhooks)
│   └── services/                                  # cashfree_gateway, payment_service, payment_reconciler, corporate_payment_link_service, patient_service, offline_patient_service, background_jobs, pdf/report/email/whatsapp services
├── frontend/
│   ├── admin/                                     # 15 Admin SPA pages (dashboard, add-patient, patients, payments, corporate-billing, revenue, expenses, doctors, tests, staff, vault, sessions, audit-log, failed-patients, settings)
│   ├── staff/                                     # 5 Staff scoped SPA pages (add-patient, patients, failed-patients, tests, settings)
│   ├── assets/css|js/                             # tokens.css, components.css, theme.js, shell.js, api-client.js, table.js, patient-form.js, cashfree-due-collector.js, offline-queue.js, vault-crypto.js, copilot.js
│   ├── profile.html                               # User profile & password management
│   ├── index.html                                 # Dark/Light Login, OTP & Password Reset
│   ├── manifest.json & service-worker.js          # PWA lifecycle (`akriti-v20`)
│   └── offline.html & 404.html
├── WHATSAPP/service/                              # Isolated Node.js 20 + Baileys WhatsApp microservice
├── Dockerfile                                     # Python 3.11-slim + Node 20 LTS + non-root `appuser`
├── docker-compose.yml                             # db (pgvector/pg16), redis (AOF), whatsapp, web (multi-worker ready)
├── requirements.txt                               # Complete pinned/bounded Python dependencies
├── .gitignore & .dockerignore                     # Ignores secrets, uploads/, storage/, *.enc, tests/, sessions
└── .env.example                                   # Sanitized environment template (copy to root `.env`)
```

---

## ⚙️ Environment Configuration (Root `.env`)

Copy [`.env.example`](.env.example) to `.env` in the repository root ([`config.py`](backend/app/config.py) resolves the root `.env` regardless of working directory). **Never commit `.env`, `.admin_bootstrap_token`, `storage/`, `uploads/`, or `WHATSAPP/session/`.**

| Variable Group | Key Variables | Purpose / Notes |
|---|---|---|
| **Database & Pool** | `DATABASE_URL`, `DB_PROVIDER`, `DB_POOLER_MODE`, `DB_SSL_MODE`, `DB_POOL_SIZE`, `DB_STATEMENT_TIMEOUT_MS` | PostgreSQL 16 + pooler/TLS tuning (`local` / `supabase` / `aiven` / `render`) |
| **Redis & AI Limiter** | `REDIS_URL`, `REDIS_ENABLED`, `AI_GLOBAL_LIMIT_PER_WINDOW` (`100`), `AI_GLOBAL_WINDOW_SECONDS` (`60`), `AI_MAX_QUEUE_SIZE` (`500`) | Mandatory in production; AI, rate limiters & distributed worker locks fail closed when Redis is down |
| **Crypto Peppers** | `JWT_SECRET_KEY`, `PASSWORD_PEPPER`, `AADHAAR_PEPPER` | Distinct >= 32-char high-entropy secrets enforced at startup in `ENVIRONMENT=production` |
| **Cashfree UPI QR** | `CASHFREE_ENV` (`sandbox` \| `production`), `CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET`, `CASHFREE_API_VERSION` (`2025-01-01`), `ORPHAN_PAYMENT_AUTO_REFUND_HOURS` (`36`) | Backend-only Cashfree PG v3 credentials + scheduled 36h orphan auto-refund sweep |
| **LLM Providers** | `LLM_PROVIDER`, `GROQ_API_KEY`, `NVIDIA_API_KEY`, `OPENAI_API_KEY` | Primary + automatic fallback LLM routing for Clinical Copilot |
| **WhatsApp & Mail** | `WHATSAPP_ENABLED`, `WHATSAPP_SERVICE_URL`, `WHATSAPP_SERVICE_TOKEN`, `BREVO_API_KEY`, `MAIL_FROM`, `MAIL_FROM_NAME` | Internal Baileys service auth token (>= 16 chars) + Brevo email dispatch |
| **Storage & Malware** | `STORAGE_PROVIDER` (`s3` \| `local`), `S3_*`, `CLAMAV_REQUIRED_IN_PROD`, `ENABLE_RECAPTCHA`, `TRUSTED_PROXY_CIDRS` | Report/attachment object storage & ClamAV/reCAPTCHA/proxy security gates |

> **Docker Compose Tip:** Escape any literal `$` inside `.env` values as `$$` so Docker Compose variable interpolation does not alter secrets.

---

## 💳 Cashfree Gateway & Webhook Setup

1. **Webhook Configuration (Cashfree Dashboard → Developers → Webhooks):**
   - Endpoint: `https://<your-public-domain>/api/webhooks/cashfree` (API version `2025-01-01`).
   - Events: `PAYMENT_SUCCESS_WEBHOOK`, `PAYMENT_FAILED_WEBHOOK`, `PAYMENT_USER_DROPPED_WEBHOOK`, `ORDER_EXPIRED_WEBHOOK`, `REFUND_STATUS_WEBHOOK`, `PAYMENT_LINK_EVENT`.
2. **Backend Payment Endpoints ([`payment_router.py`](backend/app/routers/payment_router.py)):**
   - `POST /api/payments/cashfree/order` — Server-calculates amount, acquires per-draft lock, reuses active unpaid `PaymentAttempt`, or supersedes changed-amount orders.
   - `GET /api/payments/draft/{registration_draft_id}/active` — Recovers pending/paid state across page refreshes and detects Cash conflicts.
   - `GET /api/payments/{payment_id}/status` · `POST /api/payments/{payment_id}/reconcile` · `POST /api/payments/{payment_id}/cancel` · `POST /api/payments/{payment_id}/refund`
   - `POST /api/payments/patient-due/{patient_id}/order|status|settle|release-without-payment` — Pending dues settlement & controlled report release.
   - `GET /api/payments/admin/transactions` · `POST /api/payments/admin/sync-pending` · `GET /api/payments/admin/export-csv` (+ `/admin/corporate/*` & `/corporate/links/*`).
   - `POST /api/webhooks/cashfree` — Raw-body HMAC-SHA256 verification (`x-webhook-timestamp` + raw JSON bytes → Base64 → `hmac.compare_digest`).
3. **Sandbox Testing:**
   - In Sandbox, simulate payments via Cashfree Dashboard, Sandbox Test VPAs (`testsuccess@gocash`, `testfailure@gocash`), or `POST https://sandbox.cashfree.com/pg/simulate`.

---

## 🚀 Quick Start & Database Migrations

```bash
# 1. Configure environment
cp .env.example .env

# 2. Start PostgreSQL (pgvector), Redis (AOF), WhatsApp Microservice & FastAPI Web App
docker compose up -d --build

# 3. Apply all schema, RLS, indexing, worker-lease & Cashfree migrations
docker compose run --rm -T web python -m alembic upgrade head
docker compose run --rm -T web python -m alembic current   # Expect: m4c5d6e7f8a9 (head)

# 4. Verify container health
curl http://localhost:8000/health
```

---

## 🔍 Production Health & Syntax Checks

```powershell
# Verify FastAPI & WhatsApp container health
curl http://localhost:8000/health
curl http://localhost:8005/health

# Verify backend Python compilation & frontend/WhatsApp JS syntax
python -m compileall -q backend main.py
Get-ChildItem -Path frontend\assets\js\*.js, WHATSAPP\service\src\*.js | ForEach-Object { node --check $_.FullName }
node --check frontend\service-worker.js
```

---

## 👨‍💻 Author & Maintainer

- **Kunal Dixit** ([@Kunal9608](https://github.com/Kunal9608)) — **Akriti Diagnostics Center**

<div align="center">
  <sub>Obsidian Dark Clinical Workbench · Zero-Knowledge Vault · PostgreSQL RLS · Server-Verified Cashfree UPI QR</sub>
</div>
