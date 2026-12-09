import os, json, chardet, asyncio, stat, time, re, shapely, threading, glob, zipfile
import shutil, base64, signal, subprocess, gc, logging, contextvars, secrets as _secrets
from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import Response
from redis.asyncio.lock import Lock
from scipy.spatial import KDTree
from scipy.ndimage import distance_transform_edt, gaussian_filter
from config import PROJECT_ROOT, COOKIE_NAME, SHOW_ERROR_DETAILS, \
    MAX_SOLVER_PROCESSES, PUBLIC_PROJECTS, DATA_DIR, MAX_JOBS_PER_USER, ROLE_UPGRADE_HINT, \
    MAX_UNZIP_MB, MAX_UNZIP_FILES, MAX_UNZIP_RATIO
from uuid import uuid4
from shapely.geometry import Polygon, MultiPolygon, Point
import numpy as np, xarray as xr, pandas as pd
import geopandas as gpd, dask, dask.array as da
from geopandas.array import GeometryArray
from services import constants, cpu_slots
from zoneinfo import available_timezones, ZoneInfo
from functools import lru_cache
from datetime import datetime, timezone
from typing import Sequence, overload

variablesNames, units = constants.VARIABLES_NAME, constants.UNITS

_CURRENT_REQUEST: "contextvars.ContextVar[Request | None]" = contextvars.ContextVar("fjord_request", default=None)
_SKIP_PREFIXES = ("posix/", "right/", "SystemV/", "US/", "Etc/")
_SKIP_EXACT = {
    "Factory", "localtime", "GMT", "GMT+0", "GMT-0", "GMT0", "Greenwich", "Universal", "UCT", "Zulu",
}
MENU_FLAGS = ('spatial_map', 'single_layer', 'multi_layer', 'hide_map')
_PATH_LOCKS: dict = {}
_PATH_LOCKS_GUARD = threading.Lock()
_log = logging.getLogger("fjord")
# safe project names
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
SHARE_SEP = ":"          # a shared project is referenced as "<owner>:<project>" (":" is never part of a folder name)
PUBLIC_OWNER = "public"  # sample projects: "public:<name>" -> PROJECT_ROOT/<name>, read only except for administrators
_LABEL_BAD = re.compile(r"[^A-Za-z0-9_.\-]+")


def safe_join(base: str, *parts) -> str:
    """os.path.join that refuses to leave `base` (403)."""
    base_real = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base_real, *[str(p) for p in parts]))
    if os.path.commonpath([base_real, target]) != base_real:
        raise HTTPException(status_code=403, detail="Path not allowed")
    return target

class UnsafeArchive(ValueError):
    """Zip archive refused by safe_extract (too large, too many files, suspicious compression, bad paths)."""

def safe_extract(zip_path: str, dest: str, max_mb: int = MAX_UNZIP_MB, max_files: int = MAX_UNZIP_FILES) -> list[str]:
    """Extract a zip archive with limits checked BEFORE writing anything:
    total uncompressed size, number of members, compression ratio per member (zip bombs), absolute / '..' / drive paths,
    and symbolic links. Members are streamed and the real number of written bytes is counted as well (the sizes in
    the archive header can lie). Returns the extracted file paths."""
    dest_real = os.path.realpath(dest)
    os.makedirs(dest_real, exist_ok=True)
    limit = max_mb * 1024 * 1024
    with zipfile.ZipFile(zip_path) as zf:
        members = zf.infolist()
        if len(members) > max_files: raise UnsafeArchive(f"Archive has too many files (max {max_files}).")
        if sum(m.file_size for m in members) > limit: raise UnsafeArchive(f"Archive is too large when unpacked (max {max_mb} MB).")
        for m in members:
            name = m.filename.replace("\\", "/")
            if "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name) or ".." in name.split("/"):
                raise UnsafeArchive(f"Invalid path in archive: {m.filename!r}")
            if (m.external_attr >> 16) & 0o170000 == 0o120000: raise UnsafeArchive(f"Symbolic link in archive: {m.filename!r}")
            if m.compress_size and m.file_size / m.compress_size > MAX_UNZIP_RATIO and m.file_size > 10 * 1024 * 1024:
                raise UnsafeArchive(f"Suspicious compression ratio in archive member {m.filename!r}.")
        written, out = 0, []
        for m in members:
            target = os.path.realpath(os.path.join(dest_real, m.filename))
            if os.path.commonpath([dest_real, target]) != dest_real: raise UnsafeArchive(f"Invalid path in archive: {m.filename!r}")
            if m.is_dir(): os.makedirs(target, exist_ok=True); continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as dst:
                while chunk := src.read(1024 * 1024):
                    written += len(chunk)
                    if written > limit: raise UnsafeArchive(f"Archive is too large when unpacked (max {max_mb} MB).")
                    dst.write(chunk)
            out.append(target)
    return out

def path_lock(path: str) -> "threading.RLock":
    """One re-entrant lock per file / folder: requests that write the same output run one after the other
    (they used to be serialised by blocking the event loop; in worker threads they would overwrite each other)."""
    key = os.path.normcase(os.path.abspath(path))
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.RLock())

def encoding_detect(file_path: str) -> str:
    """Encoding that decodes the WHOLE file: UTF-8 when possible (fast C decoder), else chardet's guess around the
    first non-UTF-8 byte when it is confident, else cp1252 (Windows / Norwegian text), else latin-1 (never fails)."""
    if not os.path.isfile(file_path): return 'utf-8'
    with open(file_path, 'rb') as f: raw = f.read()
    try:
        raw.decode('utf-8'); return 'utf-8'
    except UnicodeDecodeError as e:
        guess = chardet.detect(raw[max(0, e.start - 32768): e.start + 32768])
    enc = guess.get('encoding') if (guess.get('confidence') or 0) >= 0.5 else None
    for cand in (enc, 'cp1252'):
        if not cand: continue
        try:
            raw.decode(cand); return cand
        except (UnicodeDecodeError, LookupError): pass
    return 'latin-1'

# log files shown in the page
# A browser <textarea> with several MB of text freezes the page, and reading a big file inside an async route blocks
# every other request: routes call these helpers with run_in_threadpool and only ever send the END of a log.
def read_log_tail(log_path: str, max_bytes: int = constants.LOG_LOAD_MAX_BYTES) -> str:
    """The last `max_bytes` of a log file, starting at a whole line ('' when the file does not exist)."""
    if not os.path.isfile(log_path): return ""
    size = os.path.getsize(log_path)
    if max_bytes == None: max_bytes = size
    with open(log_path, "rb") as f:
        f.seek(max(0, size - max_bytes)); data = f.read()
    if size > max_bytes:
        if b"\n" in data: data = data[data.index(b"\n") + 1:]
        data = f"… first {(size - len(data)) / 1e6:.1f} MB of the log not shown …\n".encode() + data
    return data.decode("utf-8", errors="replace")

def log_delta(log_path: str, offset: int, complete_lines: bool = False) -> dict:
    """New log text since byte `offset`, at most LOG_TAIL_MAX_BYTES (older text is skipped, not sent).
    offset < 0 : only the last -offset bytes (attach to a long log / reload the end of a log).
    offset > file size : the file was recreated -> read from the start, 'reset' = True.
    complete_lines : keep an unfinished last line for the next call (the writer may still be writing it)."""
    if not os.path.isfile(log_path): return {"lines": [], "offset": 0, "reset": offset > 0}
    size = os.path.getsize(log_path); reset = offset > size; skip_partial = offset < 0
    if offset < 0: offset = max(0, size + offset)
    if reset: offset = 0
    skipped = 0
    if size - offset > constants.LOG_TAIL_MAX_BYTES:                       # far behind: jump to the end
        skipped = size - constants.LOG_TAIL_MAX_BYTES - offset
        offset, skip_partial = size - constants.LOG_TAIL_MAX_BYTES, True
    with open(log_path, "rb") as f:
        f.seek(offset); data = f.read(constants.LOG_TAIL_MAX_BYTES)
    new_offset = offset + len(data)
    if complete_lines:
        cut = data.rfind(b"\n") + 1
        data, new_offset = data[:cut], offset + cut
    if skip_partial and offset > 0 and b"\n" in data: data = data[data.index(b"\n") + 1:]   # drop the cut line
    lines = data.decode("utf-8", errors="replace").splitlines()
    if skipped: lines.insert(0, f"… {skipped / 1e6:.1f} MB of log skipped …")
    return {"lines": lines, "offset": new_offset, "reset": reset}

@lru_cache(maxsize=1)
def _all_timezones() -> list[str]:
    return [name for name in sorted(available_timezones())
        if not name.startswith(_SKIP_PREFIXES) and name not in _SKIP_EXACT]
_ALL_TZ = sorted(_all_timezones())

class AppError(Exception):
    """Route error -> answered as JSON {"status": "error", "message", "error_id"} with HTTP status `code`."""
    def __init__(self, where: str, message: str, code: int = 500, error_id: str = ""):
        super().__init__(message)
        self.where, self.message, self.code, self.error_id = where, message, code, error_id

def log_error(where: str, e: Exception) -> str:
    """Log the error with its traceback; return a short id that matches the message the user sees."""
    error_id = _secrets.token_hex(4)
    if not isinstance(e, BaseException): e = Exception(str(e))       # some callers pass a string instead of an exception
    _log.error("%s [%s]: %s", where, error_id, e, exc_info=(type(e), e, e.__traceback__))
    return error_id

def error(where: str, e: Exception, code: int = 500):
    """Call inside a route's except block: logs, then RAISES AppError. (It used to return a JSONResponse that
    no route returned, so the browser received `null` with status 200 instead of an error.)"""
    if isinstance(e, HTTPException): raise e               # 400/401/403… raised on purpose: keep as is
    error_id = log_error(where, e)
    msg = f"Error: {e}" if (SHOW_ERROR_DETAILS or code < 500) else f"Internal error (id {error_id}). Please contact the administrator."
    raise AppError(where, msg, code, error_id)

def encode_array(arr: np.ndarray) -> str:
    arr = arr.astype(np.float32)
    return base64.b64encode(arr.tobytes()).decode()

def decode_array(b64_str: str, shape, dtype=np.float32) -> np.ndarray:
    arr = np.frombuffer(base64.b64decode(b64_str), dtype=dtype)
    return arr.reshape(shape)

# authentication (cookie session)
def current_user(request: Request):
    """Signed-in user (services.auth_store.User) or None; cached on request.state."""
    if hasattr(request.state, "user"): return request.state.user
    from services import auth_store
    request.state.user = auth_store.session_user(request.cookies.get(COOKIE_NAME))
    return request.state.user

# ---- Path-traversal guard---------------------
# Many routes join user-supplied names (fileName, flowName, folder, logFile, waqName, mapPath …) onto project paths.
# Instead of checking each route, basic_auth (run for every protected route) rejects any such value that could leave
# the project folder: a '..' segment, an absolute path / drive letter, or a NUL byte. Sub-folders ('flows/x') stay allowed.
_PATH_KEY = re.compile(r"(name|file|folder|path|dir|type|key|project|model|models|scenario|station|catchment|mdu|forcing"
    r"|output|calibration|source|layer|soil|dtm|grid|flow|var|kind)$", re.I)
_SKIP_KEYS = {"projectname", "oldname", "newname", "oldproject", "newproject", "username", "full_name", "fullname"}

