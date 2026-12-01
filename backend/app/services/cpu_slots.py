"""
Server-wide CPU core pool for the simulation solvers (D-Flow FM, DELWAQ) of ALL users.

Every solver run leases the number of cores it uses (its OpenMP threads) before it starts and gives them
back when it ends. Runs that do not fit wait in a queue instead of overloading the machine.

Rules (checked every time a run asks for cores):
- the leased cores of all runs together never exceed the budget (config.SOLVER_CORE_BUDGET);
- fair share: when several users are running or waiting, one user may lease at most budget / n_users
  (a user alone on the server may use the whole budget);
- turn order: the waiting run of the user who uses the fewest cores goes first, then the user who was served
  longest ago, then the oldest run; a run never overtakes a run ahead of it that is within its user's share
  (so a 4-core run is not starved by a stream of 1-core runs, and a new user does not wait for a whole batch).
Running solvers are never stopped: when a second user arrives, the first user's NEXT runs wait until his
share is respected again (calibration batches therefore shrink automatically).

Jobs: a job is one thing a user started (a HYD run, a WAQ run, a calibration batch, a Wflow run); it may lease
cores several times. At most config.MAX_JOBS_PER_USER jobs per user may be running or waiting (job() / job_count()).

State: one JSON file guarded by an OS file lock -> shared by all uvicorn workers, no Redis needed.
Leases and jobs of a dead backend process or a dead solver are removed automatically.
"""
import os, json, time, uuid, threading, asyncio, psutil, subprocess
from contextlib import contextmanager
from config import DATA_DIR, SOLVER_CORE_BUDGET, SOLVER_RESERVED_CORES

_DIR = os.path.join(DATA_DIR, "run")
_STATE = os.path.join(_DIR, "cpu_slots.json")
_LOCK = os.path.join(_DIR, "cpu_slots.lock")
_POLL = 2.0            # seconds between two attempts of a waiting run
_STALE_WAIT = 30.0     # a waiting ticket not refreshed for this long belongs to a dead thread
_local_guard = threading.Lock()
_last_grant = {}       # user -> time of the user's last lease (loaded from / saved to the state file)
_jobs = []             # jobs of all users (loaded from / saved to the state file)


