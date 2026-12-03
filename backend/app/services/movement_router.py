import os, json, math, gzip, asyncio, gc
from fastapi import APIRouter, Request, Depends, HTTPException, Response, Query
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from services import functions, movement_functions
from config import PROJECT_ROOT
import numpy as np

router = APIRouter()

MOVEMENT_CACHE, CACHE, _CACHE_LOCKS = {}, {"Cache-Control": "public, max-age=86400"}, {}

def _cache_lock_for(project_name):
    return _CACHE_LOCKS.setdefault(project_name, asyncio.Lock())

def _close_movement_cache(project_name):
    cached = MOVEMENT_CACHE.pop(project_name, None)
    if cached is None: return
    frames = cached.get("FRAMES")
    mmap = getattr(frames, "_mmap", None)
    if mmap is not None: mmap.close()
    del frames, cached
    gc.collect()

def _parse_res(value):
    if value in (None, "", "auto", "Auto", "AUTO"): return None
    res = float(value)
    if not math.isfinite(res) or res <= 0:
        raise ValueError("Resolution must be a positive number (m) or 'auto'.")
    return res

def _gzip_response(request: Request, data: bytes, headers: dict):
    if "gzip" in request.headers.get("accept-encoding", "") and len(data) > 2048:
        data = gzip.compress(data, compresslevel=1, mtime=0)
        headers = {**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
    return Response(data, media_type="application/octet-stream", headers=headers)

def _hyd_map_path(project_name, body):
    """HYD map file used to build movement – SAME selection as the dashboard (dashboard_results.ProjectResults),
    so Visualization and Overview show the same data. body.mapPath (if given and existing) takes priority."""
    mp = body.get("mapPath")
    if mp:
        cand = mp if os.path.isabs(mp) else os.path.join(PROJECT_ROOT, project_name, mp)
        if os.path.exists(cand): return cand
    from services.dashboard_results import ProjectResults
    return ProjectResults(project_name).paths.get("hyd_map")

def _n_layers(map_path):
    """Number of sigma layers in the HYD map (nLayers / laydim dimension), as in the dashboard."""
    import xarray as xr
    ds = xr.open_zarr(map_path) if map_path.lower().endswith(".zarr") or os.path.isdir(map_path) else xr.open_dataset(map_path)
    try: return next((int(n) for d, n in ds.sizes.items() if "nLayers" in d or d == "laydim"), 1)
    finally: ds.close()

def _layer_for_file(layer, map_path):
    """Menu layer key (layers_hyd.json: "-1" = Average, k = order FROM THE SURFACE DOWN) -> value for
    init_data/reduce_layers ("mean", "surface", or the layer index in the file, counted FROM THE BOTTOM UP).
    Previously the key was passed through directly and was therefore inverted (Average -> surface layer, surface -> bottom layer)."""
    s = str(layer if layer is not None else "mean").strip().lower()
    if s in ("", "-1", "mean", "average", "avg"): return "mean"
    if s in ("surface", "top"): return "surface"
    if not s.lstrip("-").replace(".", "", 1).isdigit(): return s
    n = _n_layers(map_path) if map_path else 1
    return str(min(max(n - 1 - int(float(s)), 0), max(n - 1, 0)))

def _movement_paths(project_name, body):
    out_dir = os.path.join(PROJECT_ROOT, project_name, "output")
    move_dir = os.path.join(out_dir, "movement")
    os.makedirs(move_dir, exist_ok=True)
    return {"out_dir": out_dir, "move_dir": move_dir,
        "meta_path": os.path.join(move_dir, "meta.json"),
        "polygon_path": os.path.join(move_dir, "domain.geojson"),
        "frame_path": os.path.join(move_dir, "frames.npy"),
        "mask_path": os.path.join(move_dir, "mask.npy"),
        "resolution": _parse_res(body.get("res")),
        "layer": body.get("layer") or "mean",
        "force": bool(body.get("rebuild"))}

def _load_movement_cache(project_name, paths):
    frames = None
    try:
        frames = np.load(paths["frame_path"], mmap_mode="r")
        mask = np.load(paths["mask_path"])
        with open(paths["meta_path"], "r", encoding="utf-8") as f:
            meta = json.load(f)
        if frames.ndim != 3:
            raise ValueError(f"frames.npy must have shape (T, 3, Nv); got {frames.shape}")
        T, C, NV = frames.shape
        if C != 3: raise ValueError(f"Expected 3 channels (u, v, depth); got {C}")
        if mask.ndim != 2: raise ValueError(f"mask.npy must be 2D; got shape {mask.shape}")
        NY, NX = mask.shape
        flat = np.flatnonzero(mask.ravel())
        if flat.size != NV: raise ValueError("mask.npy and frames.npy mismatch. Rebuild data.")
        if T != len(meta.get("times", [])):
            raise ValueError("Frame count and meta.json times do not match. Rebuild data.")
        idx_map = np.full(NY * NX, -1, dtype=np.int64); idx_map[flat] = np.arange(NV)
        cache = {"FRAMES": frames, "MASK": mask, "IDX": idx_map, "T": T, "C": C,
            "NV": NV, "NY": NY, "NX": NX, "NODATA": meta.get("nodata"), "META": meta}
        MOVEMENT_CACHE[project_name] = cache; frames = None
        return cache
    finally:
        if frames is not None:
            mmap = getattr(frames, "_mmap", None)
            if mmap is not None: mmap.close()

@router.post("/close_movement")
async def close_movement(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        _close_movement_cache(project_name)
        return JSONResponse({'status': 'ok'})
    except Exception as e: functions.error('/close_movement', e)

@router.post("/init_movement")
async def init_movement(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        paths = _movement_paths(project_name, body)
        meta_path, polygon_path = paths["meta_path"], paths["polygon_path"]
        frame_path, mask_path = paths["frame_path"], paths["mask_path"]
        resolution, force = paths["resolution"], paths["force"]
        map_path = await run_in_threadpool(_hyd_map_path, project_name, body)
        layer = await run_in_threadpool(_layer_for_file, paths["layer"], map_path)
        # Read-only users (viewer, 'view' share, sample project) use the owner's cache as it is: no forced rebuild,
        # no rebuild for another resolution / layer; only a missing cache is built once
        editable = functions.can_edit_project(request, body.get('projectName'), user)
        async with _cache_lock_for(project_name):
            reason = movement_functions.needs_rebuild(meta_path, frame_path, mask_path, resolution, layer)
            if force and editable: reason = "Rebuilding data"
            if not editable and all(os.path.exists(p) for p in (meta_path, frame_path, mask_path)): reason = None
            if reason:
                if not map_path or not os.path.exists(map_path):
                    return JSONResponse({"status": "error", "message": f"Cannot find model output (.nc/.zarr) in {paths['out_dir']}."})
                _close_movement_cache(project_name)
                result = await run_in_threadpool(
                    movement_functions.init_data, meta_path, polygon_path, map_path, frame_path, mask_path, resolution, layer
                )
                if result is not None: return JSONResponse({"status": "error", "message": result})
            cache = MOVEMENT_CACHE.get(project_name)
            if cache is None: cache = _load_movement_cache(project_name, paths)
            meta = cache["META"]
            content = {"data": meta, "frame_count": cache["T"], "rebuilt": bool(reason), "reason": reason,
                "layer": layer if editable else meta.get("layer", layer), "read_only": not editable}
            return JSONResponse({'content': content})
    except Exception as e: functions.error('/init_movement', e)

@router.get("/mask_movement")
async def mask_movement(request: Request, project_name: str = Query(alias="projectName"), user=Depends(functions.basic_auth)):
    project_name, _ = functions.project_definer(project_name, user)
    async with _cache_lock_for(project_name):
        project_data = MOVEMENT_CACHE.get(project_name)
        if project_data is None:
            return JSONResponse(status_code=404, content={"status": "error","message": f"Movement data not initialized for project: {project_name}"})
        data = np.ascontiguousarray(project_data["MASK"]).tobytes()
        return _gzip_response(request, data, {"Cache-Control": "no-cache"})

@router.get("/frame/{i}")
async def frame(i: int, request: Request, project_name: str = Query(alias="projectName"), user=Depends(functions.basic_auth)):
    project_name, _ = functions.project_definer(project_name, user)
    async with _cache_lock_for(project_name):
        project_data = MOVEMENT_CACHE.get(project_name)
        if project_data is None:
            return JSONResponse(status_code=404, content={"status": "error","message": f"Movement data not initialized for project: {project_name}"})
        total = project_data["T"]
        if not 0 <= i < total: raise HTTPException(404, f"Frame {i} outside of 0..{total - 1}")
        data = np.ascontiguousarray(project_data["FRAMES"][i]).astype("<i2", copy=False).tobytes()
        headers, times = dict(CACHE), project_data["META"].get("times", [])
        if i < len(times): headers["X-Frame-Time"] = str(times[i])
        return _gzip_response(request, data, headers)

@router.get("/point_movement")
async def point_movement(project_name: str = Query(alias="projectName"), 
    lat: float = Query(...), lon: float = Query(...), user=Depends(functions.basic_auth)):
    try:
        project_name, _ = functions.project_definer(project_name, user)
        async with _cache_lock_for(project_name):
            pdata = MOVEMENT_CACHE.get(project_name)
            if pdata is None: 
                return JSONResponse(status_code=404, content={"status": "error", "message": f"Movement data not initialized for project: {project_name}"})
            meta, nodata = pdata["META"], pdata["NODATA"]; nx, ny = pdata["NX"], pdata["NY"]
            if not math.isfinite(lat) or not math.isfinite(lon):
                return JSONResponse(status_code=200, content={ "status": "error", "message": "Coordinates are invalid."})
            ix = int(math.floor((lon - meta["lon0"]) / meta["dlon"] + 0.5))
            iy = int(math.floor((lat - meta["lat0"]) / meta["dlat"] + 0.5))
            if not (0 <= ix < nx and 0 <= iy < ny):
                return JSONResponse(content={"status": "error", "message": "Point is outside of the area. Select another point inside the boundary."})
            j = int(pdata["IDX"][iy * nx + ix])
            if j < 0: return JSONResponse(content={"status": "error", "message": "Point is outside of the area. Select another point inside the boundary."})
            cell = np.asarray(pdata["FRAMES"][:, :, j], dtype=np.float32)
            dry = cell[:, 0] == nodata; scale = meta["scale"]
            u, v = cell[:, 0] * scale["u"], cell[:, 1] * scale["v"]
            speed, depth = np.hypot(u, v), cell[:, 2] * scale["depth"]
            direction = (np.degrees(np.arctan2(u, v)) + 360) % 360
            def to_list(a, nd): return [None if d else round(float(x), nd) for x, d in zip(a, dry)]
            return {"ix": ix, "iy": iy, "lat": meta["lat0"] + iy * meta["dlat"], "lon": meta["lon0"] + ix * meta["dlon"],
                "speed": to_list(speed, 3), "depth": to_list(depth, 2), "direction": to_list(direction, 0)}
    except Exception as e: functions.error('/point_movement', e)