def _unsafe_path_value(v: str) -> bool:
    s = v.replace("\\", "/")
    return ("\x00" in s or s.startswith("/") or re.match(r"^[A-Za-z]:/", s) is not None or ".." in s.split("/"))

def _find_unsafe(obj, key: str = "") -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            bad = _find_unsafe(v, str(k))
            if bad: return bad
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            bad = _find_unsafe(v, key)
            if bad: return bad
    elif isinstance(obj, str) and key and key.lower() not in _SKIP_KEYS and _PATH_KEY.search(key) and _unsafe_path_value(obj):
        return key
    return None

async def check_path_params(request: Request) -> None:
    """400 when a path-like parameter (query, path, JSON body or form field) tries to escape its folder."""
    sources = [dict(request.query_params), dict(request.path_params)]
    ctype = request.headers.get("content-type", "")
    if request.method in ("POST", "PUT", "PATCH"):
        try:
            if ctype.startswith("application/json"): sources.append(await request.json())
            elif ctype.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
                sources.append({k: v for k, v in (await request.form()).items() if isinstance(v, str)})
        except Exception: pass                                  # malformed body: the route reports it
    for src in sources:
        bad = _find_unsafe(src)
        if bad: raise HTTPException(status_code=400, detail=f"Invalid value for '{bad}' (path not allowed).")

class RawJSON(str):
    """Text that is already JSON (e.g. gdf.to_json()) - json_response() inserts it as-is."""

def json_response(payload, status_code: int = 200) -> Response:
    """Like JSONResponse, but RawJSON parts are inserted without json.loads + json.dumps again. For large GeoJSON
    (grids, GIS layers) this halves the work and keeps the Python lock (GIL) free for other requests much longer."""
    def enc(o):
        if isinstance(o, RawJSON): return str(o)
        if isinstance(o, dict): return "{" + ",".join(json.dumps(str(k)) + ":" + enc(v) for k, v in o.items()) + "}"
        if isinstance(o, (list, tuple)): return "[" + ",".join(enc(v) for v in o) + "]"
        return json.dumps(o, default=str, allow_nan=False)
    return Response(enc(payload), media_type="application/json", status_code=status_code)

async def json_body(request: Request) -> dict:
    """JSON body as a dependency, so a route can be a plain `def` (FastAPI runs it in a worker thread and the
    event loop stays free for other users) instead of `async def` + `await request.json()`."""
    try: return await request.json()
    except Exception: raise HTTPException(status_code=400, detail="Invalid JSON body")

async def basic_auth(request: Request) -> str:
    """Keeps the OLD NAME so ~180 routes need no change: returns the session's username, 401 when not signed in.
    (Previously: HTTP Basic + allowed_users.json.)  Async on purpose: the request is stored in a context variable
    that project_definer() reads to enforce read-only access to shared projects."""
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    if not user.can_write and is_write_request(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=READ_ONLY_ACCOUNT_MSG)
    await check_path_params(request)
    _CURRENT_REQUEST.set(request)
    return user.username

READ_ONLY_ACCOUNT_MSG = ROLE_UPGRADE_HINT          # viewer account: contact the developer to change the role
READ_ONLY_SHARE_MSG = ("Read-only shared project (view access). Copy it to your own projects "
    "(Create HYD Scenario -> Copy) to change or run it."
)
# Read-only API: POST endpoints that only read results (dashboard, Visualization, status checks…).
# Viewers and users with a 'view' share may call these; every other POST/PUT/DELETE counts as a write.
_READ_PREFIXES = ("/dashboard/", "/auth/", "/auth_check", "/get_", "/load_", "/check_", "/calibration_log_tail", "/plot_station")
_READ_ROUTES = {"/setup_database", "/select_project", "/select_meshes", "/select_thermocline", "/process_data",
    "/initiate_options", "/check_condition", "/init_movement", "/close_movement", "/load_general_dynamic",
    "/load_vector_dynamic", "/init_source", "/unstructure_grid_plot"
}

def is_write_request(request: Request | None) -> bool:
    if request is None or request.method in ("GET", "HEAD", "OPTIONS"): return False
    path = request.url.path
    return not (path in _READ_ROUTES or path.startswith(_READ_PREFIXES))

def require_admin(request: Request) -> str:
    user = current_user(request)
    if user is None: raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    if not user.is_admin: raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator only")
    return user.username

def context_label(label) -> str:
    """File-name safe label for a context file (Wflow scenario name, uploaded file name ...)."""
    label = _LABEL_BAD.sub("_", os.path.splitext(os.path.basename(str(label or "")))[0]).strip("._")
    return label[:80] or "default"

def context_file(project_name: str, base: str, label, ext: str) -> str:
    """Path of <project>/others/<base>__<label><ext> (folder created). One file per scenario, so a new
    Wflow scenario / depth upload no longer overwrites the previous one."""
    other_dir = os.path.join(PROJECT_ROOT, project_name, "others")
    os.makedirs(other_dir, exist_ok=True)
    return os.path.join(other_dir, f"{base}__{context_label(label)}{ext}")

def remove_context_files(project_name: str, label) -> None:
    """Delete the context files of one scenario (e.g. when the Wflow scenario is deleted)."""
    other_dir = os.path.join(PROJECT_ROOT, project_name, "others")
    if not os.path.isdir(other_dir): return
    suffix = f"__{context_label(label)}"
    for f in os.listdir(other_dir):
        if os.path.splitext(f)[0].endswith(suffix): safe_remove(os.path.join(other_dir, f))

def can_read_path(first: str, second: str, username: str) -> bool:
    """May `username` read PROJECT_ROOT/<first>/<second>/…? (raw paths used in tile URLs)
    first = owner and second = project, or first = a sample project folder."""
    if first in PUBLIC_PROJECTS: return True                        # sample project: everyone may read
    u = current_user(_CURRENT_REQUEST.get()) if _CURRENT_REQUEST.get() is not None else None
    if first == username or (u is not None and u.is_admin): return True
    from services import auth_store
    return auth_store.share_access(first, second, username) is not None

def public_refs() -> list[str]:
    """References of the sample projects that exist on disk, e.g. ['public:demo']."""
    return [f"{PUBLIC_OWNER}{SHARE_SEP}{p}" for p in PUBLIC_PROJECTS if os.path.isdir(os.path.join(PROJECT_ROOT, p))]

def safe_project_name(name) -> str:
    """Valid project name: no path characters, not '.'/'..', at most 100 characters. 400 otherwise."""
    if name is None: raise HTTPException(status_code=400, detail="Project name is required")
    name = str(name).strip()
    if "/" in name: name = name.rstrip("/").split("/")[-1]     # legacy "user/project" form -> keep the project name only
    if name in (".", "..") or name.startswith(".") or len(name) > 100 or _BAD_NAME.search(name):
        raise HTTPException(status_code=400, detail="Invalid project name")
    return name

def split_project_ref(ref, username: str) -> tuple[str, str]:
    """'<owner>:<project>' or '<project>' -> (owner, project); both validated."""
    ref = "" if ref is None else str(ref).strip()
    if SHARE_SEP in ref:
        owner, project = ref.split(SHARE_SEP, 1)
        owner = owner.strip().lower()
        if not owner or owner in (".", "..") or _BAD_NAME.search(owner) or len(owner) > 64:
            raise HTTPException(status_code=400, detail="Invalid project owner")
        return owner, safe_project_name(project)
    return username, safe_project_name(ref)

def can_edit_project(request: Request | None, project_ref, username: str) -> bool:
    """May the signed-in user CHANGE this project (save settings, rebuild shared viewer caches, run...)?
    - viewer accounts: never;
    - sample project ('public:<name>', legacy account 'admin'): administrators only;
    - own project: yes; shared project: only with an 'edit' share."""
    u = current_user(request) if request is not None else None
    if u is None or not u.can_write: return False
    name = "" if project_ref is None else str(project_ref).strip().strip("/")
    if "/" in name: name = name.split("/")[-1]
    owner, project = split_project_ref(name, username)
    if owner == PUBLIC_OWNER or username == "admin": return bool(u.is_admin)
    if owner == username: return True
    from services import auth_store
    return auth_store.share_access(owner, project, username) == "edit"

def _require_project_dir(path: str, ref) -> None:
    """404 when PROJECT_ROOT/<path> is not an existing project folder."""
    if not os.path.isdir(os.path.join(PROJECT_ROOT, path)):
        raise HTTPException(status_code=404, detail=f"Project '{ref}' does not exist.\n"
            "Create a new project or open an existing one first.")

def project_definer(old_name, username='admin', for_copy: bool = False, must_exist: bool = True):
    """'<owner>/<project>' path relative to PROJECT_ROOT (legacy account 'admin' -> shared demo project).
    - own project: '<project>' (or '<username>:<project>')
    - shared project: '<owner>:<project>' -> allowed only when shared with `username`; a 'view' share
      refuses write requests (403). The real path must stay inside the owner's folder (no '../').
    - sample project: 'public:<name>' -> PROJECT_ROOT/<name>; everyone may read it, only administrators may change it
      (for_copy=True: reading it - or a project shared with 'view' access - as the SOURCE of a copy into the user's own folder is allowed).
    - must_exist=True (default): the project folder must already exist (404 otherwise), so no route silently creates a
      project - e.g. a download log for a project that was never created. Only the routes that CREATE a project
      (setup_new_project, copy_project, save_scenario_calibration, finish_calibration) pass must_exist=False.
    Raises 400 / 403 / 404 HTTPException."""
    if username == 'admin': new_name = 'demo'
    else:
        if old_name == '': owner, project = username, ''
        else: owner, project = split_project_ref(old_name, username)
        if owner == PUBLIC_OWNER:
            if project not in PUBLIC_PROJECTS:
                raise HTTPException(status_code=404, detail=f"Sample project '{project}' not found")
            req = _CURRENT_REQUEST.get()
            user = current_user(req) if req is not None else None
            if is_write_request(req) and not for_copy and not (user is not None and user.is_admin):
                raise HTTPException(status_code=403, detail="The sample project is read-only. "
                    "Copy it to your own projects to make changes."
                )
            if must_exist: _require_project_dir(project, old_name)
            return project, f'{project}/{uuid4()}'
        if owner != username:
            from services import auth_store
            access = auth_store.share_access(owner, project, username)
            if access is None:
                raise HTTPException(status_code=403, detail=f"Project '{owner}:{project}' is not shared with you")
            # for_copy: a 'view' share may still be the SOURCE of a copy into the user's own folder
            # (copy_project checks that the target is the user's own project)
            if access == 'view' and is_write_request(_CURRENT_REQUEST.get()) and not for_copy:
                raise HTTPException(status_code=403, detail=READ_ONLY_SHARE_MSG)
        owner_dir = os.path.realpath(os.path.join(PROJECT_ROOT, owner))
        target = os.path.realpath(os.path.join(owner_dir, project))
        if os.path.commonpath([owner_dir, target]) != owner_dir:
            raise HTTPException(status_code=403, detail="Forbidden project path")
        new_name = f'{owner}/{project}'.rstrip('/')
        if not project:                         # '' = the user's own folder: only for listing projects
            if is_write_request(_CURRENT_REQUEST.get()):
                raise HTTPException(status_code=400, detail="No project selected. Create a new project or open an existing one first.")
        elif must_exist: _require_project_dir(new_name, old_name)
        # The source of a copy does not grow: the TARGET (the user's own folder) is checked by its own project_definer call
        if not for_copy: _storage_guard(owner, username)
    name_id = f'{new_name}/{uuid4()}'
    return new_name, name_id

