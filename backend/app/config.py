"""
Platform configuration
ENV=development : local machine (http://localhost:8000, cookies do not require HTTPS)
ENV=production  : real server behind an HTTPS reverse proxy (Caddy / Nginx) – SECRET_KEY, PUBLIC_URL and Redis are required
All default paths derive from PROJECT_DES (repository root); each one can be overridden.
"""
import os, socket, secrets, logging, anyio, dask
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from dotenv import load_dotenv

# Repository root = the clone this file belongs to (backend/app/config.py -> ../..)
REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
# .env is read ONLY from inside this clone (backend/app/.env, backend/.env, <repo>/.env - first one found),
# never from a parent folder: a second clone must not pick up the .env (and the folders) of another clone
DOTENV_PATH = next((p for p in (os.path.join(REPO_ROOT, "backend", "app", ".env"), os.path.join(REPO_ROOT, "backend", ".env"),
    os.path.join(REPO_ROOT, ".env")) if os.path.isfile(p)), None)
if DOTENV_PATH: load_dotenv(DOTENV_PATH)

def _env(name: str, default=None, required: bool = False):
    v = os.getenv(name)
    v = v.strip() if isinstance(v, str) else v
    if not v:
        if required: raise RuntimeError(f"Environment variable '{name}' is not set.")
        return default
    return v

def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    return default if v is None else v.lower() in ("1", "true", "yes", "on")

def _path(name: str, default: str) -> str:
    return os.path.normpath(_env(name, default))

# ============== Environment ================
env_mode = (_env("ENV", "development") or "development").lower()
if env_mode not in ("development", "production"):
    raise RuntimeError("ENV must be 'development' or 'production'")
IS_PROD = env_mode == "production"

# ============== Folders ================
# PROJECT_DES (optional): repository root; default = the clone this file belongs to
PROJECT_DES = os.path.normpath(_env("PROJECT_DES", REPO_ROOT))
_SAME_CLONE = os.path.normcase(os.path.realpath(PROJECT_DES)) == os.path.normcase(os.path.realpath(REPO_ROOT))
PROJECT_ROOT = _path("PROJECT_ROOT", os.path.join(PROJECT_DES, "backend/projects"))
SOURCE_BACKEND = _path("SOURCE_BACKEND", os.path.join(PROJECT_DES, "backend/src"))
SOURCE_FRONTEND = _path("SOURCE_FRONTEND", os.path.join(PROJECT_DES, "frontend/src"))
DELFT_PATH = _path("DELFT_PATH", os.path.join(PROJECT_DES, "backend/softs"))
WFLOW_PATH = _path("WFLOW_PATH", os.path.join(PROJECT_DES, "backend/softs/wflow 1.0.2"))
WHITEBOX_DIR = _path("WHITEBOX_DIR", os.path.join(PROJECT_DES, "backend/softs/whitebox"))
DATA_DIR = _path("DATA_DIR", os.path.join(PROJECT_DES, "backend/data"))          # user database, logs
LOG_DIR = _path("LOG_DIR", os.path.join(DATA_DIR, "logs"))
AUTH_DB = _path("AUTH_DB", os.path.join(DATA_DIR, "auth.sqlite3"))
# Only used to import the legacy accounts ONCE (python backend/tools/manage_users.py import-json)
ALLOWED_USERS = _path("ALLOWED_USERS", os.path.join(PROJECT_DES, "backend/allowed_users.json"))
for _d in (PROJECT_ROOT, DATA_DIR, LOG_DIR):
    os.makedirs(_d, exist_ok=True)

# CPU cores shared by ALL solvers of ALL users (services/cpu_slots.py). Runs that do not fit wait in a queue,
# and the cores are shared fairly between the users who are running or waiting.
SOLVER_CORE_BUDGET = int(_env("SOLVER_CORE_BUDGET", "0"))
SOLVER_RESERVED_CORES = int(_env("SOLVER_RESERVED_CORES", "0"))
HYD_THREADS = int(_env("HYD_THREADS", "4"))
WAQ_THREADS = int(_env("WAQ_THREADS", "1"))
WFLOW_THREADS = int(_env("WFLOW_THREADS", "2"))          # Julia threads of one Wflow run (JULIA_NUM_THREADS)
# Max simulation jobs (HYD run, WAQ run, calibration batch, Wflow run) one user may have running or waiting
MAX_JOBS_PER_USER = int(_env("MAX_JOBS_PER_USER", "3"))
# Worker threads for `def` routes / run_in_threadpool (anyio default: 40) and dask threads inside the web process
THREADPOOL_SIZE = int(_env("THREADPOOL_SIZE", "64"))
DASK_WORKERS = int(_env("DASK_WORKERS", "4"))

