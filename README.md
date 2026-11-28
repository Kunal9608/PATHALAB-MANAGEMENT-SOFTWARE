<div align="center">

<img src="https://img.shields.io/badge/OBSIDIAN_DARK-%23030407-030407?style=for-the-badge&labelColor=0B0E17" alt="Obsidian Dark" />
<img src="https://img.shields.io/badge/VOLT_LIME-%23D4FF24-D4FF24?style=for-the-badge&labelColor=030407" alt="Volt Lime" />
<img src="https://img.shields.io/badge/ELECTRIC_COBALT-%231558C9-1558C9?style=for-the-badge&labelColor=030407" alt="Electric Cobalt" />

# Akriti Diagnostics Center — PathLab OS

### Obsidian Dark Clinical Workbench & Enterprise Laboratory Information Management System

[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15%2B-336791?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white)](https://www.docker.com/)
[![Security](https://img.shields.io/badge/Vault-AES--256--GCM%20E2EE-D4FF24?style=for-the-badge&logo=lock&logoColor=030407)](#-security--zero-knowledge-cryptography)
[![Role-Based AI](https://img.shields.io/badge/Copilot-RBAC%20Read--Only-1558C9?style=for-the-badge&logo=openai&logoColor=white)](#-role-based-clinical-ai-copilot)

<p align="center">
  <strong>Offline-resilient, security-hardened, dark-first pathology operating system.</strong><br />
  Built with FastAPI, PostgreSQL, Redis, Joy S3, ReportLab, and a zero-framework Vanilla ES6 Clinical Workbench.
</p>

[Design System](#-obsidian-dark--graphite-light-design-system) • [Architecture](#-system-architecture) • [Core Modules](#-core-modules) • [Security](#-security--zero-knowledge-cryptography) • [Quick Start](#-quick-start--deployment) • [API Reference](#-api-endpoints-reference)

</div>

---

## Obsidian Dark & Graphite Light Design System

PathLab OS features a cohesive **Obsidian / Volt Lime / Electric Cobalt** visual language across the web workbench, AI Copilot drawer, authentication screens, and Brevo dark-mode transactional emails:

| Token | Obsidian Dark (Primary) | Graphite & Cobalt Light | Usage |
| :--- | :--- | :--- | :--- |
| **Canvas (`--bg`)** | `#030407` | `#FFFFFF` | Page & application background |
| **Surface (`--surface`)** | `#0B0E17` | `#ECEEF2` | Cards, panels, tables |
| **Elevated (`--surface-elevated`)** | `#111624` | `#E3E6EC` | Modals, popovers, dropdown menus |
| **Input (`--surface-input`)** | `#06080E` | `#FFFFFF` | Form controls (`color-scheme: dark` enabled) |
| **Primary CTA (`--primary-action`)** | `#D4FF24` (Volt Lime) | `#1558C9` (Electric Cobalt) | Primary buttons, active highlights |
| **Accent (`--accent`)** | `#60A5FA` / `#1558C9` | `#1558C9` | Links, section kickers, borders |
| **Border (`--border`)** | `#1C2438` | `#C0C0C0` | Hairline dividers & inputs |
| **Typography** | `Plus Jakarta Sans` / `Inter` / `IBM Plex Mono` | `Plus Jakarta Sans` / `Inter` / `IBM Plex Mono` | Tabular numerals for lab results & billing |

### UI & Email Highlights
- **Native Dark Controls**: Enforced `color-scheme: dark`, styled `<select>/<option>` menus, `::-webkit-autofill` dark overrides, and themed Flatpickr month/year dropdowns.
- **Role-Tailored Workspace**: Unified SPA router (`shell.js`) with centered responsive error pages, alphabetical A–Z test pickers, and role-specific views (`/admin/*` vs `/staff/*`).
- **Obsidian Dark Transactional Emails**: Brevo HTML templates (`#030407` backdrop, `#0B0E17` cards, `#D4FF24` & `#60A5FA` highlights) across OTP codes, welcome credentials, patient reports, password alerts, and corporate invoices.

---

## System Architecture

```mermaid
flowchart TB
    subgraph ClientLayer["Frontend — Clinical Workbench (HTML5 / CSS3 / ES6 SPA)"]
        UI_Intake["Patient Intake & Reports<br/>(A–Z Test Picker + Offline IndexedDB Queue)"]
        UI_Corp["Corporate & Camp Bulk Billing<br/>(Drafts Lifecycle + Redesigned Invoice Sheet)"]
        UI_AI["PathLab AI Copilot Drawer<br/>(Markdown, Dark/Light Theme, RBAC Guarded)"]
        UI_Vault["Admin Important Documents Vault<br/>(Client WebCrypto AES-256-GCM)"]
        UI_Kiosk["Markify Biometric Attendance<br/>(First-Login Enrollment + Admin Hub)"]
    end

    subgraph APILayer["Backend — FastAPI (Asynchronous Python 3.11+)"]
        MW_Guard["Auth, Argon2id + Pepper & JWT Cookies<br/>+ SlowAPI Rate Limiter + Security Headers"]
        SVC_Patients["Patients & Offline Recovery<br/>(PostgreSQL Advisory Locks)"]
        SVC_Billing["Corporate & UPI Billing<br/>(Fernet PII + Row-Locked Payments + ReportLab PDF)"]
        SVC_Copilot["Deterministic Copilot Retriever<br/>(Zero-Hallucination SQL + RBAC + Redis Cache)"]
        SVC_Reports["Diagnostic Report Engine<br/>(Reference Ranges + SHA-256 QR PDF)"]
        SVC_Markify["Markify Biometric Proxy<br/>(X-API-Key + Liveness Check)"]
    end

    subgraph DataLayer["Persistence & External Services"]
        DB_PG[("PostgreSQL 15+<br/>• Relational Clinical & Billing Ledger<br/>• Audit Hash Chain<br/>• Check Constraints & Indexes")]
        CACHE_Redis[("Redis Cache<br/>(Graceful PG Fallback)")]
        S3_Joy[("Joy.services S3<br/>• Patient PDFs<br/>• Encrypted Vault Blobs")]
        SVC_Mail["Brevo Transactional Email API"]
        SVC_WA["WhatsApp Microservice<br/>(Baileys Internal Gateway)"]
    end

    ClientLayer --> MW_Guard
    MW_Guard --> SVC_Patients & SVC_Billing & SVC_Copilot & SVC_Reports & SVC_Markify
    SVC_Patients --> DB_PG
    SVC_Billing --> DB_PG & SVC_Mail
    SVC_Reports --> DB_PG & S3_Joy & SVC_Mail & SVC_WA
    SVC_Copilot --> DB_PG & CACHE_Redis
    SVC_Markify --> DB_PG
```

---

## Core Modules

### 1. Corporate & Government Bulk Billing
- **Encrypted Client Master (`ORG26XXXX`)**: AES-256 Fernet encryption at rest for sensitive organization identifiers (`GSTIN`, `PAN`, `phone`, `address`) with automated PIN-code city/state lookup.
- **Draft Bills Lifecycle**: Save invoices as drafts (`Save as Draft`), review them in the dedicated **Draft Bills** tab (`Drafts (N)` badge), edit line items/taxes/notes (`Update Draft`), issue an immutable sequential `ADC/CB/YYYY-YY/XXXX` invoice number (`Issue`), duplicate existing bills, or discard drafts.
- **Exact Organization Filtering**: Clicking **Invoices** from **Organizations & Clients** filters strictly by `company_id` with a dismissible organization filter banner.
- **Redesigned Invoice Sheet & Computer-Generated Tax PDFs**: Executive modal preview with Grand Total / Paid / Balance KPI strip, payment settlement history, alphabetical catalog test selector, and ReportLab A4 PDFs bearing an official **Computer-Generated Bill** declaration (no physical signature required).

### 2. Role-Based Clinical AI Copilot (`PathLab AI`)
- **Zero-Hallucination Backend Grounding**: Deterministic SQL retriever (`copilot_retriever.py`) with Redis cache-aside and automatic PostgreSQL fallback.
- **Strict Read-Only RBAC**:
  - **Admin AI**: Full read-only access to staff counts & directory, daily attendance summaries, revenue/expenses/outstanding patient dues, corporate billing, active sessions/login history, audit logs, patients, test catalog, and doctor referral commissions.
  - **Staff AI**: Scoped strictly to authorized patients (`view_scope`), A–Z test catalog, doctors (without commission data), own attendance, own failed registrations, and own sessions — admin-only finance, staff lists, and audit logs are blocked.
  - **Important Documents Vault**: Blocked across all roles via Security Policy.

### 3. Staff Access Controls & Biometric Onboarding
- **Staff Security Isolation**: Staff password changes live exclusively in **Settings** (enforced across both UI and backend); **My Profile** displays verified staff details cleanly; **Tests** (`/staff/tests`) provides a read-only A–Z / sequence directory.
- **Persistent Biometric Face Enrollment**: Staff with pending face verification are prompted on every login (`Later` dismisses only for the active view) until Markify enrollment completes.
- **Markify Attendance Hub (`/admin/attendance-report`)**: Admin face verification, enrollment/unenrollment, daily check-in telemetry, and CSV/PDF exports.

### 4. Durable Offline Patient Intake & Diagnostic Reports
- **Offline Sync & Failed Recovery**: Browser IndexedDB queue partitioned by authenticated user (`TMP-PAT-XXXXXXXX`), advisory-locked `PAT26XXXX` generation at commit time, and creator-isolated `Failed Registrations` editing/retry.
- **Alphabetical Test Selection**: Both patient registration (`patient-form.js`) and corporate invoice line items sort tests strictly alphabetically (A–Z).
- **Tamper-Evident Diagnostic PDFs & Multi-Channel Dispatch**: Age/gender-aware reference ranges, SHA-256 QR verification on PDFs, NPCI UPI payment QR codes, and Brevo Email + WhatsApp report delivery.

---

## Security & Zero-Knowledge Cryptography

| Security Layer | Implementation |
| :--- | :--- |
| **Password Hashing** | Argon2id (`time_cost=3`, `memory_cost=64MB`, `parallelism=4`) with mandatory server-side `PASSWORD_PEPPER`. |
| **Token & Cookie Auth** | `HttpOnly`, `SameSite=Lax`, `Secure` (production) JWT access (15m) & rotating refresh tokens (7d). |
| **Production Secret Enforcement** | FastAPI startup aborts if `JWT_SECRET_KEY`, `PASSWORD_PEPPER`, `AADHAAR_PEPPER` (`!= PASSWORD_PEPPER`), or `WHATSAPP_SERVICE_TOKEN` use placeholders or weak entropy in `ENVIRONMENT=production`. |
| **Vault E2EE** | Browser WebCrypto `AES-256-GCM` with `PBKDF2-SHA256` (100,000 iterations) and unique 96-bit CSPRNG nonces stored under creator-isolated Joy S3 paths. |
| **Upload & Injection Defense** | Strict MIME/magic-byte validation, PDF JavaScript-action scanning, parameterized SQLAlchemy 2.0 queries, Pydantic v2 validation, email CRLF header-injection blocking, and SSRF protection on pincode lookup. |
| **Audit & Rate Limiting** | Tamper-evident hash-chained audit logs, OTP 60s resend cooldown with anti-enumeration parity, and SlowAPI per-user/IP throttling. |

---

## Quick Start & Deployment

### Option 1: Docker Compose (Recommended)

```bash
# 1. Clone repository
git clone https://github.com/Kunal9608/PATHALAB-MANAGEMENT-SOFTWARE.git
cd PATHALAB-MANAGEMENT-SOFTWARE

# 2. Configure environment variables
cp .env.example .env
# Generate cryptographically strong keys:
python backend/scripts/generate_secrets.py

# 3. Build & start stack
docker compose up --build -d

# 4. Run database migrations
docker compose exec web alembic upgrade head
```

### Option 2: Local Development

```bash
# 1. Create and activate virtual environment
python -m venv backend/venv
backend\venv\Scripts\activate      # Windows
# source backend/venv/bin/activate # macOS / Linux

# 2. Install dependencies & configure .env
pip install -r requirements.txt
cp .env.example .env

# 3. Apply migrations & start server
alembic upgrade head
python main.py
```

Open `http://localhost:8000` in your browser.

> **Never commit `.env` or `.admin_bootstrap_token`.** Both are excluded via `.gitignore`. Run `python backend/scripts/generate_secrets.py` before deploying to Render, Voroa, or Docker.

---

## API Endpoints Reference

| Domain | Endpoints | Access |
| :--- | :--- | :--- |
| **Auth & OTP** | `POST /api/v1/auth/login`, `logout`, `otp/request`, `otp/verify`, `GET /me` | Public / Authenticated |
| **Patients & Offline** | `GET/POST /api/v1/patients`, `GET/PUT/DELETE /api/v1/offline-patients/*` | Staff / Admin (creator-isolated drafts) |
| **Diagnostic Catalog & Reports** | `GET /api/v1/tests`, `GET/POST /api/v1/reports/*`, `GET /api/v1/reports/{id}/pdf` | Staff / Admin |
| **Corporate Bulk Billing** | `GET /dashboard`, `GET/POST/PUT /companies/*`, `GET/POST /invoices/draft`, `PUT /invoices/{id}/draft`, `POST /issue`, `POST /duplicate`, `POST /payments`, `GET /pdf`, `POST /send-email` | Admin Only |
| **AI Copilot** | `POST /api/v1/copilot/chat` | Staff / Admin (RBAC scoped) |
| **Admin Vault** | `POST /verify-unlock`, `GET/POST/PUT/DELETE /api/v1/admin/vault/*` | Admin Only (E2EE) |
| **Biometric Attendance** | `/api/pathlab-attendance/health`, `dashboard`, `records`, `staff/*`, `me/*`, `export/csv`, `export/pdf` | Admin / Authenticated Self-Enroll |

---

## Repository Structure

```text
├── alembic/                      # Database migrations & schema evolution
├── backend/
│   ├── app/
│   │   ├── core/                 # DB engine, crypto vault, Redis cache, JWT/Argon2 security
│   │   ├── models/               # SQLAlchemy ORM models (Patients, Corporate Billing, Vault, Audit)
│   │   ├── repositories/         # Parameterized data access layer
│   │   ├── routers/              # FastAPI REST endpoints with strict RBAC
│   │   ├── schemas/              # Pydantic v2 validation schemas
│   │   └── services/             # Billing PDFs, Brevo Dark Emails, Copilot RBAC, Markify, S3
│   └── scripts/                  # Secret generator utility
├── docs/                         # Database scalability & audit documentation
├── frontend/
│   ├── admin/                    # Admin UI (Dashboard, Corporate Billing, Vault, Staff, Attendance)
│   ├── staff/                    # Staff UI (Add Patient, Patients, Tests Read-Only, Settings)
│   ├── assets/
│   │   ├── css/                  # Obsidian Dark & Graphite Light tokens, components, layout, copilot
│   │   └── js/                   # SPA shell, API client, WebCrypto vault, alphabetical test picker, AI drawer
│   ├── attendance-kiosk.html     # Biometric face attendance kiosk
│   ├── index.html                # Login & OTP verification portal
│   └── profile.html              # Account profile & admin security view
├── WHATSAPP/                     # Node.js Baileys WhatsApp microservice
├── Dockerfile                    # Production container build
├── docker-compose.yml            # Multi-service orchestration
├── main.py                       # FastAPI application entrypoint
├── requirements.txt              # Python dependency manifest
└── .env.example                  # Sanitized environment template
```

---

## Author & Maintainer

- **Kunal Dixit** ([@Kunal9608](https://github.com/Kunal9608)) — Akriti Diagnostics Center

<div align="center">
  <sub>Obsidian Dark Clinical Workbench · Engineered for Diagnostic Accuracy, Security & Operational Speed</sub>
</div>