def _storage_guard(owner: str, username: str) -> None:
    """Storage quota of the project OWNER: 507 for routes that add data when it is full; deleting refreshes the size."""
    req = _CURRENT_REQUEST.get()
    if req is None or not is_write_request(req): return
    from services import storage
    path = req.url.path
    if "delete" in path or path.startswith("/reset_"): storage.invalidate(owner); return
    if not storage.is_growth_route(path): return
    if owner == username:
        user = current_user(req); is_admin = bool(user and user.is_admin)
    else:
        from services import auth_store
        o = auth_store.get_user(owner); is_admin = bool(o and o.is_admin)
    storage.check(owner, is_admin, viewer=username)

# per-user view state of other people's projects
def _viewer_of_other(project_path: str):
    """The signed-in user when `project_path` (relative to PROJECT_ROOT) is a sample project or a project shared
    with them - i.e. not their own; None otherwise (own project, administrators on samples, no request)."""
    req = _CURRENT_REQUEST.get()
    user = current_user(req) if req is not None else None
    if user is None or user.username == 'admin': return None
    owner = project_path.split('/')[0] if '/' in project_path else PUBLIC_OWNER
    if owner == user.username or (owner == PUBLIC_OWNER and user.is_admin): return None
    return user

def user_config_path(project_path: str) -> str:
    """config.json that stores the selected WAQ scenario (+ scanned variables) of a project.
    Owners (and administrators on sample projects) use the project's own output/config/config.json. Anyone else
    - sample or shared project - gets a private copy under DATA_DIR/user_state/<user>/, so choosing another WAQ
    scenario does not change what other users see. The copy starts from the project's current config."""
    base = os.path.join(PROJECT_ROOT, project_path, 'output', 'config', 'config.json')
    user = _viewer_of_other(project_path)
    if user is None: return base
    path = os.path.join(DATA_DIR, 'user_state', user.username, project_path.replace('/', '__'), 'config.json')
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(base) and os.path.getsize(base) > 0: shutil.copyfile(base, path)
    return path

def cache_key(project_path: str) -> str:
    """Key of the Redis hash / in-memory project cache: per user for sample and shared projects (see user_config_path)."""
    user = _viewer_of_other(project_path)
    return project_path if user is None else f"{project_path}#{user.username}"

def require_owner(project_path: str, username: str):
    """Deleting / renaming / copying INTO a project is for its owner only (not for users it is shared with)."""
    if username != 'admin' and project_path.split('/')[0] != username:
        raise HTTPException(status_code=403, detail="Only the owner of the project can do this")

def project_reader(user_name, project_name):
    output_dir = os.path.join(PROJECT_ROOT, user_name, project_name, 'output')
    hyd_dir, waq_dir = os.path.join(output_dir, 'HYD'), os.path.join(output_dir, 'WAQ')
    hyd_files = [f for f in os.listdir(hyd_dir) if f.endswith(".zarr")]
    current_params = sorted(hyd_files, key=lambda x: not x.endswith('_his.zarr'))
    current_params.extend(['', '']) # Make sure there are at least 2 positions
    if not current_params[0] or not current_params[1]:
        raise ValueError(f"Project '{project_name}' does not contain enough HYD configuration files.")
    config_path = user_config_path(os.path.join(user_name, project_name).replace(os.sep, '/').strip('/'))
    waq_name, waq_model = '', ''
    if os.path.exists(config_path):
        with open(config_path, 'r', encoding=encoding_detect(config_path)) as f:
            config = json.load(f)
        waq_model, waq_name = config.get("model_type", ''), config.get("model_name", '')
        if waq_name != '':
            current_params[2], current_params[3] = f"{waq_name}_his.zarr", f"{waq_name}_map.zarr"
        else: current_params[2], current_params[3] = '', ''
    else:
        if os.path.exists(waq_dir):
            waq_files = [f for f in os.listdir(waq_dir) if f.endswith(".zarr")]
            waq_names = list(dict.fromkeys(file.rsplit("_", 1)[0] for file in waq_files))
            if len(waq_names) > 0:
                waq_name = waq_names[0]
                temp_path = os.path.join(waq_dir, f"{waq_name}.json")
                if os.path.exists(temp_path):
                    with open(temp_path, 'r', encoding=encoding_detect(temp_path)) as f:
                        config = json.load(f)
                    waq_model = config.get("model_type", '')
                temp_files = [f for f in waq_files if waq_name in f]
                temp_files = sorted(temp_files, key=lambda x: not x.endswith('_his.zarr'))
                current_params[2:4] = temp_files
    return {"current_project": project_name, "waq_name": waq_name, 
        "current_params": current_params, "waq_model": waq_model}

def time_zone_get(time_zone:str, count:int):
    result, n = [], 0; q_lower = time_zone.strip().lower()
    if not q_lower: return _ALL_TZ[:count]
    for name in _ALL_TZ:
        if q_lower in name.lower():
            result.append(name); n += 1
            if n > count: break
    return sorted(result)

@overload
def local_to_utc(local_time: pd.Series, tz_name: str) -> pd.Series: ...
@overload
def local_to_utc(local_time: str | datetime | pd.Timestamp, tz_name: str) -> datetime: ...
def local_to_utc(local_time, tz_name: str) -> datetime | pd.Series | pd.Timestamp:
    tz = ZoneInfo(tz_name)
    # Series
    if isinstance(local_time, pd.Series):
        s = local_time.copy()
        if not pd.api.types.is_datetime64_any_dtype(s):
            s = pd.to_datetime(s, errors="coerce")
        if s.dt.tz is None: aware = s.dt.tz_localize(tz, ambiguous="NaT", nonexistent="shift_forward")
        else: aware = s.dt.tz_convert(tz)
        return aware.dt.tz_convert("UTC")
    # Scalar
    if isinstance(local_time, str): local = datetime.fromisoformat(local_time)
    else: local = local_time
    if local.tzinfo is None: local = local.replace(tzinfo=tz)
    else: local = local.astimezone(tz)
    return local.astimezone(timezone.utc)

@overload
def utc_to_local(utc_time: pd.Series, tz_name: str, fmt: str = ...) -> list[str]: ...
@overload
def utc_to_local(utc_time: pd.DatetimeIndex, tz_name: str, fmt: str = ...) -> list[str]: ...
@overload
def utc_to_local(utc_time: str | int | float | datetime, tz_name: str, fmt: str = ...) -> str: ...
@overload
def utc_to_local(utc_time: pd.Index, tz_name: str, fmt: str = ...) -> list[str]: ...
def utc_to_local(utc_time, tz_name: str, fmt: str="%Y-%m-%d %H:%M:%S") -> str | list[str]:
    if isinstance(utc_time, pd.Series):
        if utc_time.empty: return []
        if pd.api.types.is_numeric_dtype(utc_time):
            s = pd.to_datetime(utc_time, unit="s", utc=True)
        else: s = pd.to_datetime(utc_time, utc=True)
        return s.dt.tz_convert(tz_name).dt.strftime(fmt).tolist()
    if isinstance(utc_time, pd.DatetimeIndex):
        if utc_time.empty: return []
        idx = utc_time
        if idx.tz is None: idx = idx.tz_localize("UTC")
        else: idx = idx.tz_convert("UTC")
        return idx.tz_convert(tz_name).strftime(fmt).tolist()
    if isinstance(utc_time, (int, float)):
        ts = pd.Timestamp(utc_time, unit="s", tz="UTC")
    else: 
        ts = pd.Timestamp(utc_time)
        if ts.tzinfo is None: ts = ts.tz_localize("UTC")
        else: ts = ts.tz_convert("UTC")
    return ts.tz_convert(tz_name).strftime(fmt)

def _on_rm_error(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception: pass

def replace_dir(src, dst, retries=10, delay=1.0):
    last_err = None
    for _ in range(retries):
        try:
            safe_remove(dst, retries=1, delay=0)
            os.rename(src, dst); return
        except Exception as e:
            last_err = e; gc.collect(); time.sleep(delay)
    try:
        safe_remove(dst); shutil.copytree(src, dst); safe_remove(src)
    except Exception as e:
        raise RuntimeError(f"Cannot replace '{dst}': {e}") from last_err
    
def safe_remove(path, retries=10, delay=1):
    if not os.path.exists(path): return
    last_err = None
    for _ in range(retries):
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, onexc=_on_rm_error)
            else:
                os.chmod(path, stat.S_IWRITE)  # clear read-only
                os.remove(path)
            return
        except FileNotFoundError: return
        except (PermissionError, OSError) as e:
            last_err = e
            time.sleep(delay)
    raise Exception(f"Cannot delete path: {path}. Last error: {last_err}")

async def delete_process(processes, process_key, delay):
    await asyncio.sleep(delay)
    processes.pop(process_key, None)

def numberFormatter(arr: np.ndarray, decimals: int=2) -> np.ndarray:
    try:
        arr = np.asarray(arr, dtype=float)
        result = np.empty(arr.shape, dtype=object)
        finite_mask = np.isfinite(arr)
        abs_arr = np.abs(arr)
        # Make a mask for large numbers
        large_mask = finite_mask & (abs_arr >= 1)
        result[large_mask] = np.round(arr[large_mask], decimals)
        # Make a mask for small numbers
        small_mask = finite_mask & (abs_arr < 1) & (arr != 0)
        fmt = f"%.{decimals}e"
        result[small_mask] = [float(fmt % v) for v in arr[small_mask]]
        # Make a mask for zero
        zero_mask = finite_mask & (arr == 0)
        result[zero_mask] = 0.0
        # NaN -> None
        nan_mask = ~finite_mask; result[nan_mask] = None
        return np.reshape(result, arr.shape)
    except: return arr

def seconds_datetime(total_seconds: int) -> tuple:
    total_seconds = int(round(float(total_seconds)))
    days = total_seconds // 86400
    remainder = total_seconds % 86400
    hours = remainder // 3600
    minutes = (remainder % 3600) // 60
    seconds = remainder % 60
    return days, f"{hours:02d}:{minutes:02d}:{seconds:02d}"

def parse_float(s: str) -> float:
    return float(s.strip().lower().replace('d', 'e'))

async def auto_extend(lock: Lock, interval: int = 10):
    try:
        while True:
            await asyncio.sleep(interval)
            try:
                if not await lock.locked(): break
            except Exception: break
            try: await lock.extend(30)
            except Exception: break
    except asyncio.CancelledError: pass

def remove_readonly(func, path, excinfo):
    os.chmod(path, stat.S_IWRITE)
    func(path)

def append_log(log_path, text):
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8", errors="replace") as f:
        f.write(text.strip() + "\n")
        f.flush()

def interpolation_Z(grid_net: gpd.GeoDataFrame, x_coords: np.ndarray, y_coords: np.ndarray,
    z_values: np.ndarray, n_neighbors: int=2, geo_type: str='polygon') -> np.ndarray:
    gdf_known = gpd.GeoDataFrame(geometry=gpd.points_from_xy(x_coords, y_coords), crs = grid_net.crs)
    gdf_known = gdf_known.to_crs(gdf_known.estimate_utm_crs())
    gdf_points = grid_net.copy().to_crs(grid_net.estimate_utm_crs())
    if geo_type == 'polygon': gdf_points['geometry'] = gdf_points['geometry'].centroid
    tree = KDTree(list(zip(gdf_known['geometry'].x, gdf_known['geometry'].y)))
    dists, idx = tree.query(list(zip(gdf_points['geometry'].x, gdf_points['geometry'].y)), k = n_neighbors)
    weight = 1 / (dists + 1e-10)**2
    value = np.sum(weight * z_values[idx], axis=1)/np.sum(weight, axis=1)
    return numberFormatter(value)

