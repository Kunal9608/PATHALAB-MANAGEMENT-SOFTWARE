<div align="center">

<br/>

```text
██████╗  █████╗ ████████╗██╗  ██╗██╗      █████╗ ██████╗ 
██╔══██╗██╔══██╗╚══██╔══╝██║  ██║██║     ██╔══██╗██╔══██╗
██████╔╝███████║   ██║   ███████║██║     ███████║██████╔╝
██╔═══╝ ██╔══██║   ██║   ██╔══██║██║     ██╔══██║██╔══██╗
██║     ██║  ██║   ██║   ██║  ██║███████╗██║  ██║██████╔╝
╚═╝     ╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝╚═════╝ 
```

<h1><code>𝗠 𝗔 𝗡 𝗔 𝗚 𝗘 𝗠 𝗘 𝗡 𝗧 &nbsp; 𝗦 𝗢 𝗙 𝗧 𝗪 𝗔 𝗥 𝗘</code></h1>

<h3><code>Obsidian Dark (#030407)</code> · <code>Volt Accent (#D4FF24)</code> · <code>Electric Cobalt (#1558C9)</code> · <code>Clinical Light Parity</code></h3>

**PATHLAB MANAGEMENT SOFTWARE** is a production-hardened, full-stack Diagnostic Laboratory Management Platform engineered for high-throughput clinical operations (10k+ req/s readiness, keyset pagination, L1/L2 stampede-safe caching, and 39-table PostgreSQL RLS), merchant-hosted **Cashfree Dynamic UPI QR** checkout with **36h Orphan & Overpayment Auto-Refunds**, minimal black structured diagnostic PDF reporting, GST corporate bulk billing, zero-knowledge **AES-256-GCM** document vaulting, isolated **QR-Paired WhatsApp** automation, and a globally rate-limited **AI Clinical Copilot**.

![Status](https://img.shields.io/badge/Release-COMPLETED-10B981?style=for-the-badge&labelColor=0B0E17)
![FastAPI](https://img.shields.io/badge/API-FastAPI%20%2B%20SQLAlchemy%202.0-1558C9?style=for-the-badge&labelColor=0B0E17)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL%2016%20%2B%20Full%20RLS-60A5FA?style=for-the-badge&labelColor=0B0E17)
![Redis](https://img.shields.io/badge/Cache%20%26%20Limiter-Redis%207%20Lua%20100%2F60s-EF4444?style=for-the-badge&labelColor=0B0E17)
![Cashfree](https://img.shields.io/badge/Payments-Cashfree%20v3%20upiQr%20%2B%2036h%20Auto--Refund-10B981?style=for-the-badge&labelColor=0B0E17)
![Vault](https://img.shields.io/badge/Vault-Zero--Knowledge%20AES--256--GCM-D4FF24?style=for-the-badge&labelColor=0B0E17)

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

### Reactive Live-Update, Dynamic Branding & PWA Shell
- **Dynamic Lab Branding (`0` DB Load):** [`lab_settings.py`](backend/app/core/lab_settings.py) propagates Admin Lab Settings (Lab Name, Address, Phone, GSTIN, Report Footer) dynamically to login/terms views, headers, and structured diagnostic PDFs via stampede-free in-memory + Redis caching.
- **Zero-Refresh Live Data Sync:** [`api-client.js`](frontend/assets/js/api-client.js) invalidates domain-prefixed response caches on every mutation (`POST`/`PUT`/`PATCH`/`DELETE`) and dispatches `akriti:data-mutated`, while [`table.js`](frontend/assets/js/table.js) automatically re-fetches active tables and panels without `F5`.
- **Responsive Modals, Tables & Notifications:** Shared [`modal.js`](frontend/assets/js/modal.js) (`Modal.confirm`, `720p`-safe & mobile-safe scrollable bodies, `Esc`/backdrop dismiss), [`toast.js`](frontend/assets/js/toast.js), and [`skeleton.css`](frontend/assets/css/skeleton.css) while preserving every data table as a native `<table>`.
- **Installable PWA:** [`manifest.json`](frontend/manifest.json), [`service-worker.js`](frontend/service-worker.js), and [`offline.html`](frontend/offline.html) fallback.

---

## 🧩 Complete Feature Encyclopedia

### 1. Patient Registration & Cashfree Dynamic UPI QR
> **Pages:** [`admin/add-patient.html`](frontend/admin/add-patient.html) · [`staff/add-patient.html`](frontend/staff/add-patient.html) · **Scripts:** [`patient-form.js`](frontend/assets/js/patient-form.js) · [`cashfree-due-collector.js`](frontend/assets/js/cashfree-due-collector.js)

- **3-Step Clinical Intake Wizard:**
  1. **Patient Details & Returning Lookup:** Full name, age/gender, 10-digit mobile with returning-patient lookup, **5-hour duplicate-patient & same-test detection window** (override supported with audit-logged reason), optional HMAC-hashed Aadhaar (`AADHAAR_PEPPER`), address, and referring doctor assignment.
  2. **Test Selection & Live Billing:** Alphabetical diagnostic test search & multi-select, live subtotal calculation, discount support, and **20% minimum upfront payment enforcement**.
  3. **Payment Mode & Finalization:** Seamless **Cash** or **Cashfree UPI QR** settlement without leaving the Patient Add screen.
- **Official Cashfree Merchant-Hosted `upiQr` (`https://sdk.cashfree.com/js/v3/cashfree.js`):**
  - Renders Cashfree's real `upiQr` component via Web Elements SDK (`redirect: "if_required"`) — zero external checkout redirects or simulated QR strings.
  - **Idempotent Draft Locking (`UPI ↔ Cash ↔ UPI`):** Persistent draft IDs paired with PostgreSQL advisory locks and partial unique indexes guarantee toggling modes or refreshing reuses active orders instead of creating duplicates.
  - **Late-Scan & Overpayment Guard:** Blocks accidental Cash completion when UPI is pending/paid (`ACTIVE_UPI_PENDING` / `UPI_ALREADY_PAID`), and reconciles late payments on previously cancelled QRs as `overpayment_flag=True` rather than losing funds or overwriting settled Cash records.
- **Offline Intake Queue & Recovery:** [`offline-queue.js`](frontend/assets/js/offline-queue.js) queues offline registrations and reconciles atomically via lease-fenced `SYNCING` claims on [`admin/failed-patients.html`](frontend/admin/failed-patients.html) and [`staff/failed-patients.html`](frontend/staff/failed-patients.html).

---

### 2. High-Scale Patient Directory, Dues Collection & Minimal Black PDF Reports
> **Pages:** [`admin/patients.html`](frontend/admin/patients.html) · [`staff/patients.html`](frontend/staff/patients.html) · **Routers:** [`patient_router.py`](backend/app/routers/patient_router.py) · [`report_router.py`](backend/app/routers/report_router.py)

- **High-Throughput Query & Caching Engine:**
  - Keyset `(created_at, id)` cursor pagination (`e6f7a8b9c0d1`, `n5d6e7f8a9b0` covering/partial indexes) + `text_pattern_ops` prefix search + eliminated N+1 queries + L1/L2 stampede-protected [`scale_cache.py`](backend/app/core/scale_cache.py).
  - **16-Shard Trigger-Maintained KPI Summary (`patient_global_summary`):** PostgreSQL `SECURITY DEFINER` triggers maintain O(1) pending counts and outstanding dues.
  - **Role-Based View Scopes:** Staff `view_scope=own` vs `all` and Admin access enforced at both API and PostgreSQL RLS layers.
- **Pending Dues Collection & Report Release Gate (`cashfree-due-collector.js`):**
  - Collect exact due balances via **Cashfree Dynamic `upiQr`** (`POST /api/payments/patient-due/{patient_id}/order`) or **Cash** (`POST /api/payments/patient-due/{patient_id}/settle`), with explicit UI separation between Cash and Cashfree QR settlement and audit-logged **Release Without Payment** override.
- **Minimal Black Structured PDF Reports & Malware Defense:**
  - Crisp minimal-black clinical report typography ([`structured_report_pdf.py`](backend/app/services/structured_report_pdf.py), [`pdf_generator.py`](backend/app/services/pdf_generator.py)) keeping classic layout symmetry, dark high-contrast patient metadata, clean parameter tables without stray left borders, and verification QR codes (`GET /api/v1/reports/verify/{report_id}`).
  - **Upload Security Gate ([`upload_security.py`](backend/app/core/upload_security.py)):** Magic-byte checks, double-extension & path-traversal defense, compressed PDF script/Launch inspection via **PyMuPDF (`fitz`)** & **`pikepdf`**, optional fail-closed **ClamAV**, and S3 or local storage.

---

### 3. Track Payments, 36h Auto-Refunds (Unlinked + Overpaid) & Financial Analytics
> **Pages:** [`admin/payments.html`](frontend/admin/payments.html) · [`admin/revenue.html`](frontend/admin/revenue.html) · [`admin/expenses.html`](frontend/admin/expenses.html) · [`admin/dashboard.html`](frontend/admin/dashboard.html)

- **Unified Cashfree Transactions Workbench (`admin/payments.html`):**
  - Separate tabs for **Patient UPI Orders** and **Corporate Payment Links**, real-time **Bulk Sync Pending** (`sync-pending`), individual **Reconcile** / **Cancel**, and formula-safe **CSV Export**.
  - **36-Hour Dual Auto-Refund Engine ([`payment_service.py`](backend/app/services/payment_service.py), [`payment_reconciler.py`](backend/app/services/payment_reconciler.py)):**
    1. **Unregistered Patient Auto-Refund (`AREF_`):** Refunds verified `SUCCESS` UPI orders older than `ORPHAN_PAYMENT_AUTO_REFUND_HOURS` (`36h`) where no patient registration was completed.
    2. **Verified Overpayment Auto-Refund (`AOVP_`):** Strictly verifies duplicate/excess `overpayment_flag=True` payments after 36h (refunding only unapplied excess without deducting active settled patient balances or cancelling valid Cash/UPI patients), halting into `REQUIRES_REVIEW` after 5 gateway failures.
    - **Dual Notifications:** Dispatches patient WhatsApp `refund_update` messages and immediate Admin Brevo emails (`Auto-Refund Initiated`, `Auto-Refund Successful`, `Auto-Refund Failed`) directly to the report-upload mailbox (`MAIL_FROM`).
- **Revenue, Expenses & Admin Dashboard:** Exact `Decimal` (`ROUND_HALF_UP`) accounting, payment-mode charts, expense CRUD, and bounded exports.

---

### 4. Corporate & Government Bulk Billing
> **Page:** [`admin/corporate-billing.html`](frontend/admin/corporate-billing.html) · **Router:** [`corporate_billing_router.py`](backend/app/routers/corporate_billing_router.py)

- Organizations & camp work orders with encrypted company identifiers, draft-to-issued GST invoices (`CGST / SGST / IGST`), branded PDF generation ([`corporate_pdf_service.py`](backend/app/services/corporate_pdf_service.py)), Cashfree **Payment Links** (`PAYMENT_LINK_EVENT`), full/partial corporate refunds, and automated Brevo emails ([`corporate_email_service.py`](backend/app/services/corporate_email_service.py)).

---

### 5. Admin Zero-Knowledge Private Vault
> **Page:** [`admin/vault.html`](frontend/admin/vault.html) · **Crypto:** [`vault-crypto.js`](frontend/assets/js/vault-crypto.js) · **Router:** [`vault_router.py`](backend/app/routers/vault_router.py)

- Browser-side **Web Crypto API** (`PBKDF2-HMAC-SHA256`, `100,000` iterations) deriving non-extractable **AES-256-GCM** keys gated by fresh DB password verification (`POST /api/v1/admin/vault/verify-unlock`), storing encrypted notes and up to 15 MB encrypted documents in `admin_vault_items`.

---

### 6. Test Catalog, Referring Doctors & Staff Governance
> **Pages:** [`admin/tests.html`](frontend/admin/tests.html) · [`staff/tests.html`](frontend/staff/tests.html) · [`admin/doctors.html`](frontend/admin/doctors.html) · [`admin/staff.html`](frontend/admin/staff.html)

- Diagnostic test pricing & parameter schemas, referring doctor commission tracking, staff/admin provisioning (`own` vs `all` `view_scope`), account locks, and OTP-gated password flows.

---

### 7. Isolated QR-Paired WhatsApp Automation Microservice
> **Page:** [`admin/settings.html`](frontend/admin/settings.html) · **Service:** [`WHATSAPP/service`](WHATSAPP/service) · **Router:** [`whatsapp_router.py`](backend/app/routers/whatsapp_router.py)

- **Node.js 20 + Baileys Container (port `8005`):** Admin QR scan pairing directly from Settings, timing-safe `WHATSAPP_SERVICE_TOKEN` auth, patient registration & refund notifications, OTP flows, and **1-click Diagnostic PDF Report delivery**.

---

### 8. Global Rate-Limited AI Clinical Copilot
> **Limiter:** [`ai_limiter.py`](backend/app/core/ai_limiter.py) · **Router:** [`copilot_router.py`](backend/app/routers/copilot_router.py) · **UI:** [`copilot.js`](frontend/assets/js/copilot.js)

- Redis Lua sliding-window ceiling (`100 req / 60s`), bounded FIFO queue (`AI_MAX_QUEUE_SIZE=500`), fail-closed `503` on Redis outage, and multi-provider failover (**Groq**, **NVIDIA**, **OpenAI**) with [`copilot_retriever.py`](backend/app/services/copilot_retriever.py).

---

### 9. Enterprise Security, Complete PostgreSQL RLS & Audit Observability
> **Pages:** [`admin/sessions.html`](frontend/admin/sessions.html) · [`admin/audit-log.html`](frontend/admin/audit-log.html) · [`profile.html`](frontend/profile.html) · [`index.html`](frontend/index.html)

- **Authentication & CSRF:** `HttpOnly`, `SameSite` JWT cookies + double-submit `X-CSRF-Token`, **Argon2id + `PASSWORD_PEPPER`**, fresh-DB verification on password/vault/wipe endpoints, instant session revocation across PostgreSQL + Redis + L1 caches, and trusted-proxy rate limiting.
- **Complete 39-Table PostgreSQL RLS (`n5d6e7f8a9b0`):** Every public table enforces `ROW LEVEL SECURITY` with non-permissive backend policies bound via `app.current_user_id`, `app.current_role`, `app.current_view_scope`, and `app_is_trusted_backend()`.
- **Tamper-Evident Audit Outbox & Security Hardening:** Transactional `audit_outbox` + hash-chained `audit_logs`, lease-fenced `SKIP LOCKED` [`background_jobs.py`](backend/app/services/background_jobs.py), per-request CSP nonces ([`main.py`](backend/app/main.py)), `nosniff`/`DENY` headers, secret/PII log redaction ([`log_filter.py`](backend/app/core/log_filter.py)), and `pip-audit` verified clean dependencies.

---

## 🗂 Repository Structure

```text
pathlab-management-software/
├── alembic/versions/                              # 20 forward-only schema, RLS, scale-index, lease & Cashfree migrations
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
│   ├── m4c5d6e7f8a9_worker_leases_offline_recovery_and_indexes.py
│   └── n5d6e7f8a9b0_scale_indexes_and_complete_rls.py               # Scale indexes & complete 39-table RLS (head)
├── backend/app/
│   ├── core/                                      # config, db/RLS, redis_client, scale_cache, lab_settings, ai_limiter, limiter, security, upload_security, log_filter
│   ├── middleware/                                # Normalized JSON error middleware with request_id
│   ├── models/                                    # User, Patient, Test, PaymentAttempt, PaymentWebhookEvent, AdminVaultItem, CorporateBilling, Reliability
│   ├── repositories/                              # Keyset pagination, atomic counters, audit outbox, session repo
│   ├── routers/                                   # 13 FastAPI routers (auth, patients, offline_patient, payments/webhooks, reports, tests, corporate, finance, vault, copilot, whatsapp, staff, security)
│   ├── schemas/                                   # Pydantic v2 contracts (Decimal finance, Cashfree orders/webhooks)
│   └── services/                                  # cashfree_gateway, payment_service, payment_reconciler, corporate_payment_link_service, patient_service, offline_patient_service, background_jobs, pdf/report/email/whatsapp services
├── frontend/
│   ├── admin/                                     # 15 Admin SPA pages
│   ├── staff/                                     # 5 Staff scoped SPA pages
│   ├── assets/css|js/                             # tokens.css, components.css, theme.js, shell.js, api-client.js, table.js, patient-form.js, cashfree-due-collector.js, offline-queue.js, vault-crypto.js, copilot.js
│   ├── profile.html · index.html · offline.html · 404.html
│   └── manifest.json & service-worker.js
├── WHATSAPP/service/                              # Isolated Node.js 20 + Baileys WhatsApp microservice
├── Dockerfile                                     # Python 3.11-slim + Node 20 LTS + non-root `appuser`
├── docker-compose.yml                             # db (pgvector/pg16), redis (AOF), whatsapp, web
├── requirements.txt                               # Pinned/bounded Python dependencies (pip-audit clean)
├── .gitignore & .dockerignore                     # Ignores secrets, uploads/, storage/, *.enc, tests/, sessions
└── .env.example                                   # Sanitized environment template (copy to root `.env`)
```

---

## ⚙️ Environment Configuration (Root `.env`)

Copy [`.env.example`](.env.example) to `.env` in the repository root ([`config.py`](backend/app/config.py) resolves the root `.env` regardless of working directory). **Never commit `.env`, `.admin_bootstrap_token`, `storage/`, `uploads/`, or `WHATSAPP/session/`.**

| Variable Group | Key Variables | Purpose / Notes |
|---|---|---|
| **Database & Pool** | `DATABASE_URL`, `DB_PROVIDER`, `DB_POOLER_MODE`, `DB_SSL_MODE`, `DB_POOL_SIZE`, `DB_STATEMENT_TIMEOUT_MS` | PostgreSQL 16 + pooler/TLS tuning (`local` / `supabase` / `aiven` / `render`) |
| **Redis & AI Limiter** | `REDIS_URL`, `REDIS_ENABLED`, `AI_GLOBAL_LIMIT_PER_WINDOW` (`100`), `AI_GLOBAL_WINDOW_SECONDS` (`60`), `AI_MAX_QUEUE_SIZE` (`500`) | Scale caching, rate limiters & distributed worker locks |
| **Crypto Peppers** | `JWT_SECRET_KEY`, `PASSWORD_PEPPER`, `AADHAAR_PEPPER` | Distinct >= 32-char high-entropy secrets enforced in production |
| **Cashfree UPI QR** | `CASHFREE_ENV` (`sandbox` \| `production`), `CASHFREE_CLIENT_ID`, `CASHFREE_CLIENT_SECRET`, `CASHFREE_API_VERSION` (`2025-01-01`), `ORPHAN_PAYMENT_AUTO_REFUND_HOURS` (`36`) | Backend-only Cashfree PG v3 credentials + scheduled 36h orphan & verified overpayment auto-refund sweep |
| **LLM Providers** | `LLM_PROVIDER`, `GROQ_API_KEY`, `NVIDIA_API_KEY`, `OPENAI_API_KEY` | Primary + automatic fallback LLM routing for Clinical Copilot |
| **WhatsApp & Mail** | `WHATSAPP_ENABLED`, `WHATSAPP_SERVICE_URL`, `WHATSAPP_SERVICE_TOKEN`, `BREVO_API_KEY`, `MAIL_FROM`, `MAIL_FROM_NAME` | Admin QR-paired Baileys service token (>= 16 chars) + Brevo email alerts & reports |
| **Storage & Malware** | `STORAGE_PROVIDER` (`s3` \| `local`), `S3_*`, `CLAMAV_REQUIRED_IN_PROD`, `ENABLE_RECAPTCHA`, `TRUSTED_PROXY_CIDRS` | Report/attachment object storage & ClamAV/reCAPTCHA/proxy security gates |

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
   - `GET /api/payments/admin/transactions` · `POST /api/payments/admin/sync-pending` · `POST /api/payments/admin/auto-refund-orphans` · `GET /api/payments/admin/export-csv` (+ `/admin/corporate/*` & `/corporate/links/*`).
   - `POST /api/webhooks/cashfree` — Raw-body HMAC-SHA256 verification (`x-webhook-timestamp` + raw JSON bytes → Base64 → `hmac.compare_digest`).

---

## 🚀 Quick Start & Database Migrations

```bash
# 1. Configure environment
cp .env.example .env

# 2. Start PostgreSQL (pgvector), Redis (AOF), WhatsApp Microservice & FastAPI Web App
docker compose up -d --build

# 3. Apply all schema, RLS, scale indexing, worker-lease & Cashfree migrations
docker compose run --rm -T web python -m alembic upgrade head
docker compose run --rm -T web python -m alembic current   # Expect: n5d6e7f8a9b0 (head)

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

- **Kunal Dixit** ([@Kunal9608](https://github.com/Kunal9608)) — **PATHLAB MANAGEMENT SOFTWARE**

<div align="center">
  <strong>COMPLETED</strong><br/>
  <sub>PATHLAB MANAGEMENT SOFTWARE · Obsidian Dark Clinical Workbench · Zero-Knowledge Vault · Complete PostgreSQL RLS · 36h Cashfree Auto-Refunds</sub>
</div>