# cores
def physical_cores() -> int:
    try:
        n = psutil.cpu_count(logical=False)
        if n: return int(n)
    except ImportError: pass
    return max(1, (os.cpu_count() or 2) // 2)          # assume hyper-threading

def budget() -> int:
    """Physical cores all solvers together may use."""
    cores = physical_cores()
    if SOLVER_CORE_BUDGET > 0: return max(1, min(SOLVER_CORE_BUDGET, cores))
    reserved = SOLVER_RESERVED_CORES or max(2, cores // 4)
    return max(1, cores - reserved)

# cross-process lock + state file
@contextmanager
def _locked():
    os.makedirs(_DIR, exist_ok=True)
    with _local_guard, open(_LOCK, "a+b") as f:
        if os.name == "nt":
            import msvcrt
            while True:
                try: f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1); break
                except OSError: time.sleep(0.05)
            try: yield
            finally: f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try: yield
            finally: fcntl.flock(f.fileno(), fcntl.LOCK_UN)

def _alive(pid) -> bool:
    if not pid: return True
    try:
        return psutil.pid_exists(int(pid))
    except ImportError: return True

def _load() -> list:
    try:
        with open(_STATE, "r", encoding="utf-8") as f: data = json.load(f)
    except (OSError, ValueError): data = {}
    if isinstance(data, list): data = {"entries": data}
    _last_grant.clear(); _last_grant.update(data.get("last_grant", {}))
    _jobs[:] = [j for j in data.get("jobs", []) if _alive(j.get("pid"))]
    now = time.time()
    return [e for e in data.get("entries", []) if _alive(e.get("pid")) and _alive(e.get("solver_pid"))
        and not (e["state"] == "waiting" and now - e.get("seen", 0) > _STALE_WAIT)
    ]

def _save(entries: list) -> None:
    users = {e["user"] for e in entries}
    last = {u: t for u, t in _last_grant.items() if u in users or time.time() - t < 3600}
    tmp = _STATE + f".{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f: 
        json.dump({"entries": entries, "last_grant": last, "jobs": _jobs}, f)
    os.replace(tmp, _STATE)

# scheduling
def _decide(entries: list, me: dict, total: int):
    """(granted, reason) for ticket `me` (already in `entries`)."""
    running = [e for e in entries if e["state"] == "running"]
    waiting = sorted((e for e in entries if e["state"] == "waiting"), key=lambda e: e["since"])
    users = {e["user"] for e in running} | {e["user"] for e in waiting}
    share, used = max(1, total // max(1, len(users))), {}
    for e in running: used[e["user"]] = used.get(e["user"], 0) + e["threads"]
    in_use = sum(used.values())
    def eligible(t):           # within the user's share, nobody else is waiting, or the user has nothing running yet
        mine = used.get(t["user"], 0)
        others_waiting = any(w["user"] != t["user"] for w in waiting)
        return mine == 0 or mine + t["threads"] <= share or not others_waiting
    # Turn order: the user using the fewest cores first, then the user served longest ago, then the oldest ticket
    def turn(t): return (used.get(t["user"], 0), _last_grant.get(t["user"], 0.0), t["since"])
    ahead = [t for t in waiting if t["id"] != me["id"] and turn(t) < turn(me) and eligible(t)]
    if in_use + me["threads"] > total:
        return False, f"all {total} solver cores are in use ({in_use} leased), {len(ahead)} run(s) ahead of you"
    if not eligible(me):
        return False, f"your share is {share} of {total} cores while {len(users)} users are running; waiting for your turn"
    if ahead:
        return False, f"{len(ahead)} earlier run(s) are waiting for cores"
    return True, ""

class Lease:
    def __init__(self, lease_id: str, threads: int): self.id, self.threads = lease_id, threads
    def attach(self, solver_pid: int) -> None:
        """Remember the solver PID: the lease is dropped automatically if the solver dies unnoticed."""
        with _locked():
            entries = _load()
            for e in entries:
                if e["id"] == self.id: e["solver_pid"] = int(solver_pid)
            _save(entries)
    def release(self) -> None:
        if not self.id: return
        with _locked(): _save([e for e in _load() if e["id"] != self.id])
        self.id = None
    def __enter__(self): return self
    def __exit__(self, *exc): self.release()

def _ticket(user: str, threads: int, kind: str, label: str) -> dict:
    threads = max(1, min(int(threads), budget()))            # a run can never need more than the budget
    return {"id": uuid.uuid4().hex, "user": str(user), "kind": kind, "label": label, 
        "threads": threads, "pid": os.getpid(), "state": "waiting", "since": time.time(), "seen": time.time()
    }

def _attempt(me: dict):
    """One try (short, under the file lock): (granted, reason). Refreshes the waiting ticket."""
    with _locked():
        entries = [e for e in _load() if e["id"] != me["id"]]
        me["seen"] = time.time()
        entries.append(me)
        granted, reason = _decide(entries, me, budget())
        if granted:
            me["state"], me["started"] = "running", time.time()
            _last_grant[me["user"]] = me["started"]
        _save(entries)
    return granted, reason

def _drop(me: dict) -> None:
    if me["state"] == "waiting":                             # cancelled or error: do not leave a ticket behind
        with _locked(): _save([e for e in _load() if e["id"] != me["id"]])

def acquire(user: str, threads: int, kind: str, label: str = "", cancelled=None, on_wait=None):
    """Block until `threads` cores are leased. Returns a Lease, or None when cancelled() became True.
    on_wait(message) is called while waiting (for the progress message shown to the user)."""
    me, last_msg = _ticket(user, threads, kind, label), None
    try:
        while True:
            granted, reason = _attempt(me)
            if granted: return Lease(me["id"], me["threads"])
            if cancelled and cancelled(): return None
            msg = f"Waiting for free CPU cores: {reason}."
            if on_wait and msg != last_msg:
                try: on_wait(msg)
                except Exception: pass
                last_msg = msg
            time.sleep(_POLL)
    finally: _drop(me)

async def acquire_async(user: str, threads: int, kind: str, label: str = "", cancelled=None, on_wait=None):
    """Same as acquire() for async code: waits with `await asyncio.sleep` instead of blocking a thread
    (each try is a short file operation, run in a worker thread so the event loop never waits on the lock)."""
    me, last_msg = _ticket(user, threads, kind, label), None
    try:
        while True:
            granted, reason = await asyncio.to_thread(_attempt, me)
            if granted: return Lease(me["id"], me["threads"])
            if cancelled and cancelled(): return None
            msg = f"Waiting for free CPU cores: {reason}."
            if on_wait and msg != last_msg:
                try: on_wait(msg)
                except Exception: pass
                last_msg = msg
            await asyncio.sleep(_POLL)
    finally: await asyncio.to_thread(_drop, me)

# jobs (per-user limit)
def job_count(user: str) -> int:
    """Jobs of `user` that are running or waiting (all workers)."""
    with _locked(): _load()
    return sum(1 for j in _jobs if j["user"] == str(user))

class Job:
    """Registers one job of a user while it runs: `with cpu_slots.job(user, "hyd", label): ...`"""
    def __init__(self, user: str, kind: str, label: str = ""):
        self.entry = {"id": uuid.uuid4().hex, "user": str(user), "kind": kind, 
            "label": label, "pid": os.getpid(), "since": time.time()
        }
    def __enter__(self):
        with _locked():
            entries = _load(); _jobs.append(self.entry); _save(entries)
        return self
    def __exit__(self, *exc):
        with _locked():
            entries = _load(); _jobs[:] = [j for j in _jobs if j["id"] != self.entry["id"]]; _save(entries)

def job(user: str, kind: str, label: str = "") -> Job: return Job(user, kind, label)

def snapshot() -> dict:
    """Current use of the pool (for an admin page or a log line)."""
    with _locked(): entries = _load()
    running = [e for e in entries if e["state"] == "running"]
    return {"budget": budget(), "physical_cores": physical_cores(), "in_use": sum(e["threads"] for e in running), 
        "jobs": list(_jobs), "running": running, "waiting": [e for e in entries if e["state"] == "waiting"]
    }

def solver_priority(pid: int) -> None:
    """Low CPU and disk priority for a solver so the web server stays responsive."""
    try:
        import psutil
        p = psutil.Process(pid)
        if os.name == "nt": p.ionice(psutil.IOPRIO_LOW)       # CPU priority is set at creation (BELOW_NORMAL)
        else:
            p.nice(10)
            p.ionice(psutil.IOPRIO_CLASS_BE, value=7)
    except Exception: pass

def popen_kwargs() -> dict:
    """Extra subprocess.Popen arguments for a solver (Windows: below-normal priority, no console window)."""
    if os.name == "nt": 
        return {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW}
    return {}