def nodes_from_grid(grid: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    points = []
    for geometry in grid.geometry:
        if isinstance(geometry, Polygon): points.extend(geometry.exterior.coords)
        elif isinstance(geometry, MultiPolygon):
            for polygon in geometry.geoms:
                points.extend(polygon.exterior.coords)
    unique_points = list(set(points))
    points = gpd.GeoDataFrame(geometry=[shapely.geometry.Point(x, y) for x, y in unique_points], crs=grid.crs)
    return points

def unstructuredGridCreator(data_map: xr.Dataset) -> gpd.GeoDataFrame:
    # Use dask array to speed up, keep lazy-load
    if 'mesh2d_node_x' in data_map and 'mesh2d_node_y' in data_map:
        node_x = data_map['mesh2d_node_x'].data
        node_y = data_map['mesh2d_node_y'].data
        face_nodes = data_map['mesh2d_face_nodes'].data
    elif 'NetNode_x' in data_map and 'NetNode_y' in data_map:
        node_x = data_map['NetNode_x'].data
        node_y = data_map['NetNode_y'].data
        face_nodes = data_map['NetElemNode'].data
    else: return gpd.GeoDataFrame()
    coords = da.stack([node_x, node_y], axis=1)
    faces = xr.where(np.isnan(face_nodes), 0, face_nodes).astype(int)-1
    counts = da.sum(faces != -1, axis=1)
    if hasattr(coords, 'compute'): coords = coords.compute()
    if hasattr(faces, 'compute'): faces = faces.compute()
    if hasattr(counts, 'compute'): counts = counts.compute()
    # Compute to create polygons
    polygons = [shapely.geometry.Polygon(coords[face[:count]]) 
        for face, count in zip(faces, counts)]
    # Check coordinate reference system
    if 'projected_coordinate_system' in data_map:
        crs_code = data_map['projected_coordinate_system'].attrs.get('EPSG_code')
        # Convert to WGS84 if not already
        grid = gpd.GeoDataFrame(geometry=polygons, crs=crs_code).to_crs(epsg=4326)
    elif 'crs' in data_map:
        crs_wkt = data_map['crs'].attrs.get('crs_wkt')
        if crs_wkt: grid = gpd.GeoDataFrame(geometry=polygons, crs=crs_wkt).to_crs(epsg=4326)
        elif 'EPSG_code' in data_map['crs'].attrs:
            grid = gpd.GeoDataFrame(geometry=polygons, crs=data_map['crs'].attrs['EPSG_code']).to_crs(epsg=4326)
        else: grid = gpd.GeoDataFrame(geometry=polygons, crs="EPSG:4326")
    else: grid = gpd.GeoDataFrame(geometry=polygons, crs="EPSG:4326")
    return grid

def _net_file(input_dir: str) -> str:
    """Net file of the scenario: NetFile in FlowFM.mdu, otherwise the first UGRID *.nc in the input folder."""
    mdu = os.path.join(input_dir, "FlowFM.mdu")
    if os.path.exists(mdu):
        with open(mdu, 'r', encoding=encoding_detect(mdu)) as f:
            m = re.search(r'^\s*NetFile\s*=\s*([^#\s]+)', f.read(), re.M | re.I)
        if m and os.path.exists(p := os.path.normpath(os.path.join(input_dir, m.group(1)))): return p
    for p in sorted(glob.glob(os.path.join(input_dir, "*.nc"))):
        try:
            with xr.open_dataset(p) as ds:
                if 'mesh2d_face_nodes' in ds and 'mesh2d_node_x' in ds: return p
        except Exception: continue
    return ''

def source_in_grid(input_dir: str, lon, lat, min_depth=None):
    """Returns (lon, lat, note). The point is moved into the grid only when it lies OUTSIDE every cell
    (a point placed inside the grid is kept, even in a shallow cell)."""
    net = _net_file(input_dir)
    if not net: return lon, lat, ''
    try:
        with xr.open_dataset(net) as ds: info = grid_faces_info(ds.load())
        if info is None: return lon, lat, ''
        x, y = float(lon), float(lat); p = Point(x, y); d = _dist_m(info, x, y)
        if any(info["polys"][i].covers(p) for i in np.argsort(d)[:20]): return lon, lat, ''
        md = constants.SOURCE_MIN_DEPTH if min_depth in (None, '') else float(min_depth)
        r = snap_to_grid(info, x, y, md)
        if not r["moved"]:
            return lon, lat, (f"\n\nWARNING: the source lies {r['dist']:.0f} m outside the grid and no cell is closer than "
                f"{constants.SOURCE_MAX_SNAP:.0f} m. D-Flow FM will ignore it: move the point into the grid.")
        note = (f"\n\nNOTE: the source was outside the grid and was moved {r['dist']:.1f} m to the nearest cell"
            f" (depth {r['depth']:.1f} m): {r['lat']:.6f}, {r['lon']:.6f}.")
        if r["status"] == "snapped_shallow": note += f" No cell deeper than {md:g} m within {constants.SOURCE_MAX_SNAP:.0f} m."
        return f"{r['lon']:.8f}", f"{r['lat']:.8f}", note
    except Exception as e:
        return lon, lat, f"\n\nWARNING: the source could not be checked against the grid ({e})."

# Sources: bed level per cell and snapping a source point into the grid
def grid_faces_info(ds: xr.Dataset) -> dict | None:
    """Faces of a UGRID net file: polygons, centres, bed level (D-Flow FM BedlevType=3: lowest edge level,
    edge level = mean of its 2 nodes) and the shoreline level (highest node level). Coordinates as in the file."""
    if not {'mesh2d_node_x', 'mesh2d_node_y', 'mesh2d_face_nodes'} <= set(ds.variables): return None
    x = np.asarray(ds['mesh2d_node_x'].values, dtype=float); y = np.asarray(ds['mesh2d_node_y'].values, dtype=float)
    z = np.asarray(ds['mesh2d_node_z'].values, dtype=float) if 'mesh2d_node_z' in ds else None
    if z is not None: z = np.where(np.isfinite(z) & (z > -998), z, np.nan)
    fn = np.asarray(ds['mesh2d_face_nodes'].values, dtype=float)
    start = int(ds['mesh2d_face_nodes'].attrs.get('start_index', 1))
    polys, cx, cy, bed = [], [], [], []
    for row in fn:
        ids = row[np.isfinite(row) & (row >= start)].astype(int) - start
        if ids.size < 3: continue
        polys.append(Polygon(np.column_stack([x[ids], y[ids]])))
        cx.append(x[ids].mean()); cy.append(y[ids].mean())
        bed.append(np.nanmin(0.5 * (z[ids] + z[np.roll(ids, -1)])) if z is not None else np.nan)
    z_shore = float(np.nanmax(z)) if z is not None and np.isfinite(z).any() else np.nan
    return {"polys": polys, "cx": np.asarray(cx), "cy": np.asarray(cy), "bed": np.asarray(bed, dtype=float), "z_shore": z_shore}

def _dist_m(info: dict, lon: float, lat: float) -> np.ndarray:
    dx, dy = info["cx"] - lon, info["cy"] - lat
    if np.nanmax(np.abs(info["cx"])) <= 180 and np.nanmax(np.abs(info["cy"])) <= 90:   # lon/lat -> metres
        dx, dy = dx * 111320.0 * np.cos(np.radians(lat)), dy * 110540.0
    return np.hypot(dx, dy)

def snap_to_grid(info: dict, lon: float, lat: float, min_depth: float = constants.SOURCE_MIN_DEPTH,
    max_dist: float = constants.SOURCE_MAX_SNAP) -> dict:
    """Keeps the point if it lies in a cell at least `min_depth` deep (below the shoreline level);
    otherwise moves it to the centre of the nearest such cell within `max_dist` metres
    (no cell deep enough: nearest cell of any depth). Returns new lon/lat, distance, depth and status."""
    d = _dist_m(info, lon, lat); depth = info["z_shore"] - info["bed"]
    p = shapely.geometry.Point(lon, lat)
    cell = next((i for i in np.argsort(d)[:20] if info["polys"][i].covers(p)), None)
    deep = ~np.isfinite(depth) | (depth >= min_depth)
    if cell is not None and deep[cell]:
        return {"lon": lon, "lat": lat, "moved": False, "dist": 0.0, "depth": float(depth[cell]), "status": "inside"}
    cand = np.where(deep & (d <= max_dist))[0]
    status = "snapped"
    if cand.size == 0:
        cand, status = np.where(d <= max_dist)[0], "snapped_shallow"
    if cand.size == 0:
        return {"lon": lon, "lat": lat, "moved": False, "dist": float(d.min()), "depth": float("nan"),
            "status": "too_far" if cell is None else "inside_shallow"}
    i = int(cand[np.argmin(d[cand])])
    return {"lon": float(info["cx"][i]), "lat": float(info["cy"][i]), "moved": True,
        "dist": float(d[i]), "depth": float(depth[i]), "status": status}

def fileWriter(template_path: str, params: dict) -> str:
    # Open the file and read its contents
    with open(template_path, 'r', encoding=encoding_detect(template_path)) as file:
        file_content = file.read()
    # Replace placeholders with actual values
    for key, value in params.items():
        file_content = file_content.replace(f'{{{key}}}', str(value))
    # Adjust the structure
    lines, result = [], []
    for line in file_content.split('\n'):
        line_new = line.strip()
        if '#' in line_new or line_new.startswith('#'):
            if line.startswith('#'):
                lines.append((line, "", "")); continue
            elif line_new.startswith('#') and not line.startswith('#'):
                lines.append(("", "", line_new)); continue
            temp, right = line_new.split('#', 1)
            temp = temp.split('=')
            if len(temp) == 0: left = middle = ''
            elif len(temp) == 1: left = temp[0].strip(); middle = ''
            else: left, middle = temp[0].strip(), temp[1].strip()
            lines.append((left.strip(), "= " + middle.strip(), '  # ' + right.strip()))
        else:
            temp = line_new.split('=')
            if len(temp) <= 1: left = line_new; middle = right = ''
            else: left = temp[0].strip(); middle = '= ' + temp[1].strip(); right = ''
            lines.append((left.strip(), middle.strip(), right))
    max_left = max(len(left) for left, _, _ in lines if not left.startswith('#'))
    max_middle = max(len(middle) for _, middle, _ in lines)
    for left, middle, right in lines:
        if left != '' and middle == right == '': result.append(left.ljust(max_left))
        else: result.append(left.ljust(max_left) + middle.ljust(max_middle) + right)
    result = "\n".join(result)
    return result

def contentWriter(project_name: str, filename: str, 
    data: list, time_zone: str, content: str) -> tuple:
    try:
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        # Write weather.tim file
        tim_path = os.path.normpath(os.path.join(path, filename))
        with open(tim_path, 'w', encoding=encoding_detect(tim_path)) as f:
            for row in data:
                row[0] = int(local_to_utc(row[0], time_zone).timestamp()/60.0)
                temp = '  '.join([str(r) for r in row])
                f.write(f"{temp}\n")
        # Add weather data to FlowFM.ext file
        ext_path = os.path.normpath(os.path.join(path, "FlowFM.ext"))
        if os.path.exists(ext_path):
            with open(ext_path, 'r', encoding=encoding_detect(ext_path)) as f:
                update_content = f.read()
            parts = re.split(r'\n\s*\n', update_content)
            parts = [p.strip() for p in parts if p.strip()]
            if (any(filename in part for part in parts)): 
                index = parts.index([part for part in parts if filename in part][0])
                parts[index] = content
            else: parts.append(content)
            with open(ext_path, 'w', encoding=encoding_detect(ext_path)) as file:
                joined_parts = '\n\n'.join(parts)
                file.write(f"\n{joined_parts}\n")
        else:
            with open(ext_path, 'w', encoding=encoding_detect(ext_path)) as f:
                f.write(f"\n{content}\n")
        status, message = 'ok', "Data is saved successfully."
    except Exception as e:
        status, message = 'error', f"Error: {str(e)}"
    return status, message

def postProcess(directory: str) -> dict:
    try:
        parent_path = os.path.dirname(directory)
        output_folder = os.path.normpath(os.path.join(parent_path, 'output'))
        os.makedirs(output_folder, exist_ok=True)
        output_HYD_path = os.path.normpath(os.path.join(output_folder, 'HYD'))
        # Create the directory output_HYD_path
        if os.path.exists(output_HYD_path): shutil.rmtree(output_HYD_path, onerror=remove_readonly)
        os.makedirs(output_HYD_path, exist_ok=True)
        subdirs = [d for d in os.listdir(directory) if os.path.isdir(os.path.normpath(os.path.join(directory, d)))]
        if not subdirs: return {'status': 'error', 'message': f'No simulation output folders found: {subdirs}.'}
        # Copy folder DFM_DELWAQ to the parent directory
        DFM_DELWAQ_from = os.path.normpath(os.path.join(directory, 'DFM_DELWAQ'))
        DFM_DELWAQ_to = os.path.normpath(os.path.join(parent_path, 'DFM_DELWAQ'))
        if os.path.exists(DFM_DELWAQ_to): shutil.rmtree(DFM_DELWAQ_to, onerror=remove_readonly)
        if os.path.exists(DFM_DELWAQ_from):
            shutil.copytree(DFM_DELWAQ_from, DFM_DELWAQ_to)
            shutil.rmtree(DFM_DELWAQ_from, onexc=remove_readonly)
        # Copy files to the directory output
        DFM_OUTPUT_folder = os.path.normpath(os.path.join(directory, 'DFM_OUTPUT'))
        if not os.path.exists(DFM_OUTPUT_folder):
            return {'status': 'error', 'message': 'No output folder found'}
        select_files = ['FlowFM.dia', 'FlowFM_his.nc', 'FlowFM_map.nc']
        found_files = [f for f in os.listdir(DFM_OUTPUT_folder) if f in select_files]
        if len(found_files) == 0: 
            return {'status': 'error', 'message': 'No required files found in the output folder'}
        # Copy and Remove the outputs
        for f in found_files:
            src = os.path.normpath(os.path.join(DFM_OUTPUT_folder, f))
            # # Using .nc format
            # shutil.copy2(src, output_HYD_path)
            # Using .zarr format
            if f.endswith('.nc'):
                zarr_path = os.path.normpath(os.path.join(output_HYD_path, f.replace('.nc', '.zarr')))
                tmp_path = zarr_path + "_tmp"
                if os.path.exists(tmp_path): shutil.rmtree(tmp_path, onerror=remove_readonly)
                with xr.open_dataset(src, chunks='auto') as ds:
                    ds.to_zarr(tmp_path, mode='w', consolidated=True, compute=True)
                os.rename(tmp_path, zarr_path)
            else: shutil.copy2(src, output_HYD_path)
            safe_remove(src)
        # Clean DFM_OUTPUT folder
        if os.path.exists(DFM_OUTPUT_folder): shutil.rmtree(DFM_OUTPUT_folder, onerror=remove_readonly)
        return {'status': 'ok', 'message': 'Simulation completed successfully'}
    except Exception as e: return {'status': 'error', 'message': str(e)}

def kill_process(process):
    if not process: return {"status": "ok", "message": "No process to kill"}
    try:
        if process.poll() is not None: return {"status": "ok", "message": "Simulation stopped"}
        # Try terminate
        try:
            process.send_signal(signal.CTRL_BREAK_EVENT); process.wait(timeout=5)
            return {"status": "ok", "message": "Simulation stopped"}
        except Exception: pass
        try:
            process.terminate(); process.wait(timeout=5)
            return {"status": "ok", "message": "Simulation terminated."}
        except Exception: pass
        kill_process_tree(process.pid)              # Windows & Linux
        return {"status": "ok", "message": "Simulation force killed"}
    except Exception as e: return {"status": "error", "message": str(e)}

def checkVariables(data: xr.Dataset, variablesNames: str) -> bool:
    if variablesNames not in data.variables: return False
    var = data[variablesNames]
    if var.size == 0: return False # Empty variable
    # min and max in ONE streamed pass (no full array in memory); all-NaN -> min/max are NaN
    vmin, vmax = dask.compute(var.min(skipna=True), var.max(skipna=True))
    vmin, vmax = float(vmin), float(vmax)
    if np.isnan(vmin) or np.isnan(vmax): return False
    if vmin < -900 and vmax < -900: return False
    return bool(vmin != vmax)

def getVariablesNames(out_files: list, model_type: str='', filename: str='') -> dict:
    result = {}
    for data in out_files:
        if data is None: continue
        # This is a hydrodynamic his file
        if 'time' in data.sizes and any(k in data.sizes for k in ['stations', 'cross_section', 'source_sink']):
            print(f"- Checking Hydrodynamic Simulation: His file...")
            # Prepare data for hydrodynamic options
            result['hyd_obs'] = data.sizes['stations'] > 0 if ('stations' in data.sizes) else False
            result['cross_sections'] = False
            if 'cross_section' in data.sizes and data.sizes['cross_section'] > 0:
                x = da.unique(data['cross_section_geom_node_coordx'].data).compute()
                y = da.unique(data['cross_section_geom_node_coordy'].data).compute()
                if (x.shape[0] > 1 and y.shape[0] > 1): result['cross_sections'] = True
            result['sources'] = data.sizes['source_sink'] > 0 if ('source_sink' in data.sizes) else False
            # Prepare data for measured locations
            # 1. Observation points
            # 1.1. Hydrodynamics
            result['hyd_waterlevel'] = checkVariables(data, 'waterlevel')
            result['hyd_waterdepth'] = checkVariables(data, 'waterdepth')
            # 1.2. Meteorology
            result['hyd_total_heat_flux'] = checkVariables(data, 'Qtot')
            result['hyd_precipitation_rate'] = checkVariables(data, 'rain')
            result['hyd_wind_speed'] = checkVariables(data, 'wind')
            result['hyd_air_temperature'] = checkVariables(data, 'Tair')
            result['hyd_relative_humidity'] = checkVariables(data, 'rhum')
            result['hyd_solar_influx'] = checkVariables(data, 'Qsun')
            result['hyd_evaporative_heat_flux'] = checkVariables(data, 'Qeva')
            result['hyd_free_convection_evaporative_heat_flux'] = checkVariables(data, 'Qfreva')
            result['hyd_sensible_heat_flux'] = checkVariables(data, 'Qcon')
            result['hyd_free_convection_sensible_heat_flux'] = checkVariables(data, 'Qfrcon')
            result['hyd_long_wave_back_radiation'] = checkVariables(data, 'Qlong')
            result['hyd_cloudiness'] = checkVariables(data, 'clou')
            result['hyd_meteorology'] = True if (result['hyd_total_heat_flux'] or
                result['hyd_precipitation_rate'] or result['hyd_wind_speed'] or
                result['hyd_air_temperature'] or result['hyd_relative_humidity'] or
                result['hyd_solar_influx'] or result['hyd_evaporative_heat_flux'] or
                result['hyd_free_convection_evaporative_heat_flux'] or
                result['hyd_sensible_heat_flux'] or result['hyd_free_convection_sensible_heat_flux'] or
                result['hyd_long_wave_back_radiation'] or result['hyd_cloudiness']) else False
            # 2. Sources/Sinks Points
            if result['sources']:
                result['source_prescribed_discharge'] = checkVariables(data, 'source_sink_prescribed_discharge')
                result['source_prescribed_salinity'] = checkVariables(data, 'source_sink_prescribed_salinity_increment')
                result['source_prescribed_temperature'] = checkVariables(data, 'source_sink_prescribed_temperature_increment')
                result['source_current_discharge'] = checkVariables(data, 'source_sink_current_discharge')
                result['source_cumulative_volume'] = checkVariables(data, 'source_sink_cumulative_volume')
                result['source_average_discharge'] = checkVariables(data, 'source_sink_discharge_average')
            # 3. Cross sections
            if result['cross_sections']:
                result['cross_sections_velocity'] = checkVariables(data, 'cross_section_velocity')
                result['cross_sections_area'] = checkVariables(data, 'cross_section_area')
                result['cross_sections_discharge'] = checkVariables(data, 'cross_section_discharge')
                result['cross_sections_cumulative_discharge'] = checkVariables(data, 'cross_section_cumulative_discharge')
                result['cross_section_salt'] = checkVariables(data, 'cross_section_salt')
                result['cross_sections_cumulative_salt'] = checkVariables(data, 'cross_section_cumulative_salt')
                result['cross_section_temperature'] = checkVariables(data, 'cross_section_temperature')
                result['cross_section_cumulative_temperature'] = checkVariables(data, 'cross_section_cumulative_temperature')
                result['cross_section_contaminant'] = checkVariables(data, 'cross_section_Contaminant')
                result['cross_section_cumulative_contaminant'] = checkVariables(data, 'cross_section_cumulative_Contaminant')
            # 4. Hydrodynamic Water balance
            result['hyd_wb_total_volume'] = checkVariables(data, 'water_balance_total_volume')
            result['hyd_wb_storage'] = checkVariables(data, 'water_balance_storage')
            result['hyd_wb_inflow_boundaries'] = checkVariables(data, 'water_balance_boundaries_in')
            result['hyd_wb_outflow_boundaries'] = checkVariables(data, 'water_balance_boundaries_out')
            result['hyd_wb_total_boundaries'] = checkVariables(data, 'water_balance_boundaries_total')
            result['hyd_wb_total_precipitation'] = checkVariables(data, 'water_balance_precipitation_total')
            result['hyd_wb_total_evaporation'] = checkVariables(data, 'water_balance_evaporation')
            result['hyd_wb_source_sink'] = checkVariables(data, 'water_balance_source_sink')
            result['hyd_wb_inflow_groundwater'] = checkVariables(data, 'water_balance_groundwater_in')
            result['hyd_wb_outflow_groundwater'] = checkVariables(data, 'water_balance_groundwater_out')
            result['hyd_wb_total_groundwater'] = checkVariables(data, 'water_balance_groundwater_total')
            result['hyd_wb_ground_precipitation'] = checkVariables(data, 'water_balance_precipitation_on_ground')
            result['hyd_wb_volume_error'] = checkVariables(data, 'water_balance_volume_error')
            result['hyd_water_balance'] = True if (result['hyd_wb_total_volume'] or
                result['hyd_wb_inflow_boundaries'] or result['hyd_wb_outflow_boundaries'] or
                result['hyd_wb_total_boundaries'] or result['hyd_wb_total_precipitation'] or
                result['hyd_wb_total_evaporation'] or result['hyd_wb_source_sink'] or
                result['hyd_wb_inflow_groundwater'] or result['hyd_wb_outflow_groundwater'] or
                result['hyd_wb_total_groundwater'] or result['hyd_wb_ground_precipitation'] or
                result['hyd_wb_storage'] or result['hyd_wb_volume_error']) else False
        # This is a hydrodynamic map file
        elif ('time' in data.sizes and any(k in data.sizes for k in ['mesh2d_nNodes', 'mesh2d_nEdges'])):
            print(f"- Checking Hydrodynamic Simulation: Map file...")
            result['z_layers'] = checkVariables(data, 'mesh2d_layer_z')
            # Prepare data for thermocline parameters
            # 1. Thermocline
            result['thermocline_hyd'] = checkVariables(data, 'mesh2d_tem1')
            # 2. Spatial single layer hydrodynamic maps
            result['hyd_wl_dynamic'] = checkVariables(data, 'mesh2d_s1')
            result['hyd_wd_dynamic'] = checkVariables(data, 'mesh2d_waterdepth')
            result['single_layer'] = True if (result['hyd_wl_dynamic'] or result['hyd_wd_dynamic']) else False
            # 3. Spatial multi layer hydrodynamic maps
            result['spatial_salinity'] = checkVariables(data, 'mesh2d_sa1')
            result['spatial_contaminant'] = checkVariables(data, 'mesh2d_Contaminant')
            result['multi_layer'] = True if (result['thermocline_hyd'] or
                result['spatial_salinity'] or result['spatial_contaminant']) else False
            # 4. Spatial static maps
            result['waterdepth_static'] = checkVariables(data, 'mesh2d_waterdepth')
            result['spatial_static'] = True if (result['waterdepth_static']) else False
            result['spatial_map'] = True if (result['single_layer'] or result['multi_layer']) else False
            result['hide_map'] = result['spatial_map']
        # This is a water quality his file
        elif ('nTimesDlwq' in data.sizes and not any(k in data.sizes for k in ['mesh2d_nNodes', 'mesh2d_nEdges'])):
            print(f"- Checking Water Quality Simulation: His file...")
            variables = set(data.variables.keys()) - set(['nTimesDlwqBnd', 'station_name', 'station_x', 'station_y', 'station_z', 'nTimesDlwq'])
            result['waq_his'] = False
            # Prepare data for Physical option
            # 1. Conservative and Decaying Tracers
            if model_type == 'conservative-tracers':
                result['waq_his_conservative_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_conservative_selector'].append(item)
                if len(result['waq_his_conservative_selector']) > 0:
                    result['waq_his_conservative_decay'] = True
                    result['waq_his_conservative_decay_name'] = filename
                else:
                    result['waq_his_conservative_decay'] = False
                    result['waq_his_conservative_decay_name'] = 'Conservative and decaying tracers'
                result['waq_his'] = result['waq_his_conservative_decay']
            # 2. Suspended Sediment
            elif model_type == 'suspend-sediment':
                result['waq_his_suspended_sediment_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_suspended_sediment_selector'].append(item)
                if len(result['waq_his_suspended_sediment_selector']) > 0:
                    result['waq_his_suspended_sediment'] = True
                    result['waq_his_suspended_sediment_name'] = filename
                else:
                    result['waq_his_suspended_sediment'] = False
                    result['waq_his_suspended_sediment_name'] = 'Suspended Sediment (three fractions)'
                result['waq_his'] = result['waq_his_suspended_sediment']
            # Prepare data for Chemical option
            # 1. Simple Oxygen
            elif model_type == 'simple-oxygen':
                result['waq_his_simple_oxygen_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_simple_oxygen_selector'].append(item)
                if len(result['waq_his_simple_oxygen_selector']) > 0:
                    result['waq_his_simple_oxygen'] = True
                    result['waq_his_simple_oxygen_name'] = filename
                else:
                    result['waq_his_simple_oxygen'] = False
                    result['waq_his_simple_oxygen_name'] = 'Simple Oxygen'
                result['waq_his'] = result['waq_his_simple_oxygen']
            # 2. Oxygen and BOD (water phase only)
            elif model_type == 'oxygen-bod-water':
                result['waq_his_oxygen_bod_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_oxygen_bod_selector'].append(item)            
                if len(result['waq_his_oxygen_bod_selector']) > 0:
                    result['waq_his_oxygen_bod'] = True
                    result['waq_his_oxygen_bod_name'] = filename
                else:
                    result['waq_his_oxygen_bod'] = False
                    result['waq_his_oxygen_bod_name'] = 'Oxygen and BOD (water phase only)'
                result['waq_his'] = result['waq_his_oxygen_bod']
            # 3. Cadmium
            elif model_type == 'cadmium':
                result['waq_his_cadmium_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_cadmium_selector'].append(item)
                if len(result['waq_his_cadmium_selector']) > 0:
                    result['waq_his_cadmium'] = True
                    result['waq_his_cadmium_name'] = filename
                else:
                    result['waq_his_cadmium'] = False
                    result['waq_his_cadmium_name'] = 'Cadmium'
                result['waq_his'] = result['waq_his_cadmium']
            # 4. Eutrophication
            elif model_type == 'eutrophication':
                result['waq_his_eutrophication_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_eutrophication_selector'].append(item)
                if len(result['waq_his_eutrophication_selector']) > 0:
                    result['waq_his_eutrophication'] = True
                    result['waq_his_eutrophication_name'] = filename
                else:
                    result['waq_his_eutrophication'] = False
                    result['waq_his_eutrophication_name'] = 'Eutrophication'
                result['waq_his'] = result['waq_his_eutrophication']
            # 5. Trace Metals
            elif model_type == 'trace-metals':
                result['waq_his_trace_metals_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_trace_metals_selector'].append(item)
                if len(result['waq_his_trace_metals_selector']) > 0:
                    result['waq_his_trace_metals'] = True
                    result['waq_his_trace_metals_name'] = filename
                else:
                    result['waq_his_trace_metals'] = False
                    result['waq_his_trace_metals_name'] = 'Trace Metals'
                result['waq_his'] = result['waq_his_trace_metals']
            # Prepare data for Microbial option
            elif model_type == 'coliform':
                result['waq_his_coliform_selector'] = []
                for item in variables:
                    if checkVariables(data, item): result['waq_his_coliform_selector'].append(item)
                if len(result['waq_his_coliform_selector']) > 0:
                    result['waq_his_coliform'] = True
                    result['waq_his_coliform_name'] = filename
                else:
                    result['waq_his_coliform'] = False
                    result['waq_his_coliform_name'] = 'Coliform Bacteria'
                result['waq_his'] = result['waq_his_coliform']
            # Any other WAQ model (e.g. 'trwp-metals' = Metals for Tire and Road Wear Particles): generic group
            else:
                result['waq_his_other_selector'] = [item for item in variables if checkVariables(data, item)]
                result['waq_his_other'] = len(result['waq_his_other_selector']) > 0
                result['waq_his_other_name'] = filename if result['waq_his_other'] else 'Water Quality'
                result['waq_his'] = result['waq_his_other']
        # This is a water quality map file      
        elif ('nTimesDlwq' in data.sizes and any(k in data.sizes for k in ['mesh2d_nNodes', 'mesh2d_nEdges'])):
            print(f'- Checking Water Quality Simulation: Map file...')
            result['wq_map'] = result['thermocline_waq'] = False
            variables = set(data.variables.keys()) - set(['mesh2d', 'mesh2d_node_x', 'mesh2d_node_y', 'mesh2d_edge_x',
                'mesh2d_edge_y', 'mesh2d_face_x_bnd', 'mesh2d_face_y_bnd', 'mesh2d_edge_nodes', 'mesh2d_edge_faces',
                'mesh2d_face_nodes', 'mesh2d_layer_dlwq', 'nTimesDlwqBnd', 'mesh2d_face_x', 'mesh2d_face_y', 'nTimesDlwq'])
            # Prepare data for Physical option
            # 1. Conservative and Decaying Tracers
            if model_type == 'conservative-tracers':
                result['waq_map_conservative_selector'], result['waq_map_conservative_decay'] = [], False
                result['waq_map_conservative_decay_name'] = 'Conservative and decaying tracers'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item): 
                        elements_check = {x[0] for x in result['waq_map_conservative_selector']}
                        if item1 not in elements_check: result['waq_map_conservative_selector'].append(item1)
                result['waq_map_conservative_selector'] = list(dict.fromkeys(result['waq_map_conservative_selector']))
                if len(result['waq_map_conservative_selector']) > 0:
                    result['wq_map'] = result['waq_map_conservative_decay'] = result['thermocline_waq'] = True
                    result['waq_map_conservative_decay_name'] = filename
            # 2. Suspended Sediment
            elif model_type == 'suspend-sediment':
                result['waq_map_suspended_sediment_selector'], result['waq_map_suspended_sediment'] = [], False
                result['waq_map_suspended_sediment_name'] = 'Suspended sediment (three fractions)'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_suspended_sediment_selector']}
                        if item1 not in elements_check: result['waq_map_suspended_sediment_selector'].append(item1)
                result['waq_map_suspended_sediment_selector'] = list(dict.fromkeys(result['waq_map_suspended_sediment_selector']))
                if len(result['waq_map_suspended_sediment_selector']) > 0:
                    result['wq_map'] = result['waq_map_suspended_sediment'] = result['thermocline_waq'] = True
                    result['waq_map_suspended_sediment_name'] = filename
            # Prepare data for Chemical option
            # 1. Simple Oxygen
            elif model_type == 'simple-oxygen':
                result['waq_map_simple_oxygen_selector'], result['waq_map_simple_oxygen'] = [], False
                result['waq_map_simple_oxygen_name'] = 'Simple Oxygen'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_simple_oxygen_selector']}
                        if item1 not in elements_check: result['waq_map_simple_oxygen_selector'].append(item1)
                result['waq_map_simple_oxygen_selector'] = list(dict.fromkeys(result['waq_map_simple_oxygen_selector']))
                if len(result['waq_map_simple_oxygen_selector']) > 0:
                    result['wq_map'] = result['waq_map_simple_oxygen'] = result['thermocline_waq'] = True
                    result['waq_map_simple_oxygen_name'] = filename
            # 2. Oxygen and BOD (water phase only)
            elif model_type == 'oxygen-bod-water':
                result['waq_map_oxygen_bod_selector'], result['waq_map_oxygen_bod'] = [], False
                result['waq_map_oxygen_bod_name'] = 'Oxygen and BOD (water phase only)'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_oxygen_bod_selector']}
                        if item1 not in elements_check: result['waq_map_oxygen_bod_selector'].append(item1)
                result['waq_map_oxygen_bod_selector'] = list(dict.fromkeys(result['waq_map_oxygen_bod_selector']))
                if len(result['waq_map_oxygen_bod_selector']) > 0:  
                    result['wq_map'] = result['waq_map_oxygen_bod'] = result['thermocline_waq'] = True
                    result['waq_map_oxygen_bod_name'] = filename
            # 3. Cadmium
            elif model_type == 'cadmium':
                result['waq_map_cadmium_selector'], result['waq_map_cadmium'] = [], False
                result['waq_map_cadmium_name'] = 'Cadmium'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_cadmium_selector']}
                        if item1 not in elements_check: result['waq_map_cadmium_selector'].append(item1)
                result['waq_map_cadmium_selector'] = list(dict.fromkeys(result['waq_map_cadmium_selector']))
                if len(result['waq_map_cadmium_selector']) > 0:
                    result['wq_map'] = result['waq_map_cadmium'] = result['thermocline_waq'] = True
                    result['waq_map_cadmium_name'] = filename
            # 4. Eutrophication
            elif model_type == 'eutrophication':
                result['waq_map_eutrophication_selector'], result['waq_map_eutrophication'] = [], False
                result['waq_map_eutrophication_name'] = 'Eutrophication'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_eutrophication_selector']}
                        if item1 not in elements_check: result['waq_map_eutrophication_selector'].append(item1)
                result['waq_map_eutrophication_selector'] = list(dict.fromkeys(result['waq_map_eutrophication_selector']))
                if len(result['waq_map_eutrophication_selector']) > 0:
                    result['wq_map'] = result['waq_map_eutrophication'] = result['thermocline_waq'] = True
                    result['waq_map_eutrophication_name'] = filename
            # 5. Trace Metals
            elif model_type == 'trace-metals':
                result['waq_map_trace_metals_selector'], result['waq_map_trace_metals'] = [], False
                result['waq_map_trace_metals_name'] = 'Trace Metals'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x[0] for x in result['waq_map_trace_metals_selector']}
                        if item1 not in elements_check: result['waq_map_trace_metals_selector'].append(item1)
                result['waq_map_trace_metals_selector'] = list(dict.fromkeys(result['waq_map_trace_metals_selector']))
                if len(result['waq_map_trace_metals_selector']) > 0:
                    result['wq_map'] = result['waq_map_trace_metals'] = result['thermocline_waq'] = True
                    result['waq_map_trace_metals_name'] = filename
            # Prepare data for Microbial option
            elif model_type == 'coliform':
                result['waq_map_coliform_selector'], result['waq_map_coliform'] = [], False
                result['waq_map_coliform_name'] = 'Coliform Bacteria'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item):
                        elements_check = {x for x in result['waq_map_coliform_selector']}
                        if item1 not in elements_check: result['waq_map_coliform_selector'].append(item1)
                result['waq_map_coliform_selector'] = list(dict.fromkeys(result['waq_map_coliform_selector']))
                if len(result['waq_map_coliform_selector']) > 0:
                    result['wq_map'] = result['waq_map_coliform'] = result['thermocline_waq'] = True
                    result['waq_map_coliform_name'] = filename
            # Any other WAQ model (e.g. 'trwp-metals' = Metals for Tire and Road Wear Particles): generic group
            elif model_type not in ('conservative-tracers', 'suspend-sediment', 
                'simple-oxygen', 'oxygen-bod-water', 'cadmium', 'eutrophication', 'trace-metals'):
                result['waq_map_other_selector'], result['waq_map_other'] = [], False
                result['waq_map_other_name'] = 'Water Quality'
                for item in variables:
                    item1 = item.replace('mesh2d_', '').replace('2d_', '')
                    if checkVariables(data, item) and item1 not in result['waq_map_other_selector']:
                        result['waq_map_other_selector'].append(item1)
                if len(result['waq_map_other_selector']) > 0:
                    result['wq_map'] = result['waq_map_other'] = result['thermocline_waq'] = True
                    result['waq_map_other_name'] = filename
            # WAQ maps ADD menu entries: never switch off the HYD ones (was '=' -> a WAQ model without
            # recognised map variables hid Single Layer / Multiple Layer / Hide Maps entirely)
            for k in ('single_layer', 'multi_layer', 'spatial_map'): result[k] = bool(result.get(k)) or result['wq_map']
            result['hide_map'] = result['spatial_map']
    return result