# ============== Web / security ================
PUBLIC_URL = (_env("PUBLIC_URL", "http://localhost:8000", required=IS_PROD) or "").rstrip("/")
# Secret key (encrypts credentials.json, ...): required in production; in development it is generated once
# and stored in DATA_DIR/.secret_key so it survives restarts
def _dev_secret() -> str:
    p = os.path.join(DATA_DIR, ".secret_key")
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f: f.write(secrets.token_urlsafe(48))
    with open(p, encoding="utf-8") as f: return f.read().strip()
SECRET_KEY = _env("SECRET_KEY", required=IS_PROD) or _dev_secret()
COOKIE_NAME = _env("COOKIE_NAME", "fjord_session")
COOKIE_SECURE = _bool("COOKIE_SECURE", IS_PROD)            # True: cookie is only sent over HTTPS
SESSION_HOURS = int(_env("SESSION_HOURS", "12"))           # expires after N idle hours
SESSION_MAX_DAYS = int(_env("SESSION_MAX_DAYS", "14"))     # at most N days, even when used continuously
INVITE_HOURS = int(_env("INVITE_HOURS", "72"))
RESET_HOURS = int(_env("RESET_HOURS", "2"))
LOGIN_MAX_FAILS = int(_env("LOGIN_MAX_FAILS", "5"))        # N failures within 15 min -> locked for 15 min
MAX_UPLOAD_MB = int(_env("MAX_UPLOAD_MB", "200"))
# Zip archives: limits AFTER decompression (protects the disk against "zip bombs")
MAX_UNZIP_MB = int(_env("MAX_UNZIP_MB", "4096"))
MAX_UNZIP_FILES = int(_env("MAX_UNZIP_FILES", "20000"))
MAX_UNZIP_RATIO = int(_env("MAX_UNZIP_RATIO", "200"))      # uncompressed / compressed size of one member
# Content-Security-Policy. CSP_ENFORCE = the policy browsers apply; CSP_REPORT_ONLY = a stricter policy that is only
# reported in the browser console (test it, then move it to CSP_ENFORCE). Empty string = header not sent.
_CDN = "https://cdn.jsdelivr.net https://unpkg.com https://cdn.plot.ly https://cdnjs.cloudflare.com"
CSP_ENFORCE = _env("CSP_ENFORCE", "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'")
CSP_REPORT_ONLY = _env("CSP_REPORT_ONLY", "default-src 'self'; "
    f"script-src 'self' {_CDN}; style-src 'self' 'unsafe-inline' {_CDN} https://fonts.googleapis.com; "
    "font-src 'self' data: https://fonts.gstatic.com; img-src 'self' data: blob: https:; "
    "connect-src 'self' https:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; "
    "frame-ancestors 'self'; form-action 'self'")
FORGOT_PER_HOUR = int(_env("FORGOT_PER_HOUR", "5"))
REGISTER_PER_HOUR = int(_env("REGISTER_PER_HOUR", "3"))
_origins = [o.strip().rstrip("/") for o in (_env("ALLOWED_ORIGINS", "") or "").split(",") if o.strip()]
ALLOWED_ORIGINS = _origins or ([PUBLIC_URL] if IS_PROD else [PUBLIC_URL, "http://localhost:8000", "http://127.0.0.1:8000"])
_hosts = [h.strip() for h in (_env("ALLOWED_HOSTS", "") or "").split(",") if h.strip()]
ALLOWED_HOSTS = _hosts or ([urlparse(PUBLIC_URL).hostname, "localhost", "127.0.0.1"] if IS_PROD else ["*"])
# Send error details to the browser? (production: generic message + error id only; details go to the log)
SHOW_ERROR_DETAILS = _bool("SHOW_ERROR_DETAILS", not IS_PROD)
SELF_REGISTRATION = _bool("SELF_REGISTRATION", not IS_PROD)
# Role of NEW accounts (self-registration, and invitations that do not choose a role): 'viewer' = read only.
# Administrators raise the role on the /admin page when a user needs to create, change or run models.
DEFAULT_ROLE = (_env("DEFAULT_ROLE", "viewer") or "viewer").lower()
if DEFAULT_ROLE not in ("viewer", "user"): raise RuntimeError("DEFAULT_ROLE must be 'viewer' or 'user'")
# Sample projects visible to EVERY signed-in user, read only (administrators may edit them).
# Folders directly under PROJECT_ROOT (e.g. PROJECT_ROOT/demo), referenced as "public:<name>".
PUBLIC_PROJECTS = [p.strip() for p in (_env("PUBLIC_PROJECTS", "demo") or "").split(",") if p.strip()]       # "Request access" button (account waits for admin approval)

