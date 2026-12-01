import os, threading, logging
from collections import OrderedDict
import xarray as xr

log = logging.getLogger("fjord.datasets")
MAX_OPEN = int(os.getenv("DATASET_CACHE_SIZE", "32"))

def _store_mtime(path: str) -> float:
    """mtime that changes when a run rewrites the store (zarr metadata file, else the folder)."""
    for meta in (".zmetadata", "zarr.json"):
        p = os.path.join(path, meta)
        if os.path.exists(p): return os.path.getmtime(p)
    return os.path.getmtime(path)

class DatasetManager:
    """LRU cache of open zarr datasets, re-opened when the store changes on disk."""
    def __init__(self, max_open: int = MAX_OPEN):
        self._cache: "OrderedDict[str, tuple[float, xr.Dataset]]" = OrderedDict()
        self._lock = threading.Lock()                 # protects the dicts only, never held while opening
        self._path_locks: dict[str, threading.Lock] = {}
        self._max = max_open

    def _path_lock(self, path: str) -> threading.Lock:
        with self._lock:
            return self._path_locks.setdefault(path, threading.Lock())

    def get(self, path: str) -> xr.Dataset:
        mtime = _store_mtime(path)
        with self._lock:
            hit = self._cache.get(path)
            if hit and hit[0] == mtime:
                self._cache.move_to_end(path)
                return hit[1]
        with self._path_lock(path):                   # only requests for THIS store wait while it opens
            with self._lock:
                hit = self._cache.get(path)
                if hit and hit[0] == mtime: return hit[1]
            log.info("Opening dataset %s", path)
            ds = xr.open_zarr(path, consolidated=True, chunks="auto")
            with self._lock:
                old = self._cache.pop(path, None)
                self._cache[path] = (mtime, ds)
                evicted = [self._cache.popitem(last=False)[1][1] for _ in range(max(0, len(self._cache) - self._max))]
            for d in ([old[1]] if old else []) + evicted:
                try: d.close()
                except Exception: pass
            return ds

    def close(self):
        """Close all datasets (server shutdown)."""
        with self._lock:
            items = list(self._cache.values()); self._cache.clear()
        for _, ds in items:
            try: ds.close()
            except Exception as e: log.warning("Error closing dataset: %s", e)