def merge_config(hyd: dict, waq: dict) -> dict:
    """HYD + WAQ menu configuration. The menu flags are OR-ed: a WAQ scan must not hide the HYD maps."""
    result = {**hyd, **waq}
    for k in MENU_FLAGS: result[k] = bool(hyd.get(k)) or bool(waq.get(k))
    return result

def waq_layer_count(data_map: xr.Dataset) -> int:
    """Number of WAQ (sigma) layers of a DELWAQ map file."""
    if 'mesh2d_layer_dlwq' in data_map.variables: return int(data_map['mesh2d_layer_dlwq'].size)
    dims = [d for d in data_map.dims if 'layer' in str(d).lower()]
    return int(data_map.sizes[dims[0]]) if dims else 1

def layerCounter(data_map: xr.Dataset, type: str='hyd') -> dict:
    layers = {}
    if type == 'hyd':
        z_layer = [round(x, 2) for x in data_map['mesh2d_layer_z'].values]
        # Add depth-average if available
        if {'mesh2d_ucxa', 'mesh2d_ucya'}.issubset(data_map.variables.keys()): layers['-1'] = 'Average'
        # Iterate from bottom to surface
        ucx = data_map['mesh2d_ucx'].data
        ucy = data_map['mesh2d_ucy'].data
        ucm = data_map['mesh2d_ucmag'].data
        # Layers that are all-NaN in ucx, ucy or ucmag: ONE streamed pass over each variable for all layers
        empty = da.isnan(ucx).all(axis=(0, 1)) | da.isnan(ucy).all(axis=(0, 1)) | da.isnan(ucm).all(axis=(0, 1))
        empty = np.asarray(empty.compute() if hasattr(empty, "compute") else empty)
        for i in reversed(range(len(z_layer))):
            counter = len(z_layer)-i-1
            if empty[i]: continue
            layers[str(counter)] = f'Depth: {z_layer[i]} m'
    else:
        layers['-1'] = 'Average'
        if 'mesh2d_layer_dlwq' in data_map.variables:
            z_layer = np.round([100*x for x in np.asarray(data_map['mesh2d_layer_dlwq'].values, float)], 1)
        else:           # no sigma coordinate in the file: equal sigma layers
            n = waq_layer_count(data_map)
            z_layer = np.round([100*(n - i - 0.5)/n for i in range(n)], 1)   # same order as mesh2d_layer_dlwq
        for i in reversed(range(len(z_layer))):
            layers[str(len(z_layer)-i-1)] = f'Sigma: {z_layer[i]} %'
    return layers