# Max simulation processes (D-Flow FM, DELWAQ, Wflow) running at once on the server – above it, new runs are refused
MAX_SOLVER_PROCESSES = int(_env("MAX_SOLVER_PROCESSES", str(max(1, (os.cpu_count() or 4) // 2))))

# Storage quota per user = size of PROJECT_ROOT/<user> (own projects; a shared project counts for its owner).
# 0 = unlimited. Administrators are unlimited unless a quota is set for them on the /admin page (per-user override).
USER_QUOTA_GB = float(_env("USER_QUOTA_GB", "0"))
QUOTA_WARN_PERCENT = float(_env("QUOTA_WARN_PERCENT", "90"))    # warning banner from this share of the quota

# ============== E-mail (SMTP) – not configured: invite / reset links are shown to the admin to send manually ================
SMTP_HOST = _env("SMTP_HOST")
SMTP_PORT = int(_env("SMTP_PORT", "587"))
SMTP_USER = _env("SMTP_USER")
SMTP_PASSWORD = _env("SMTP_PASSWORD")
SMTP_FROM = _env("SMTP_FROM", SMTP_USER or "no-reply@localhost")
SMTP_TLS = _bool("SMTP_TLS", True)                          # STARTTLS (port 587)
SMTP_SSL = _bool("SMTP_SSL", False)                         # implicit SSL (port 465)
ADMIN_EMAILS = [e.strip() for e in (_env("ADMIN_EMAILS", "") or "").split(",") if e.strip()]
# Who viewers contact to get more rights (shown in the app and in e-mails). Empty = the first ADMIN_EMAILS address.
SUPPORT_CONTACT = _env("SUPPORT_CONTACT") or (ADMIN_EMAILS[0] if ADMIN_EMAILS else "")
ROLE_UPGRADE_HINT = ("Your account is a viewer (read only): you can look at results but not create, change or run models. "
    "Contact the developer" + (f" ({SUPPORT_CONTACT})" if SUPPORT_CONTACT else "") + " to change your role.")

# ============== Redis ================
REDIS_URL = _env("REDIS_URL", "redis://localhost:6379/0")
REQUIRE_REDIS = _bool("REQUIRE_REDIS", True)          # many routes use Redis locks / hashes directly

# ============== Logging (rotating file + console) ================
def setup_logging():
    from logging.handlers import RotatingFileHandler
    root = logging.getLogger()
    if getattr(root, "_fjord_configured", False): return
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root.setLevel((_env("LOG_LEVEL", "INFO") or "INFO").upper())
    fh = RotatingFileHandler(os.path.join(LOG_DIR, "app.log"), maxBytes=10_000_000, backupCount=10, encoding="utf-8")
    fh.setFormatter(fmt); root.addHandler(fh)
    sh = logging.StreamHandler(); sh.setFormatter(fmt); root.addHandler(sh)
    root._fjord_configured = True

setup_logging()
log = logging.getLogger("fjord")

# ============== Redis Client ================
def check_redis_running(url: str = REDIS_URL, timeout=1):
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname or "localhost", u.port or 6379), timeout=timeout): return True
    except OSError: return False

# ============== Lifespan ================
@asynccontextmanager
async def lifespan(app):
    from redis.asyncio import Redis
    from services import auth_store, dataset_manager
    auth_store.init_db()
    anyio.to_thread.current_default_thread_limiter().total_tokens = THREADPOOL_SIZE
    dask.config.set(scheduler="threads", num_workers=DASK_WORKERS)
    app.state.dataset_manager = dataset_manager.DatasetManager()
    app.state.env, app.state.project_cache = env_mode, {}
    app.state.redis = None
    if check_redis_running():
        try: app.state.redis = Redis.from_url(REDIS_URL, decode_responses=False)
        except Exception as e: log.error("Failed to initialise Redis: %s", e)
    if app.state.redis is None:
        if REQUIRE_REDIS: raise RuntimeError(f"Redis is required (REQUIRE_REDIS) but not reachable at {REDIS_URL}")
        log.warning("Redis server is not running - using in-memory caches only.")
    log.info("HydroAI Platform started (ENV=%s, PUBLIC_URL=%s)", env_mode, PUBLIC_URL)
    log.info("Code: %s | .env: %s | PROJECT_ROOT: %s | DATA_DIR: %s | SOURCE_FRONTEND: %s",
        REPO_ROOT, DOTENV_PATH or "(none - environment variables only)", PROJECT_ROOT, DATA_DIR, SOURCE_FRONTEND)
    if not _SAME_CLONE:
        log.warning("PROJECT_DES (%s) is NOT the folder this code runs from (%s): projects, user accounts and "
            "frontend files come from that other folder. Remove PROJECT_DES from .env / the system environment "
            "variables (or set it to this folder) unless this is intended.", PROJECT_DES, REPO_ROOT)
    yield
    try:
        app.state.dataset_manager.close()
        if app.state.redis: await app.state.redis.close()
    except Exception as e: log.error("Shutdown error: %s", e)
