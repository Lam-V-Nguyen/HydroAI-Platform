# HydroAI Platform

**AI-integrated hydrodynamic and water-quality modelling of lakes, rivers and fjords.**

HydroAI Platform is a multi-user web application for building, running, calibrating and analysing coupled
**hydrodynamic (HYD, Delft3D FM / D-Flow FM)**, **water-quality (WAQ, D-Water Quality)** and
**catchment-hydrology (Wflow)** models. It has a FastAPI backend and a vanilla-JavaScript frontend, and is
developed by the Smart Water Group, NTNU Ålesund.

The application opens on a dark **operational dashboard (Overview)** built around the HYD/WAQ simulation
results. All modelling tools open on demand in a **Workspace** of resizable widgets.

End-user documentation: **Help → User Manual** in the application (`frontend/src/pdfs/QuickManual.pdf`).

---

## Table of contents

1. [Features](#features)
2. [Architecture](#architecture)
3. [Repository layout](#repository-layout)
4. [Requirements](#requirements)
5. [Installation (development)](#installation-development)
6. [Configuration](#configuration)
7. [User accounts and access](#user-accounts-and-access)
8. [Running the platform](#running-the-platform)
9. [Production deployment](#production-deployment)
10. [Backup and restore](#backup-and-restore)
11. [Security and incident response](#security-and-incident-response)
12. [Using the dashboard](#using-the-dashboard)
13. [Map layers: Flow movement and Wflow results](#map-layers-flow-movement-and-wflow-results)
14. [Data model and file layout](#data-model-and-file-layout)
15. [API reference](#api-reference)
16. [Thresholds and alerts](#thresholds-and-alerts)
17. [Extending the platform](#extending-the-platform)
18. [Troubleshooting](#troubleshooting)
19. [Changelog](#changelog)
20. [Contributing](#contributing)

---

## Features

### Overview dashboard (HYD/WAQ results first)

- **KPI row**: surface temperature, stratification ΔT, water level, maximum current speed,
  Water Quality Index (WQI) and overall risk level, computed for the selected analysis window
  (`1D / 7D / 30D / All`) and end date. Optional auto-update every 10 min – 3 h.
- **Interactive map** (Leaflet) on the computational mesh:
  - HYD/WAQ fields with a field picker (variable, plus surface / bottom / depth-mean layer);
  - time slider and playback;
  - observation stations (HYD and WAQ stations merged when they are less than 150 m apart);
  - alert zones and context layers (lake boundary, catchment, river network, bathymetry points, project GIS files);
  - extra layers: *Flow movement (HYD)*, *Pollutant spread (WAQ)*, *Wflow results*, *Wflow 3D*.
- **Vertical profile** at any station (falls back to the map file at the nearest mesh cell when the WAQ
  history file has no layer dimension).
- **Environmental monitoring** (WQI gauge, worst substances), **water-quality status / sources**,
  **station time series**, **risk distribution** and **recent alerts**.
- **Live weather** for the project area (MET Norway Frost observations, MET Locationforecast, Open-Meteo),
  independent of the simulation results.
- **Empty state**: a project without results shows the modelling pipeline
  (Input data → Grid → HYD run → WAQ run → Calibration); each step opens its tool.

### Workspace (modelling tools)

Each tool runs in an isolated iframe widget (Gridstack), opened from the sidebar. Groups and order come
from `frontend/src/services/toolRegistry.js`:

| Group | Tools |
|---|---|
| Data Download | Data Download (MET Frost, NVE HydAPI, Regnbyge.no, Copernicus ERA5, Open-Meteo / MET Nordic) |
| Hydrodynamics (HYD) | Grid Generation, Data Preparation (HYD), Create HYD Scenario, Run HYD Scenario |
| Model Calibration | Model Calibration (baseline, parameter iterations, Gaussian-process surrogate + Optuna, comparison) |
| Water Quality (WAQ) | Create WAQ Scenario, Run WAQ Scenario |
| Visualization | Visualization (time series, thermocline, simulation summary, station plots, particle movement) |
| Flow Estimation | Data Preparation (Wflow), Run Flow Model, Flow Estimation |

### Multi-user operation

- Session sign-in (cookie), self-service access requests, invitations and password reset (SMTP optional).
- Roles **admin / user / viewer**; projects are private, can be shared per user with **view** or **edit**
  access, and sample projects (`PUBLIC_PROJECTS`) are readable by everyone.
- Per-user storage quota, a limit on simultaneous simulation jobs per user, and a server-wide CPU core pool
  that queues solver runs and shares cores fairly between users (`services/cpu_slots.py`).
- Security headers, same-origin check for state-changing requests, upload size limit, path-traversal guard,
  audit log, `/health` endpoint.

---

## Architecture

```
┌──────────────────────────── Browser ──────────────────────────────┐
│ dashboard.html (served at /)          login.html · admin.html     │
│  ├─ Sidebar (toolRegistry.js) ─ Overview · Map · Workspace        │
│  ├─ Overview  (dashboardManager.js, dashboardMap.js, Plotly)      │
│  │    └─ extra layers: dashboardMovement.js, dashboardPollution.js│
│  │       dashboardWflow.js (+ shared dashboardParticles.js,       │
│  │       dashboardLayerSettings.js)                               │
│  └─ Workspace (mainManager.js + Gridstack)                        │
│        └─ <iframe> per tool  ⇄  postMessage bus                  │
└───────────────▲───────────────────────────────────▲───────────────┘
                │ HTTPS (session cookie, JSON / binary)
┌───────────────┴──── Caddy / Nginx (TLS, compression) ─────────────┐
└───────────────▲───────────────────────────────────────────────────┘
┌───────────────┴──────────── FastAPI (backend/app) ────────────────┐
│ main.py → security middleware → routers                           │
│  auth_router (sign-in, admin, shares)   route_page (pages)        │
│  dashboard_router / wflow3D_router → dashboard_* modules          │
│  data / grid / hyd / waq / sim / calibration / flow / movement …  │
│ Redis: locks, caches · SQLite: users, sessions, shares, audit     │
│ Solvers (D-Flow FM, DELWAQ, Wflow) as subprocesses via cpu_slots  │
└───────────────▲───────────────────────────────────────────────────┘
                │ files
┌───────────────┴──────── backend/projects/<user>/<project> ────────┐
│ output/HYD/*.zarr · output/WAQ/*.zarr · output/config/*.json      │
│ output/movement/ · calibration/ · flows/<flow>/wflow_model/       │
└───────────────────────────────────────────────────────────────────┘
```

The server runs as **one uvicorn worker**: running jobs are tracked in in-memory dictionaries. Heavy work
must therefore run in worker threads (`def` routes, `run_in_threadpool`) or subprocesses, never directly
in an `async def` route.

---

## Repository layout

```
backend/
├─ app/
│  ├─ main.py                           FastAPI app, router registration, dev entry point
│  ├─ config.py                         settings from environment / .env, logging, lifespan (Redis, auth DB)
│  └─ services/                         routers (*_router.py) and their functions (*_functions.py, dashboard_*.py)
├─ src/                                 templates (MDU, BC, WAQ .inc), samples, thresholds, tooltips   (served at /src_backend)
│  └─ backend/src/lakes_database.zip    national lake + depth shapefiles  (NOT in git – see Requirements)
├─ softs/                               Delft3D FM, Wflow, WhiteboxTools binaries                    (NOT in git)
├─ tools/manage_users.py                user administration CLI
├─ projects/                            user projects                                                (created at runtime)
├─ data/                                auth.sqlite3, logs/, .secret_key, lakes_cache/, run/          (created at runtime)
├─ requirements.txt                     runtime dependencies
└─ requirements-dev.txt  + test tools (pytest)
frontend/
├─ dashboard.html                       main page
└─ src/                                 htmls/ (tool pages), services/ (JS), styles/, images/, pdfs/ (served at /src_frontend)
```

---

## Requirements

| Component | Version / notes |
|---|---|
| Operating system | **Windows 10/11 or Windows Server** to run simulations: the solvers are started as `dflowfm-cli.exe`, `run_delwaq.bat` and `wflow_cli.exe`. The web application, dashboard and tests also run on Linux, but HYD, WAQ, calibration and Wflow runs do not. |
| Python | 3.11 |
| Python packages | `backend/requirements.txt` (FastAPI, uvicorn[standard], hydromt-wflow, xugrid, meshkernel, numba, dask, optuna, argon2-cffi, cryptography, httpx, …). numpy **2.x** (`>=2.0,<2.4`). Tests: `backend/requirements-dev.txt`. |
| Redis | **Required in every environment** (`REQUIRE_REDIS=true` by default): most routers use Redis locks and hashes directly. `localhost:6379` by default (`REDIS_URL`). On Windows: Memurai, or Redis in Docker / WSL. |
| Delft3D FM / D-Water Quality | Windows binaries in `backend/softs/` (`DELFT_PATH`) |
| Wflow | `backend/softs/wflow 1.0.2/` (`WFLOW_PATH`, Windows build) |
| WhiteboxTools | `backend/softs/whitebox/` (`WHITEBOX_DIR`) |
| Lake database | `backend/src/lakes_database.zip/lakes.shp` and `depth.shp` (used by Grid Generation). Not in git; ask the maintainers. On first use the server converts them once into `backend/data/lakes_cache/` (`lakes.pkl`, `depth.pkl`, `lakes.json`, `lakes_name.json`), shared by all projects. After replacing the shapefiles, delete `backend/data/lakes_cache/`. |
| Reverse proxy (production) | Caddy or Nginx with HTTPS |
| Browser | A recent Chrome, Edge or Firefox |

---

## Installation (development)

```bash
# 1. Clone the development branch
git clone -b dev https://github.com/Lam-V-Nguyen/HydroAI-Platform.git
cd HydroAI-Platform

# 2. Create and activate a virtual environment
python -m venv .venv
# Windows (PowerShell)
.venv\Scripts\Activate.ps1
# Linux / macOS
source .venv/bin/activate

# 3. Install dependencies (requirements-dev.txt = runtime + pytest)
python -m pip install --upgrade pip
pip install -r backend/requirements-dev.txt

# 4. Start Redis (example with Docker; on Windows Memurai also works)
docker run -d --name hydroai-redis -p 6379:6379 redis:7
```

The server refuses to start without Redis. For a quick test without Redis set `REQUIRE_REDIS=false`, but
most modelling tools will then fail.

Then place the solver binaries under `backend/softs/` and the lake database under
`backend/src/lakes_database.zip`, as listed in [Requirements](#requirements).

---

## Configuration

Settings are read from environment variables or a `.env` file. `config.py` looks for `.env` in
`backend/app/` and then in each parent folder, so `backend/app/.env` or the repository root both work.
**Never commit `.env`** (it is in `.gitignore`).

Minimal development `.env`:

```ini
ENV=development
PROJECT_DES=C:/path/to/HydroAI-Platform
```

### Core settings

| Variable | Default | Description |
|---|---|---|
| `ENV` | `development` | `development` or `production` |
| `PROJECT_DES` | – (required) | Repository root (folder containing `backend/` and `frontend/`) |
| `PROJECT_ROOT` | `backend/projects` | User projects (`<user>/<project>`) |
| `SOURCE_BACKEND` / `SOURCE_FRONTEND` | `backend/src` / `frontend/src` | Static sources |
| `DELFT_PATH`, `WFLOW_PATH`, `WHITEBOX_DIR` | `backend/softs/...` | Solver binaries |
| `DATA_DIR` | `backend/data` | Auth database, logs, development secret key |
| `LOG_DIR`, `AUTH_DB` | `DATA_DIR/logs`, `DATA_DIR/auth.sqlite3` | |
| `LOG_LEVEL` | `INFO` | |
| `REDIS_URL` | `redis://localhost:6379/0` | |
| `REQUIRE_REDIS` | `true` | Refuse to start without Redis (set `false` only for quick tests) |

### Web and security

| Variable | Default | Description |
|---|---|---|
| `PUBLIC_URL` | `http://localhost:8000` | Public address; **required in production** (used in invitation and reset links) |
| `SECRET_KEY` | generated in dev | **Required in production.** Encrypts stored API credentials. |
| `ALLOWED_ORIGINS` | `PUBLIC_URL` (+ localhost in dev) | Comma-separated origins allowed for POST/PUT/DELETE |
| `ALLOWED_HOSTS` | host of `PUBLIC_URL` + localhost (prod), `*` (dev) | Accepted `Host` headers |
| `COOKIE_NAME` / `COOKIE_SECURE` | `fjord_session` / `true` in prod | Session cookie |
| `SESSION_HOURS` / `SESSION_MAX_DAYS` | `12` / `14` | Idle timeout / absolute lifetime |
| `INVITE_HOURS` / `RESET_HOURS` | `72` / `2` | Link validity |
| `LOGIN_MAX_FAILS` | `5` | Failures within 15 min for one account **from one IP** before a 15 min lock for that IP. The account is locked for everyone only after 4× this number from all IPs together (one attacker cannot lock out the administrator) |
| `FORGOT_PER_HOUR` | `5` | Password-reset requests per hour, per IP and per account / e-mail (stops e-mail flooding) |
| `REGISTER_PER_HOUR` | `3` | Access requests per hour per IP |
| `MAX_UPLOAD_MB` | `200` | Request size limit. Checked on `Content-Length` **and** on the bytes actually received (chunked uploads) |
| `MAX_UNZIP_MB` | `4096` | Maximum total size of an uploaded or downloaded zip archive **after** unpacking (zip-bomb protection) |
| `MAX_UNZIP_FILES` | `20000` | Maximum number of files in a zip archive |
| `MAX_UNZIP_RATIO` | `200` | Maximum compression ratio of one archive member larger than 10 MB |
| `CSP_ENFORCE` | `object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'` | `Content-Security-Policy` header applied by browsers. Empty = not sent |
| `CSP_REPORT_ONLY` | strict policy (self + CDNs, no inline scripts) | `Content-Security-Policy-Report-Only`: violations are only reported in the browser console. Empty = not sent. See [step 7](#production-deployment) |
| `SHOW_ERROR_DETAILS` | `true` in dev | Production shows an error id only; details go to the log |
| `SELF_REGISTRATION` | `true` in dev, `false` in prod | Show *Request access* on the sign-in page. In production administrators invite users unless this is set to `true` |
| `DEFAULT_ROLE` | `viewer` | Role of new accounts (self-registration, invitations without a role): `viewer` (read only) or `user` |
| `SUPPORT_CONTACT` | first `ADMIN_EMAILS` | Contact shown to viewers ("contact the developer to change your role") in the app and in e-mails |
| `PUBLIC_PROJECTS` | `demo` | Sample projects under `PROJECT_ROOT`, read-only for everyone |

### Compute and quotas

| Variable | Default | Description |
|---|---|---|
| `SOLVER_CORE_BUDGET` | `0` (= all cores minus reserved) | CPU cores shared by all solver runs |
| `SOLVER_RESERVED_CORES` | `0` (= max(2, cores/4)) | Cores kept free for the web process |
| `HYD_THREADS` / `WAQ_THREADS` / `WFLOW_THREADS` | `4` / `1` / `2` | Threads per solver run |
| `MAX_JOBS_PER_USER` | `3` | Running + queued jobs per user |
| `MAX_SOLVER_PROCESSES` | `cpu_count / 2` | Hard cap on simultaneous solver processes |
| `USER_QUOTA_GB` | `0` (unlimited) | Storage quota per user (admins: per-user override on `/admin`) |
| `QUOTA_WARN_PERCENT` | `90` | Warning banner threshold |

### Web process performance

| Variable | Default | Description |
|---|---|---|
| `THREADPOOL_SIZE` | `64` | Worker threads for `def` routes and `run_in_threadpool` (anyio default: 40) |
| `DASK_WORKERS` | `4` | Dask threads inside the web process (reading zarr results), so the web process does not take every core from the solvers |
| `DATASET_CACHE_SIZE` | `32` | Open HYD/WAQ datasets kept by `DatasetManager` (least recently used is closed first) |
| `DASHBOARD_DATASET_CACHE` | `16` | Open datasets kept by the Overview dashboard |

On a server, also set `SOLVER_RESERVED_CORES` to at least 2 so the web process keeps free cores while
simulations run.

### E-mail (optional)

`SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TLS` (true), `SMTP_SSL`
(false), `ADMIN_EMAILS` (comma-separated, notified about access requests). Without SMTP, invitation and
reset links are shown to the administrator to send manually.

### External data services

These variables have **no default** in the code; the tools that use them fail until they are set in `.env`.

| Variable | Used by |
|---|---|
| `MET_ProstAPI_URL`, `MET_ProstAPI_CLIENT_ID` | MET Norway Frost API (Data Download, dashboard weather) |
| `MET_NO` | MET Norway Locationforecast (dashboard weather) |
| `MET_FORECAST` | Open-Meteo forecast (dashboard weather) |
| `METEO_URL` | Open-Meteo historical API (Data Download, HYD/Wflow weather) |
| `NVE_URL` | NVE HydAPI (stations, series, observations) |
| `NVE_GTS_URL` | NVE GridTimeSeries (weather grids) |
| `CDS_URL`, `CDS_API_KEY` | Copernicus Climate Data Store (ERA5); `CDS_URL` defaults to `https://cds.climate.copernicus.eu/api` |
| `KARTVERKET_URL` | Kartverket elevation lookup (ERA5 elevation correction) |
| `DEM_URL` | DEM download (WCS) |
| `ISRIC_URL` | ISRIC SoilGrids (Wflow soil) |
| `FLOW_URL`, `FLOW_URL_TOKEN` | Regnbyge.no API |
| `GITHUB_TOKEN`, `GITHUB_OWNER`, `GITHUB_REPO` | Latest-commit info in *About* |

---

## User accounts and access

Accounts live in the SQLite database `DATA_DIR/auth.sqlite3` (passwords hashed with Argon2id). Run the
CLI from the `backend/` folder:

```bash
python tools/manage_users.py create-admin <username> [--email a@b.no]   # first administrator
python tools/manage_users.py import-json [path/allowed_users.json]     # one-time import of legacy accounts
python tools/manage_users.py set-password <username>
python tools/manage_users.py set-role <username> admin|user|viewer
python tools/manage_users.py set-status <username> active|disabled|pending
python tools/manage_users.py list
```

| Role | Rights |
|---|---|
| `viewer` | Open shared/sample projects and view results (read-only API) |
| `user` | Create projects, prepare data, run models |
| `admin` | Everything, plus `/admin` (invite, approve, roles, quotas, reset links, shares, audit log) and editing sample projects |

Project addressing used by the API:

- `<project>` – own project, `backend/projects/<user>/<project>`;
- `<owner>:<project>` – a project shared with you (view or edit);
- `public:<name>` – a sample project, `backend/projects/<name>`.

---

## Running the platform

Development (auto-reload):

```bash
cd backend
python app/main.py
```

Open <http://localhost:8000> and sign in. API docs are available at <http://localhost:8000/docs> in
development only.

> After updating frontend files, force-reload the page (**Ctrl+F5**) once.

---

## Production deployment

1. Create `backend/.env` with at least the settings below, plus the [external service variables](#external-data-services)
   and, if used, [SMTP](#e-mail-optional). Restrict the file to the service account (it contains every secret).

   ```ini
   ENV=production
   PROJECT_DES=C:/HydroAI-Platform
   PUBLIC_URL=https://hydroai.example.no
   ALLOWED_HOSTS=hydroai.example.no
   # python -c "import secrets; print(secrets.token_urlsafe(48))"
   SECRET_KEY=<long random value>
   # Redis listens on 127.0.0.1 only and has a password (requirepass in redis.conf)
   REDIS_URL=redis://:<redis-password>@127.0.0.1:6379/0
   SHOW_ERROR_DETAILS=false
   ```

   All other settings have defaults (see [Configuration](#configuration)); add them only to change a value.
2. Create the first administrator with `tools/manage_users.py create-admin`.
3. Run uvicorn as a Windows service (for example with NSSM) from the `backend/` folder:

   ```powershell
   uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 `
       --proxy-headers --forwarded-allow-ips 127.0.0.1
   ```

   Keep **`--workers 1`**: simulation and download jobs are tracked in memory. Because there is only one
   worker, heavy work (file processing, dataset reads, password hashing, e-mail) must never run directly in
   an `async def` route – see [Conventions](#conventions).
4. Put Caddy or Nginx in front for HTTPS, compression and an upload size limit. Example Caddyfile:

   ```caddy
   hydroai.example.no {
       encode zstd gzip
       request_body {
           max_size 200MB
       }
       reverse_proxy 127.0.0.1:8000
   }
   ```

5. Monitor `GET /health` (200 when healthy, 503 when Redis, the auth database or the disk has a problem).
   Logs rotate in `DATA_DIR/logs/app.log`.
6. Set up backups – see [Backup and restore](#backup-and-restore).
7. Content-Security-Policy: after the first deployment, open every tool with the browser's developer console
   (F12) and look for `Content-Security-Policy-Report-Only` messages. When there are none (or after fixing
   them, e.g. moving inline `<script>` blocks into `.js` files), copy the value of `CSP_REPORT_ONLY` into
   `CSP_ENFORCE`.
8. Harden the server itself (the application cannot do this):
   - firewall: only ports 80 and 443 open to the Internet; uvicorn (8000) and Redis (6379) listen on
     `127.0.0.1` only;
   - Redis: `bind 127.0.0.1` and `requirepass` in `redis.conf`, password in `REDIS_URL`;
   - remote administration (RDP / SSH) only through the institution's VPN, never open to the Internet;
   - run the service under a dedicated account **without administrator rights**, with write access only to
     `backend/projects`, `backend/data` and the solver work folders;
   - automatic operating-system updates; check Python dependencies regularly with `pip-audit`;
   - agree hosting, network placement and incident contacts with the institution's IT department before going
     public.

The upload limit should also be set in the reverse proxy (`request_body max_size`): the application refuses
larger bodies too, but the proxy stops them before they reach Python.

In production, `/docs` and `/openapi.json` are disabled, cookies require HTTPS, error details are hidden,
self-registration is off by default and only `ALLOWED_HOSTS` / `ALLOWED_ORIGINS` are accepted.

---

## Backup and restore

Not everything needs the same protection. Model outputs are large but can be recomputed; the user database
and the secrets are small but cannot be replaced.

| Group | Content | Backup |
|---|---|---|
| A. Small, irreplaceable | `backend/data/auth.sqlite3`, `backend/.env`, `backend/data/.secret_key` (if any), `projects/<user>/credentials.json` | Daily, kept long |
| B. User input | `projects/*/*/input`, `GIS`, `grids`, `flows`, `others`, configuration files | Daily (incremental) |
| C. Expensive results | `calibration`, final results of important projects | Weekly or when a project is finished |
| D. Re-creatable | `output`, `DFM_OUTPUT*`, `DFM_DELWAQ`, `WAQ_run`, `cache`, `temp`, `logs`, `backend/data/lakes_cache` | Not backed up (run the model again) |

Check which folders hold the most data before deciding (PowerShell):

```powershell
Get-ChildItem C:\HydroAI-Platform\backend\projects -Recurse -File |
  Group-Object { ($_.FullName -split '\\')[5..7] -join '\' } |
  Select Name, @{n='GB';e={[math]::Round(($_.Group | Measure Length -Sum).Sum/1GB,2)}} |
  Sort GB -Desc | Select -First 20
```

Recommended tool: [restic](https://restic.net) (Windows and Linux) – incremental, de-duplicated, compressed
and **encrypted**. Encryption is mandatory: a backup holds `.env`, the secret key and personal data, so a leaked
unencrypted backup is as bad as a compromised server.

`C:\backup\excludes.txt`:

```
**/output
**/DFM_OUTPUT*
**/DFM_DELWAQ
**/WAQ_run
**/cache
**/temp
**/logs
**/data/lakes_cache
```

Nightly job (Windows Task Scheduler):

```powershell
$env:RESTIC_REPOSITORY = "\\<storage-host>\hydroai-backup"   # NOT a disk of the application server
$env:RESTIC_PASSWORD_FILE = "C:\backup\restic.pass"           # keep a second copy in a password manager

# 1. Consistent copy of the SQLite database while the application runs (copying the file directly may corrupt it)
python -c "import sqlite3; s=sqlite3.connect(r'C:\HydroAI-Platform\backend\data\auth.sqlite3'); d=sqlite3.connect(r'C:\backup\auth_snapshot.sqlite3'); s.backup(d); d.close()"

# 2. Incremental backup
restic backup C:\HydroAI-Platform\backend\projects C:\HydroAI-Platform\backend\data `
              C:\HydroAI-Platform\backend\.env C:\backup\auth_snapshot.sqlite3 `
              --exclude-file C:\backup\excludes.txt

# 3. Keep 7 daily, 4 weekly, 6 monthly snapshots
restic forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
```

Results of group C: `restic backup <project>\output --tag results` weekly or by hand when a project is finished.

Rules:

- **3-2-1**: three copies, on two kinds of storage, one off-site. A backup on the application server is lost
  together with the server (ransomware).
- The server should only be able to **add** backups, not delete old ones (append-only repository / separate
  credentials for pruning).
- **Test a restore** regularly (e.g. monthly): `restic restore latest --target D:\restore-test` and
  `restic check`.

---

## Security and incident response

### Built-in protection

- Passwords: Argon2id. Session cookies: random 256-bit tokens, only their SHA-256 is stored; `HttpOnly`,
  `Secure` (production), `SameSite=Lax`.
- Every router except sign-in requires a session; roles `viewer` / `user` / `admin`; per-project shares.
- CSRF origin check, security headers (HSTS, `X-Frame-Options`, `nosniff`, CSP), `TrustedHostMiddleware`.
- Path-traversal guard on request values, `functions.safe_join` for paths built from request values,
  `functions.safe_extract` for every zip archive (size, file count, compression ratio, `..` / absolute
  paths, symbolic links).
- Upload limit on the bytes actually received; storage quotas; job limits.
- Login lockout per account and IP, rate limits on password reset and access requests.
- API credentials of users (`credentials.json`) encrypted with a key derived from `SECRET_KEY`.
- Frontend: values from users, uploads or shared projects are escaped (`escapeHtml`) before they are put into
  HTML.

### What is exposed if something leaks

| Leaked | Affected information |
|---|---|
| `backend/data/auth.sqlite3` | Usernames, e-mail addresses, names, organisations, access-request notes, roles, shares, audit log (IP addresses, browsers). Passwords only as Argon2id hashes; session tokens only as hashes (cannot be used to sign in). **Personal data under GDPR.** |
| `.env` / `SECRET_KEY` | Decrypts every `credentials.json`, i.e. the users' **third-party API credentials**; SMTP password (phishing from the platform's address); `GITHUB_TOKEN`, `CDS_API_KEY` and other service keys. |
| `backend/projects/` | Uploaded data, model set-ups and results – which can also be **silently modified** (wrong research results) or deleted / encrypted. |
| Whole server | All of the above; an attacker can also change the sign-in page to capture plain passwords at the next sign-in and use the server against the institution's network. |

### If an incident happens

1. Disconnect the server from the network; keep logs and disk for analysis.
2. Inform the institution's IT department and data protection officer **immediately**. Under GDPR a personal
   data breach normally has to be reported to the supervisory authority within 72 hours; the institution
   decides what is required.
3. Rotate every secret: `SECRET_KEY`, SMTP password, `GITHUB_TOKEN`, `CDS_API_KEY`, other service keys,
   Redis password.
4. Sign everybody out (`DELETE FROM sessions;` in `auth.sqlite3`) and ask all users to set a new password.
5. Tell users to change the third-party API credentials they stored on the platform.
6. Rebuild the server or restore from a backup made **before** the incident; check project data for tampering.

---

## Using the dashboard

### Top bar

| Control | Purpose |
|---|---|
| Project chip | Open or switch project; shows *sample* or *read only* when relevant |
| `1D / 7D / 30D / All` | Analysis window used for KPIs, checks and alerts |
| Date | End of the analysis window (clamped to the simulation period) |
| Refresh / Auto-update | Reload results now or every 10 min – 3 h |
| Copy link / Filters / Sources | Share a view, filter alerts by severity and category, show data sources |

### Sidebar

- **Overview / Map View / Workspace**: main views; the Workspace badge shows the number of open widgets.
- **Modelling tools**: generated from `toolRegistry.js`.
- **Map layers**: toggle layers; extra layers show a **⚙** button. A layer is greyed out, with the reason
  in a tooltip, when its data does not exist yet.
- **Settings**: account, change password, time zone, alert thresholds, share project, maintenance (admins).
- **Help**: User Manual, About.

### Map

- Choose a variable and a layer in the field picker. The legend scale can use *all times* or *this frame*.
- Use the time bar to scrub or play. Extra layers follow the same time bar.
- Click a station to see its time series and vertical profile.

---

## Map layers: Flow movement and Wflow results

Both layers read **caches that are shared with the original tools**; the dashboard never creates a
second copy of the data.

| Layer | Cache | Shared with |
|---|---|---|
| Flow movement (HYD) | `<project>/output/movement/{meta.json, frames.npy, mask.npy}` | *Visualization* tool |
| Wflow results | `<project>/flows/<flow>/wflow_model/viewer/` | *Flow Estimation* tool |

- **Display settings** (particle count, speed, trail, colours, opacity, colour scale…) are client-side
  only, stored in `localStorage`.
- **Data settings** (resolution, HYD layer) rebuild the shared cache, so the change is visible in the
  other tool as well. The cache is reused and only rebuilt when a value changes or **Force rebuild** is
  pressed; rebuilds use the same locks as the original tools.

### Flow movement (HYD) settings

| Section | Controls |
|---|---|
| Data (shared with Visualization) | **Resolution (m)** (empty = auto), **Layer** (*Depth-mean*, *Surface*, each sigma layer labelled by depth from `output/config/layers_hyd.json`), **Apply** / **Force rebuild** |
| Particles | Count (1 000–20 000), speed ×0.2–4, trail length, line width, speed curve (linear / √ / log), colour, motion (*always* / *only when playing*) |
| Background raster | None / speed / depth, raster opacity |
| Read-out | Speed, direction and depth under the cursor, live status line |

**Layer convention** (`layers_hyd.json`): `-1` / `Average` / `mean` = depth mean; `surface` = top layer;
`k ≥ 0` counts **from the surface downward**. `movement_functions.normalize_layer()` and
`reduce_layers()` apply this for the dashboard and the Visualization tool. D-Flow FM stores sigma layers
bottom → top.

### Wflow results settings

| Section | Controls |
|---|---|
| Scenario | Wflow run (`flows/<flow>`); the newest ready run by default |
| Resolution (shared with Flow Estimation) | Viewer grid resolution, **Apply** / **Force rebuild** |
| Variables | **River lines** variable and **Map layer** variable (both can be shown; either can be *none*) |
| Display | *Animate*, *Max*, *Mean*, *Sum*, *Time of peak*, *Hours above* (threshold); colour scale; opacity |
| Flow particles | From `velocity.npy` (derived from overland flow / river discharge) |
| Time series at a point | Opens *Flow Estimation* |

When the dashboard time is outside the Wflow period, the nearest Wflow step is shown and the legend says
*(nearest Wflow step)*. Statistic modes summarise the whole run and ignore the time bar.

### Particle engine

`dashboardParticles.js` (`ParticleField`) is shared by both layers: bilinear velocity interpolation over
wet cells, sub-steps of at most half a cell, respawn in wet cells only (lifetime 40–130 frames), step
≈ 1.5 px/frame × speed factor × curve(|v| / v<sub>max</sub>), automatic canvas resize.

---

## Data model and file layout

```
backend/projects/<user>/<project>/
├─ input/                         MDU, grid, boundary and source files of the HYD scenario
├─ DFM_DELWAQ/FlowFM.hyd          hydrodynamics for WAQ
├─ output/
│  ├─ HYD/<name>_his.zarr        time, stations, laydim     (sigma layers bottom → top)
│  ├─ HYD/<name>_map.zarr        mesh2d_*, time, nFaces, nLayers
│  ├─ WAQ/<waq>_his.zarr         nTimesDlwq, nStations
│  ├─ WAQ/<waq>_map.zarr         nTimesDlwq, nLayers, nFaces (layers top → bottom)
│  ├─ scenarios/<waq>.json       WAQ scenario definitions (wq_obs, loads, …)
│  ├─ config/config.json         active WAQ scenario, …
│  ├─ config/layers_hyd.json     {"-1": "Average", "0": "Depth: -0.5 m (surface)", …}
│  └─ movement/                  meta.json · frames.npy (T,3,Nv int16: u,v,depth) · mask.npy
├─ calibration/                   observations, overrides, baseline/, scenarios/<i>/, logs, Optuna results
├─ flows/<flow>/                  Wflow scenario: dem, hydro/, catchment/, forcing/, config.yml
│  └─ wflow_model/
│     ├─ run_default/output.nc   Wflow output
│     └─ viewer/                 meta.json · mask.npy · rivers.geojson · {kind}_{var}.npy ·
│                                stats_{var}.npz · velocity.npy (T,2,Nv float16: u,v)
└─ GIS/*.geojson                  extra context layers (shown automatically)
```

- Coordinates are converted to WGS84 using `projected_coordinate_system.EPSG_code`.
- Datasets and meshes are cached by file modification time, so re-running a simulation refreshes the
  dashboard automatically.
- All times are stored in UTC; the user's time zone only affects display.

---

## API reference

Every route except the sign-in pages requires a **session cookie** (set by `POST /auth/login`).
State-changing requests must come from an allowed origin. Viewers and users with a *view* share may only
call read-only routes. JSON routes use `POST` with `projectName` in the body; errors are returned as
`{"status": "error", "message": "…"}`.

### Authentication and administration (`auth_router.py`)

| Method & path | Description |
|---|---|
| `GET /login`, `GET /admin` | Sign-in page, user-management page (admins) |
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | Session handling, current user |
| `GET /auth/storage` | Storage used and quota |
| `POST /auth/change_password`, `/auth/request_access`, `/auth/forgot`, `/auth/set_password`, `GET /auth/token_info` | Self-service |
| `GET /auth/admin/users`, `POST /auth/admin/{invite,approve,update,quota,reset_link,delete}`, `GET /auth/admin/audit`, `GET /auth/admin/shares` | Administration |
| `GET /auth/shares`, `POST /auth/shares/{add,remove}`, `GET /auth/shares/with_me`, `GET /auth/users_lookup` | Project sharing |
| `GET /health` | Health check (no session needed) |

### Dashboard results (`dashboard_router.py`)

Body: `{"projectName", "end", "period": "1d|7d|30d|90d|all", …}`.

| Method & path | Description |
|---|---|
| `POST /dashboard/projects` | Projects of the current user (own, shared, samples) |
| `POST /dashboard/catalog` | HYD/WAQ scenario info, variables, stations (WGS84), sources/sinks, times, `version` |
| `POST /dashboard/waq_scenarios` | WAQ scenarios of the project |
| `POST /dashboard/summary` | `kpis`, `gauges`, `quality`, `contributions`, `checks`, `risk_distribution`, `inventory.pipeline`, `simulation` |
| `POST /dashboard/alerts` | Sorted alerts (`limit`, `severities`) |
| `POST /dashboard/mesh` | Mesh as GeoJSON (feature order = cell index) |
| `POST /dashboard/field` | `{source, name, layer, time}` → values per cell + `min/max` |
| `POST /dashboard/station` | `{source, name, layer, stations?}` → station time series |
| `POST /dashboard/profile` | `{source, name, station, time}` → vertical profile |
| `POST /dashboard/layers` | Context layers |
| `POST /dashboard/thresholds` | Thresholds; `{"reload": true}` reloads the file |
| `POST /dashboard/weather` | Live weather (`sources`: frost / metno / openmeteo, `force`) |

### Dashboard extra layers

| Method & path | Description |
|---|---|
| `POST /dashboard/extras` | Availability of movement, pollution and Wflow layers (with reasons) |
| `POST /dashboard/movement/init` | `{projectName, res?, layer?, rebuild?}` → `meta`, `frame_count`, `layers`, `rebuilt`, `reason` |
| `GET /dashboard/movement/mask`, `GET /dashboard/movement/frame/{i}` | Mask (`uint8`), frame *i* (`int16` u, v, depth) |
| `POST /dashboard/pollution/init`, `POST /dashboard/pollution/frame` | WAQ concentration + HYD velocity per cell for the *Pollutant spread* layer |
| `POST /dashboard/wflow/init` | `{projectName, flowName?, res?, rebuild?}` → variables, grid, times, scenarios, velocity info, `version` |
| `GET /dashboard/wflow/{mask,rivers}`, `GET /dashboard/wflow/geometry/{kind}` | Viewer grid mask, river segments, geometry |
| `GET /dashboard/wflow/frame/{var}/{i}` | Variable values at step *i* |
| `GET /dashboard/wflow/stat/{var}/{stat}` | `max \| mean \| sum \| tmax \| above` (`threshold=`), range in `X-Stat-Min/Max` |
| `GET /dashboard/wflow/velocity/{i}` | Surface-flow velocity at step *i* (`float16` (2, Nv)) |
| `GET /dashboard/wflow3d/{terrain,scene}`, `GET /dashboard/wflow3d/series/{river_id}` | *Wflow 3D* layer: elevation, outlet hydrograph and rainfall, time series at a river cell |

Binary responses are gzip-compressed when accepted; their URLs carry `v=<cache version>`.

The modelling tools use further routers (`data`, `grid`, `hyd`, `waq`, `sim`, `calibration`, `flow`,
`movement`, `process`, `project`). See `/docs` in development.

---

## Thresholds and alerts

Thresholds are defined in `backend/src/dashboard_thresholds.json` and can be edited by administrators in
**Settings → Alert thresholds**:

```json
{
  "substances": {
    "EColi": { "unit": "MPN/m³", "medium": 100, "high": 500 },
    "OXY":   { "unit": "mg/L", "direction": "below", "medium": 6, "high": 4 }
  },
  "physics": {
    "surface_temperature": { "unit": "°C", "medium": 16, "high": 18 },
    "current_speed":       { "unit": "m/s", "medium": 0.5, "high": 1.0 }
  }
}
```

- Keys under `substances` are WAQ substance names without the `mesh2d_` prefix; matching substances get a
  status bar, threshold markers and alerts automatically.
- `"direction": "below"` is for indicators where low values are bad (e.g. dissolved oxygen).
- **The shipped values are illustrative.** Set them to the applicable regulations, in model units.

---

## Extending the platform

A feature is a **module** of three parts (backend functions, router, frontend page), connected through
**two registration points**.

### 1. Add a Workspace tool

**Backend**: `backend/app/services/compare_functions.py` (pure computation) and `compare_router.py`:

```python
from fastapi import APIRouter, Depends
from services import functions, compare_functions as cf

router = APIRouter(prefix="/compare", tags=["compare"])

@router.post("/run")
def run(body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    # plain `def`: FastAPI runs it in a worker thread, so heavy work never blocks other users
    project, _ = functions.project_definer(body.get("projectName"), user)
    return {"status": "ok", "content": cf.compare(project, body)}
```

Register it in `backend/app/main.py` by adding `compare_router.router` to `protected_routers` (every
router there requires a signed-in user). If the route only reads results, add its path to
`_READ_PREFIXES` / `_READ_ROUTES` in `functions.py` so viewers may call it.

**Frontend**: add `frontend/src/htmls/compare.html`, `frontend/src/services/compare.js` and, if needed,
`frontend/src/styles/compare.css`. Inside the iframe, reuse:

- `jsonLoader('compare/run', {...})`: API call;
- `getUser()`: current user/project (via the `GET_USER` message);
- `signalSender('showOverlay', 'Running…')` / `signalSender('hideOverlay')`: busy overlay;
- `window.parent.postMessage({type: 'addMapWidget', content: {id: 'compare-map', title: 'Map'}}, '*')`;
- `window.parent.postMessage({type: 'refreshDashboard'}, '*')` after new results are written.

**Register** the tool in `frontend/src/services/toolRegistry.js`:

```js
{ id: 'compare', title: 'Scenario Comparison', url: '/src_frontend/htmls/compare.html', w: 12, h: 10, icon: 'chart' }
```

### 2. Surface results on the Overview

| Goal | Where |
|---|---|
| New pipeline step | `project_inventory()` in `dashboard_functions.py` |
| New KPI | `summarize()`; card colour in `KPI_TONES` |
| New alert indicator | A key in `dashboard_thresholds.json` |
| New HYD map/station variable | `HYD_MAP_VARS` / `HYD_HIS_VARS` in `dashboard_results.py` |
| New context layer | `build_layers()` + `LAYER_DEFS` in `dashboardMap.js` (`<project>/GIS/*.geojson` is automatic) |

### 3. Add an animated map layer with a settings panel

1. Write a class with `init()`, `setTime(iso)`, `legend()`, `show()`, `hide()`, `destroy()` and,
   optionally, `renderSettings(el, ctx)`, `status()`, `setPlaying(on)`.
2. For particles, reuse `ParticleField` (`setGrid(...)`, then `setFrame({u, v})`).
3. Build the settings UI with `dashboardLayerSettings.js` (`ui.*`, `bindSettings()`, `loadSettings()`, `saveSettings()`).
4. Declare the layer in `LAYER_DEFS` with `extra: true` and register it in `dashboardManager.init()`
   with `this.map.registerExtra(key, onToggle, onSettings)`.

### Conventions

- **Backend**: routers parse the request, authenticate and call `*_functions.py`. Module outputs go to
  `<project>/output/<MODULE>/`. Use `logging`, not `print()`.
  - **Never block the event loop.** A route that reads datasets or rasters, processes files, calls
    another service, hashes a password or sends e-mail is a plain `def` route
    (`body: dict = Depends(functions.json_body)`), or an `async def` route that wraps that work in
    `await run_in_threadpool(...)` (when it also needs `await`, e.g. `async with lock`).
  - **Work that runs for minutes or hours** (simulations, optimisation) gets its own thread
    (`calibration_router._start_thread`), not `BackgroundTasks`, which would hold a thread-pool slot.
    Solver runs lease cores through `cpu_slots`.
  - **Writers of the same file run one at a time**: wrap them in `functions.path_lock(<file or folder>)`,
    because two requests in worker threads would otherwise overwrite each other's output.
  - **Read large variables with dask reductions** (`dask.compute(var.min(), var.max())`,
    `da.isnan(v).all(axis=...)`), never `.values` / `.compute()` on a whole 3-D variable.
  - Open result datasets through `app.state.dataset_manager` (HYD/WAQ tools) or
    `dashboard_results._open` (dashboard); both keep a cache.
  - **Paths from request values**: build them with `functions.safe_join(base, *parts)` (403 when the result
    leaves `base`), not with `os.path.join`.
  - **Zip archives** (uploads and downloads from external services): always `functions.safe_extract(zip_path,
    dest)`, never `ZipFile.extractall`. It raises `functions.UnsafeArchive`.
- **Frontend**: each tool is an independent iframe that talks to the shell only through `postMessage`;
  new message types go in `updateComponent()` in `mainManager.js`.
  - Text from users, uploaded files, model files or other people's projects (project, scenario, file,
    column, substance names, units, descriptions) goes into HTML only through `escapeHtml()` from
    `commonFunctions.js` – or set it with `textContent`. Do not add inline `<script>` or `onclick=` code
    (it blocks a strict Content-Security-Policy).
- **Styling**: use the tokens in `theme.css` (`--panel`, `--accent`, `--sev-*`, …).

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Environment variable PROJECT_DES is not set` | Create `.env` (see [Configuration](#configuration)). |
| `Redis is required … but not reachable` / `'NoneType' object has no attribute 'lock'` | Start Redis and check `REDIS_URL`. |
| `ModuleNotFoundError: No module named 'msvcrt'` on Linux | Old `cpu_slots.py`: `msvcrt` must be imported only inside the Windows branch of `_locked()`. |
| A simulation does not start on Linux | The solvers are Windows executables (`.exe` / `.bat`); run the server on Windows. |
| The whole site freezes while one user works | A heavy step runs directly in an `async def` route. Find it in the *Slow request* lines of `app.log` and move it to a worker thread (see [Conventions](#conventions)). |
| 401 *Not authenticated* in a tool | The session expired; sign in again. |
| 403 *Read-only account (viewer)* | The account or the share is read-only. |
| 403 *Cross-site request blocked* | The page was opened from an address not in `ALLOWED_ORIGINS` / `PUBLIC_URL`. |
| 413 *Upload too large* | Raise `MAX_UPLOAD_MB` (and the proxy limit). |
| *Zip file refused: …* | The archive is larger than `MAX_UNZIP_MB` when unpacked, has more than `MAX_UNZIP_FILES` files, a suspicious compression ratio, or paths with `..` / absolute paths / links. Repack it or raise the limit. |
| 429 *Too many failed attempts* / *Too many access requests* | Wait 15 min (sign-in) or 1 h (access requests); limits: `LOGIN_MAX_FAILS`, `REGISTER_PER_HOUR`, `FORGOT_PER_HOUR`. |
| *Request access* is missing on the sign-in page (production) | `SELF_REGISTRATION` is `false` by default in production; invite users on `/admin` or set it to `true`. |
| Something is blocked after setting `CSP_ENFORCE` | Read the console message (F12): add the missing host to the policy or move inline code into a `.js` file. |
| A data-download tool fails immediately | The external service URL (`NVE_URL`, `MET_ProstAPI_URL`, …) is not set. |
| Grid Generation shows no lakes | `backend/src/lakes_database.zip` is missing. |
| Lake list is outdated after replacing the shapefiles | Delete `backend/data/lakes_cache/`; it is rebuilt on the next request. |
| Runs stay *waiting* | All solver cores or the user's job slots are busy (`SOLVER_CORE_BUDGET`, `MAX_JOBS_PER_USER`). |
| Extra layer greyed out | Hover it to see the reason (no HYD map with `ucx/ucy`, non-WGS84 grid, no Wflow output). |
| No particles visible | Open ⚙ and read the status line; for Wflow, run **Force rebuild** once. |
| Profile returns *empty* | The station is not in the selected source, or the WAQ his file has no layers. |
| Changes not visible | Ctrl+F5 in the browser; restart the server after backend changes. |

---

## Changelog

### Unreleased (dev)

- **Multi-user operation**: session sign-in with an SQLite user database (Argon2id), roles
  admin/user/viewer, invitations, access requests, password reset, `/admin` page, audit log,
  `tools/manage_users.py`. Replaces HTTP Basic Auth with `allowed_users.json`.
- **Project sharing** (view/edit) and read-only sample projects (`PUBLIC_PROJECTS`).
- **Resource control**: server-wide solver core pool with fair queueing, per-user job limit, storage quotas.
- **Security**: security headers, origin check, upload limit, path-traversal guard, production error
  hiding, `/health`.
- **Dashboard**: live weather, *Pollutant spread (WAQ)* and *Wflow 3D* layers, auto-update.
- **Performance and stability** (before going to the server):
  - More than 40 routes no longer block the event loop: sign-in and password routes (Argon2), e-mail,
    DEM / stream / catchment processing, river clipping, lake database, calibration evaluation and
    comparison, `.hyd` / NetCDF / boundary reading, station lists from MET and NVE, Visualization vectors
    and thermocline, dashboard station series.
  - National lake database and the lake lists (`lakes.json`, `lakes_name.json`) built once per server in
    `data/lakes_cache/` instead of once per project; projects no longer get a `lakes/` folder.
  - `layerCounter` and `checkVariables` read each variable once with dask (about 4× and 3× faster on
    opening a project); the thermocline reads one cell column instead of the whole variable.
  - LRU caches for open datasets (`DatasetManager`, dashboard `_open`); larger thread pool; dask threads
    limited in the web process.
  - Map tiles cached by the browser (`Cache-Control`, versioned URLs); temporary grid uploads deleted.
  - Pure ASGI security middleware; `uvicorn[standard]`; unused packages removed; `requirements-dev.txt`.
  - `path_lock`: writers of the same file run one at a time.
  - Fixed: `cpu_slots.py` imported `msvcrt` on every OS; `encoding_detect` returned `ascii` (writing æøå
    failed) or guessed wrong when special characters appeared late in a file; `REQUIRE_REDIS` now defaults
    to `true`.
- **Security hardening (before going public)**:
  - `functions.safe_extract` for all zip archives (uploads, ERA5 / weather downloads): limits on unpacked size,
    file count and compression ratio; rejects `..` / absolute paths and symbolic links (zip bombs).
  - `functions.safe_join`; path-traversal guard extended to more request keys (`project`, `model`, `station`,
    `source`, `layer`, …).
  - Upload limit also enforced on chunked bodies (bytes actually received).
  - `Content-Security-Policy` (enforced baseline + strict Report-Only policy).
  - Frontend: `escapeHtml()` for names coming from users, uploads, model files and shared projects
    (stored XSS).
  - Login lockout per account **and** IP; rate limits on password reset and access requests;
    self-registration off by default in production.
  - README sections *Backup and restore* and *Security and incident response*.
- **Docs**: README rewritten for the current structure; user manual updated.

### Dashboard UI v2: layer settings and particles (2026-11)

- Floating, resizable settings panels for *Flow movement (HYD)* and *Wflow results*; closing a panel hides its layer.
- Movement: resolution and layer rebuild, depth-labelled layers, background raster, particle controls, cursor read-out.
- Wflow: scenario selector, simultaneous river and grid variables, statistic modes, surface-flow particles.
- Shared `dashboardParticles.js` and `dashboardLayerSettings.js`; new movement/Wflow binary endpoints.
- Caches reused and rebuilt only on change; unified HYD layer convention; versioned Wflow data URLs.
- Fixed: inverted movement layer index, Wflow rebuild with automatic resolution, velocity failure aborting
  the viewer cache, movement frames read directly from `frames.npy`, particles on an unsized map.

### Dashboard UI v1 (2026-11)

- Dark operational dashboard focused on HYD/WAQ results; sidebar from `toolRegistry.js`; tools as Workspace
  widgets; movement and Wflow map layers; `/dashboard/*` API; threshold file.

---

## Contributing

1. Branch from `dev` (`git checkout -b feature/<name>`).
2. Follow the module conventions in [Extending the platform](#extending-the-platform).
3. Test with a real project and with the `demo` sample project, as `user` and as `viewer`.
4. Open a pull request against `dev` with a short description and screenshots of UI changes.