def getVectorNames() -> list:
    result = [(0,'Velocity')]
    return result

def dialogReader(dialog_file: str, time_zone:str) -> dict:
    # Check if the dialog file exists
    if not os.path.exists(dialog_file): return {}
    result = {}
    with open(f'{dialog_file}', 'r', encoding=encoding_detect(dialog_file)) as f:
        content = f.read()
    content = content.split('\n')
    for line in content:
        if "Computation started" in line:
            temp = pd.to_datetime(line.split(': ')[2], utc=True, format='%H:%M:%S, %d-%m-%Y')
            result["computation_start"] = utc_to_local(temp, time_zone)
        if "Computation finished" in line:
            temp = pd.to_datetime(line.split(': ')[2], utc=True, format='%H:%M:%S, %d-%m-%Y')
            result["computation_finish"] = utc_to_local(temp, time_zone)
        if "my model area" in line:
            temp = line.split(': ')[2]
            result["area"] = float(temp.strip())
        if "my model volume" in line:
            temp = line.split(': ')[2]
            result["volume"] = float(temp.strip())
    return result

def getSummary(dialog_path: str, out_files: list, time_zone: str) -> list:
    dialog, result = dialogReader(dialog_path, time_zone), []
    # --- Dialog info ---
    if len(dialog) > 0:
        result.append({'parameter': 'Computation started', 'value': dialog['computation_start']})
        result.append({'parameter': 'Computation finished', 'value': dialog['computation_finish']})
        result.append({'parameter': 'Area (m2)', 'value': dialog['area']})
        result.append({'parameter': 'Volume (m3)', 'value': dialog['volume']})
    if len(out_files) == 0: return result
    for data_his in out_files:
        if data_his is None: continue
        sizes = data_his.sizes
        # --- Hydrodynamic ---
        if 'time' in sizes:
            time_var = data_his['time']
            start = pd.to_datetime(time_var.isel(time=0).values, utc=True)
            end = pd.to_datetime(time_var.isel(time=-1).values, utc=True)
            start_hyd, end_hyd = utc_to_local(start, time_zone), utc_to_local(end, time_zone)
            result.append({'parameter': 'Start Date (Hydrodynamic Simulation)', 'value': start_hyd})
            result.append({'parameter': 'Stop Date (Hydrodynamic Simulation)', 'value': end_hyd})
            result.append({'parameter': 'Number of Time Steps', 'value': sizes['time']})
        if ('laydim' in sizes): result.append({'parameter': 'Number of Layers', 'value': sizes['laydim']})
        if ('stations' in sizes and sizes['stations'] > 0): result.append({'parameter': 'Number of Observation Stations', 'value': sizes['stations']})
        if ('cross_section' in sizes and sizes['cross_section'] > 0): result.append({'parameter': 'Number of Cross Sections', 'value': sizes['cross_section']})
        if ('source_sink' in sizes and sizes['source_sink'] > 0): result.append({'parameter': 'Number of Sources/Sinks', 'value': sizes['source_sink']})
        # --- Water Quality ---
        if 'nTimesDlwq' in sizes:
            waq_time = data_his['nTimesDlwq']
            start = pd.to_datetime(waq_time.isel(nTimesDlwq=0).values, utc=True)
            end = pd.to_datetime(waq_time.isel(nTimesDlwq=-1).values, utc=True)
            start_waq, end_waq = utc_to_local(start, time_zone), utc_to_local(end, time_zone)
            result.append({'parameter': f'Start Date (Water Quality Simulation)', 'value': start_waq})
            result.append({'parameter': f'Stop Date (Water Quality Simulation)', 'value': end_waq})
            result.append({'parameter': f'Number of Time Steps (Water Quality Simulation)', 'value': sizes['nTimesDlwq']})
        if ('nStations' in sizes): result.append({'parameter': f'Number of Observation Stations (Water Quality Simulation)', 'value': sizes['nStations']})
    return result

