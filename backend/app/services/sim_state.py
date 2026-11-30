"""
Simulation status shared between uvicorn workers.

Each router keeps its running jobs in a `processes` dict in memory (with Popen objects, events, ...). Only the
worker that started a job can drive it, but with several workers the status request of the browser may reach
another worker. mirror() publishes a JSON copy of every entry of such a dict once per second to
DATA_DIR/run/state/<name>/; lookup() returns the newest of the local entry and the copies of other workers.

- Fields that are not JSON (Popen, threading.Event, ...) are left out of the copy.
- A copy is only used while the worker that wrote it is alive and still publishing (< _STALE seconds old).
- consume(): a status route that returns a final status (finished / failed / stopped) from another worker's
  copy marks it consumed; the owner then drops its entry, exactly as if the route had popped it locally.
With one worker everything still works as before (the local entry is always the newest).
"""
import os, json, time, hashlib, threading
from config import DATA_DIR

_ROOT = os.path.join(DATA_DIR, "run", "state")
_PERIOD, _STALE = 1.0, 15.0
FINAL = ("finished", "failed", "error", "stopped")
_created = {}                 # (name, key) -> (id(entry), time the entry appeared in this worker)
_guard = threading.Lock()

def _path(name: str, key: str) -> str:
    return os.path.join(_ROOT, name, hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")

def _created_at(name: str, key: str, entry: dict) -> float:
    with _guard:
        ident, t = _created.get((name, key), (None, 0.0))
        if ident != id(entry): t = time.time(); _created[(name, key)] = (id(entry), t)
        return t

def _json_safe(entry: dict) -> dict:
    out = {}
    for k, v in list(entry.items()):
        try: json.dumps(v); out[k] = v
        except (TypeError, ValueError): pass
    return out

def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(data, f)
    os.replace(tmp, path)

def _read(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f: return json.load(f)
    except (OSError, ValueError): return None

def mirror(processes: dict, name: str) -> None:
    """Start publishing `processes` (call once per dict, at import of the router)."""
    def loop():
        mine, last = set(), {}
        while True:
            time.sleep(_PERIOD)
            try:
                for key, entry in list(processes.items()):
                    if not isinstance(entry, dict): continue
                    path = _path(name, key)
                    old = _read(path)
                    if old and old.get("pid") == os.getpid() and old.get("consumed") \
                            and (entry.get("status") in FINAL) and old.get("created") == _created_at(name, key, entry):
                        processes.pop(key, None); last.pop(key, None)      # read by the browser via another worker
                        try: os.remove(path)
                        except OSError: pass
                        mine.discard(key); continue
                    data = {"key": key, "pid": os.getpid(), "created": _created_at(name, key, entry),
                            "info": _json_safe(entry)}
                    body = json.dumps(data, sort_keys=True)
                    if last.get(key) != body or time.time() - (old or {}).get("updated", 0) > _STALE / 3:
                        data["updated"] = time.time(); _write(path, data); last[key] = body
                    mine.add(key)
                for key in list(mine - set(processes)):                    # entries removed locally
                    old = _read(_path(name, key))
                    if old and old.get("pid") == os.getpid():
                        try: os.remove(_path(name, key))
                        except OSError: pass
                    mine.discard(key); last.pop(key, None)
            except Exception: pass                                         # never let the publisher die
    threading.Thread(target=loop, daemon=True, name=f"sim_state:{name}").start()

def _remote(name: str, key: str):
    data = _read(_path(name, key))
    if not data or data.get("pid") == os.getpid() or data.get("consumed"): return None
    if time.time() - data.get("updated", 0) > _STALE: return None          # owner worker gone / not publishing
    return data

def lookup(processes: dict, name: str, key: str):
    """The newest status of `key`: the local entry or a copy published by another worker (or None).
    A copy is returned as a plain dict with '_remote': True."""
    local = processes.get(key)
    remote = _remote(name, key)
    if remote is None: return local
    if local is not None and _created_at(name, key, local) >= remote.get("created", 0): return local
    info = dict(remote["info"]); info["_remote"] = True
    return info

def consume(processes: dict, name: str, key: str, info) -> None:
    """Call where a status route used to `processes.pop(key)` after returning a final status."""
    if info is not None and info.get("_remote"):
        data = _read(_path(name, key))
        if data and data.get("pid") != os.getpid():
            data["consumed"] = True
            try: _write(_path(name, key), data)
            except OSError: pass
    else: processes.pop(key, None)