def checkCoordinateReferenceSystem(name: Sequence[str], geometry: GeometryArray | gpd.GeoSeries, 
    data_his: xr.Dataset) -> gpd.GeoDataFrame:
    # Check coordinate reference system
    if 'wgs84' in data_his.variables:
        crs_code = data_his['wgs84'].attrs.get('EPSG_code', 'EPSG:4326')
        result = gpd.GeoDataFrame(data={'name': name, 'geometry': geometry}, crs=crs_code)
    elif 'projected_coordinate_system' in data_his.variables:
        crs_code = data_his['projected_coordinate_system'].attrs.get('EPSG_code', 'EPSG:4326')
        result = gpd.GeoDataFrame(data={'name': name, 'geometry': geometry}, crs=crs_code)
        result = result.to_crs(epsg=4326)  # Convert to WGS84 if not already
    else: result = gpd.GeoDataFrame(data={'name': name, 'geometry': geometry}, crs='EPSG:4326')
    return result

def hydCreator(data_his: xr.Dataset) -> tuple[gpd.GeoDataFrame, list]:
    target_dims = ('time', 'stations', 'laydim')
    names, listPoints = [name.decode('utf-8').strip() for name in data_his['station_name'].data.compute()], []
    x, y = data_his['station_x_coordinate'].data.compute(), data_his['station_y_coordinate'].data.compute()
    gdf = checkCoordinateReferenceSystem(names, gpd.points_from_xy(x, y), data_his)
    vars = [var for var in data_his.data_vars if data_his[var].dims == target_dims]
    for name in names:
        vars = [str(var) for var in data_his.data_vars if data_his[var].dims == target_dims]
        station_dict = {name: [{var: variablesNames.get(var, var)} for var in vars]}
        listPoints.append(station_dict)
    return gdf, listPoints

def obsCreator(points: list) -> gpd.GeoDataFrame:
    df = pd.DataFrame(points, columns=['name', 'latitude', 'longitude'])
    geometry = gpd.points_from_xy(df['longitude'], df['latitude'])
    return gpd.GeoDataFrame({'name': df['name'], 'geometry': geometry}, crs="EPSG:4326")

def linearCreator(x_coords: np.ndarray, y_coords: np.ndarray) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    if (len(x_coords) < 2 and len(y_coords) < 2):
        print('Not enough points to create a linear.')
        return None, None
    a, b = np.polyfit(x_coords, y_coords, 1)
    # Get bounding box
    x_min, x_max = x_coords.min(), x_coords.max()
    y_min, y_max = y_coords.min(), y_coords.max()
    # Intersect with bounding box
    candidates = []
    # Intersect with x = x_min, x = x_max
    y_left, y_right = a * x_min + b, a * x_max + b
    if y_min <= y_left <= y_max: candidates.append((float(x_min), float(y_left)))
    if y_min <= y_right <= y_max: candidates.append((float(x_max), float(y_right)))
    if len(candidates) == 0: candidates.append((x_coords[0], y_coords[0]))
    # Intersect with y = y_min, y = y_max
    if abs(a) > 1e-12:  # avoid division by zero
        x_bottom, x_top = (y_min - b) / a, (y_max - b) / a
        if x_min <= x_bottom <= x_max: candidates.append((float(x_bottom), float(y_min)))
        if x_min <= x_top <= x_max: candidates.append((float(x_top), float(y_max)))
    if len(candidates) == 1: candidates.append((x_coords[-1], y_coords[-1]))
    return candidates[0], candidates[1]

def crosssectionCreator(data_his: xr.Dataset) -> tuple[gpd.GeoDataFrame, list]:
    names, listAttributes = [name.decode('utf-8').strip() for name in data_his['cross_section_name'].data.compute()], []
    x = data_his['cross_section_geom_node_coordx'].data.compute()
    y = data_his['cross_section_geom_node_coordy'].data.compute()
    p1, p2 = linearCreator(x, y)
    if p1 is None or p2 is None:
        print('Not enough points to create a cross-section.')
        return gpd.GeoDataFrame(), []
    geometry = gpd.GeoSeries([shapely.geometry.LineString([p1, p2])])
    gdf = checkCoordinateReferenceSystem(names, geometry, data_his)
    crsValues = ['cross_section_velocity', 'cross_section_area', 'cross_section_discharge', 'cross_section_cumulative_discharge',
        'cross_section_temperature', 'cross_section_cumulative_temperature', 'cross_section_salt',
        'cross_section_cumulative_salt', 'cross_section_Contaminant', 'cross_section_cumulative_Contaminant']
    listAttributes = [{item: variablesNames[item] if item in variablesNames else item} for item in crsValues]
    return gdf, listAttributes

def timeseriesCreator(data_his: xr.Dataset, key: str, time_zone: str, timeColumn: str='time') -> pd.DataFrame:
    name = 'source_sink_name' if key.endswith('_source') else 'station_name'
    columns = [i.decode('utf-8').strip() for i in data_his[name].data.compute()]
    temp = variablesNames.get(key, key)
    if key.startswith('wb_'): columns = ['Water balance'] # Used for water balance
    elif key.endswith('_crs'): 
        columns = ['Cross-section'] # Used for cross-section
        temp = key.replace('_crs', '')
    if name not in data_his.variables.keys(): return pd.DataFrame()
    index = utc_to_local(pd.DatetimeIndex(pd.to_datetime(data_his[timeColumn].values, utc=True)), time_zone)
    df = pd.DataFrame(index=index, data=numberFormatter(data_his[temp].data.compute()), columns=columns).reset_index()
    return df

def valueToKeyConverter(values: list, dict: dict=units) -> list:
    if not isinstance(values, list): values = [values]
    result = []
    for value in values:
        result.append(dict.get(value, value))
    return result

def vectorComputer(data_map: xr.Dataset, value_type: str, 
    row_idx: int, time_zone: str, step: int) -> dict:
    if value_type == 'Average':
        # Average velocity in each layer
        ucx = data_map['mesh2d_ucxa'].isel(time=step).values
        ucy = data_map['mesh2d_ucya'].isel(time=step).values
        ucm = data_map['mesh2d_ucmaga'].isel(time=step).values
    else:
        # Velocity for specific layer
        ucx = data_map['mesh2d_ucx'].isel(time=step)[:, row_idx].values
        ucy = data_map['mesh2d_ucy'].isel(time=step)[:, row_idx].values
        ucm = data_map['mesh2d_ucmag'].isel(time=step)[:, row_idx].values
    # Get indices of non-nan values
    col_idx = np.where(~np.isnan(ucx) & ~np.isnan(ucy) & ~np.isnan(ucm))
    # Coordinates (filtered)
    x_coords = data_map['mesh2d_face_x'].values[col_idx]
    y_coords = data_map['mesh2d_face_y'].values[col_idx]
    # Values (filtered)
    ucx_valid = np.round(ucx[col_idx].astype(np.float64), 5)
    ucy_valid = np.round(ucy[col_idx].astype(np.float64), 5)
    ucm_valid = np.round(ucm[col_idx].astype(np.float64), 2)
    result = {"time": pd.to_datetime(data_map['time'].values[step], utc=True),
        "coordinates": np.column_stack((x_coords, y_coords)).tolist(),
        "values": np.column_stack((ucx_valid, ucy_valid, ucm_valid)).tolist()}
    result['time'] = utc_to_local(result['time'], time_zone)
    return result

def selectInsitu(data_his: xr.Dataset, data_map: xr.Dataset, 
    name: str, stationId: str, type: str, time_zone: str) -> pd.DataFrame:
    names = [x.decode('utf-8').strip() for x in data_his[type].data.compute()]
    if stationId not in names: return pd.DataFrame()
    idx = names.index(stationId)
    index = utc_to_local(pd.DatetimeIndex(pd.to_datetime(data_his['time'].values, utc=True)), time_zone)
    if type == 'station_name':
        result = pd.DataFrame(index=index)
        z_layer = numberFormatter(data_map['mesh2d_layer_z'].data.compute())
        arr = data_his[name].data[:, idx, :].compute()
        for i in range(arr.shape[1]):
            i_rev = -(i+1)
            result[f'Depth: {z_layer[i_rev]} m'] = numberFormatter(arr[:, i_rev])
    else:
        temp = pd.DataFrame(data_his[variablesNames[name]].values, columns=names, index=index)
        result = temp[[stationId]]
    return result.dropna(axis=1, how='all').reset_index()

def sourceCreator(data_his: xr.Dataset) -> gpd.GeoDataFrame:
    names = [name.decode('utf-8').strip() 
        for name in data_his['source_sink_name'].data.compute()]
    x = data_his['source_sink_x_coordinate'].data.compute()[0]
    y = data_his['source_sink_y_coordinate'].data.compute()[0]
    geometry = gpd.points_from_xy(x, y)
    return checkCoordinateReferenceSystem(names, geometry, data_his)

def meshProcess(is_hyd: bool, arr: np.ndarray, cache: dict) -> np.ndarray:
    cache_copy = cache.copy()
    data = cache_copy["df"]
    df = pd.DataFrame(data=data["data"], columns=data["columns"], index=data["index"])
    df_depth = np.array(df["depth"].values, dtype=float)
    depth_values = np.array(cache_copy["depth_values"], dtype=float)
    depth_rounded, n_rows = abs(np.round(depth_values, 0)), cache_copy["n_rows"]
    if is_hyd: 
        index_map = {int(v): len(depth_rounded)-i-1 for i, v in enumerate(depth_rounded)}
    else: index_map = {int(v): i for i, v in enumerate(depth_rounded)}
    # Pre-allocate frame
    frame = np.full((len(df), abs(n_rows)), np.nan, float)
    values_filtered = arr[df.index.values, :]
    depth_int = depth_rounded.astype(int)
    valid_depth = np.unique(depth_int[depth_int < abs(n_rows)])
    col_idx = np.array([index_map[d] for d in valid_depth])
    mask = df_depth[:, None] <= -valid_depth[None, :]
    vals = values_filtered[:, col_idx]
    frame[:, valid_depth] = np.where(mask, vals, frame[:, valid_depth])
    # Interpolate and fill missing values row-wise
    mask = ~np.isnan(frame)
    result = distance_transform_edt(~mask, return_distances=False, return_indices=True)
    if result is None: raise RuntimeError("distance_transform_edt returned None unexpectedly")
    ix, iy = result[0], result[1]
    frame_filled = gaussian_filter(frame[ix, iy], sigma=(1.2, 0.6))
    frame = np.clip(frame_filled, 0, None)
    mask_valid = -np.arange(abs(n_rows))[None, :] >= df_depth[:, None]
    max_row = np.max(np.where(mask_valid.T)[0])
    frame[~mask_valid] = np.nan
    smoothed_transpose = frame.T[:max_row + 2, :]
    return smoothed_transpose

def clean_json_value(value):
    if isinstance(value, dict):
        return {k: clean_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json_value(v) for v in value]
    if isinstance(value, (float, np.floating)):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, np.integer):
        return int(value)
    return value

def kill_process_tree(pid: int) -> bool:
    """Kill a process and all its children (Windows & Linux) with psutil; falls back to taskkill / SIGKILL."""
    try:
        import psutil
        p = psutil.Process(int(pid))
        for c in p.children(recursive=True):
            try: c.kill()
            except psutil.Error: pass
        p.kill(); return True
    except ImportError: pass
    except Exception: return False
    try:
        if os.name == "nt":
            return subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=False).returncode == 0
    except Exception: return False

# server resource limits
SOLVER_NAMES = ("dflowfm", "dimr", "delwaq", "wflow_cli")

def running_solvers() -> int:
    """Number of simulation processes running on this machine (all users)."""
    try: import psutil
    except ImportError: return 0
    n = 0
    for p in psutil.process_iter(["name"]):
        name = (p.info.get("name") or "").lower()
        if any(s in name for s in SOLVER_NAMES): n += 1
    return n

def require_sim_slot(user=Depends(basic_auth)):
    """Dependency for routes that START a simulation: server at capacity -> 503 (try again later);
    the user already has MAX_JOBS_PER_USER jobs running or waiting -> 429."""
    if MAX_JOBS_PER_USER > 0:
        jobs = cpu_slots.job_count(user)
        if jobs >= MAX_JOBS_PER_USER:
            raise HTTPException(status_code=429, detail=f"You already have {jobs} simulation(s) running or waiting " + 
                f"(limit {MAX_JOBS_PER_USER} per user). Please wait until one of them finishes.")
    n = running_solvers()
    if n >= MAX_SOLVER_PROCESSES:
        raise HTTPException(status_code=503, detail=f"The server is busy: {n} simulation process(es) running " +
            f"(limit {MAX_SOLVER_PROCESSES}). Please try again later.")
