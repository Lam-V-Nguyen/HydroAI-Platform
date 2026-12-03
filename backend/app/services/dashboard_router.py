"""
Dashboard router
================
API for the Overview page - the main content is the project's HYD / WAQ SIMULATION RESULTS.

    POST /dashboard/projects    -> the user's projects
    POST /dashboard/catalog     -> HYD/WAQ scenario info, map & station variables, stations, sources, time stamps
    POST /dashboard/summary     -> KPIs, gauges, water quality status, sources/discharges, checks, risk distribution
    POST /dashboard/alerts      -> alerts (sorted by severity, time)
    POST /dashboard/mesh        -> computational mesh (GeoJSON WGS84, order = cell index)
    POST /dashboard/field       -> values of one map variable at one time & layer (surface|bottom|average|<i>)
    POST /dashboard/station     -> time series at a station (HYD/WAQ his variables)
    POST /dashboard/profile     -> vertical profile at a station, at one time
    POST /dashboard/layers      -> context layers: lake boundary, catchment, rivers, sample depths, project GIS
    POST /dashboard/thresholds  -> thresholds (reload=true reloads the JSON file and clears the cache)

Body chung: {"projectName": "...", "end": "YYYY-MM-DD[THH:MM]", "period": "1d|7d|30d|90d|all"}
Cache: Redis (if available) or memory; the key includes the result files' "version" -> refreshed automatically when a simulation is re-run.
"""
import asyncio, gzip, json, os, time, traceback, msgpack, importlib
from typing import Optional
from fastapi import APIRouter, Depends, Query, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from services import dashboard_functions as dfn
from services import dashboard_results as dres
from services import dashboard_extras as dext
from services import dashboard_weather as dweather
from services import dashboard_pollution as dpol
from services import functions, constants

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

_MEMORY_CACHE: dict[str, tuple[float, object]] = {}


# Helpers
async def _body(request: Request) -> dict:
    try: return await request.json()
    except Exception: return {}

def _project(body: dict, user: str) -> str:
    name = (body.get("projectName") or "").strip().strip("/")
    if "/" in name: name = name.split("/")[-1]
    project_name, _ = functions.project_definer(name, user)
    return project_name

async def _cached(request: Request, key: str, builder, *args, use_redis=True):
    redis = getattr(request.app.state, "redis", None) if use_redis else None
    full_key = f"dashboard:{key}"
    if redis is not None:
        try:
            raw = await redis.get(full_key)
            if raw: return msgpack.unpackb(raw, raw=False)
        except Exception: redis = None
    hit = _MEMORY_CACHE.get(full_key)
    if redis is None and hit and time.time() - hit[0] < constants.CACHE_TTL: return hit[1]
    result = await asyncio.to_thread(builder, *args)
    if redis is not None:
        try: await redis.set(full_key, msgpack.packb(result, use_bin_type=True), ex=constants.CACHE_TTL)
        except Exception: traceback.print_exc()
    else:
        _MEMORY_CACHE[full_key] = (time.time(), result)
        if len(_MEMORY_CACHE) > 256:
            for k in sorted(_MEMORY_CACHE, key=lambda k: _MEMORY_CACHE[k][0])[:64]:
                _MEMORY_CACHE.pop(k, None)
    return result

def _version(project: str) -> str:
    return dres.ProjectResults(project).version()

# routes
@router.post("/projects")
async def dashboard_projects(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        user_dir, _ = functions.project_definer("", user)
        projects = await asyncio.to_thread(dfn.list_projects, user_dir) if user != "admin" else ["demo"]
        if user != "admin":                                   # + sample projects + projects shared with this user
            projects = functions.public_refs() + projects
            from services import auth_store
            projects += [f'{s["owner"]}{functions.SHARE_SEP}{s["project"]}' for s in auth_store.list_shares(grantee=user)]
        current = _project(body, user) if body.get("projectName") else None
        return {"status": "ok", "user": user, "projects": projects, "current": current}
    except Exception as e: functions.error("/dashboard/projects", e)

@router.post("/catalog")
async def dashboard_catalog(request: Request, user=Depends(functions.basic_auth)):
    try:
        project = _project(await _body(request), user)
        data = await _cached(request, f"catalog:{project}:{_version(project)}", dres.catalog, project)
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/catalog", e)

@router.post("/waq_scenarios")
async def dashboard_waq_scenarios(request: Request, user=Depends(functions.basic_auth)):
    """WAQ scenarios + the scenario in use (output/config/config.json) for the quick switch."""
    try:
        project = _project(await _body(request), user)
        data = await asyncio.to_thread(dres.waq_scenarios, project)
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/waq_scenarios", e)

@router.post("/summary")
async def dashboard_summary(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        project = _project(body, user); end, period = body.get("end"), body.get("period", "7d")
        key = f"summary:{project}:{_version(project)}:{dfn.thresholds_version(project)}:{end}:{period}"
        data = await _cached(request, key, dfn.summarize, project, end, period)
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/summary", e)

@router.post("/alerts")
async def dashboard_alerts(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        project = _project(body, user); end, period = body.get("end"), body.get("period", "7d")
        key = f"summary:{project}:{_version(project)}:{dfn.thresholds_version(project)}:{end}:{period}"
        summary = await _cached(request, key, dfn.summarize, project, end, period)
        alerts = dfn.alerts_from_checks(summary["checks"], limit=200)
        if body.get("severities"):
            alerts = [a for a in alerts if a["severity"] in body["severities"]]
        limit = int(body.get("limit", 20))
        return {"status": "ok", "alerts": alerts[:limit], "total": len(alerts)}
    except Exception as e: functions.error("/dashboard/alerts", e) 

@router.post("/mesh")
async def dashboard_mesh(request: Request, user=Depends(functions.basic_auth)):
    try:
        project = _project(await _body(request), user)
        mesh = await asyncio.to_thread(lambda: dres.ProjectResults(project).mesh())
        if mesh is None:
            return JSONResponse({"status": "error", "message": "No map file with a mesh in this project."}, status_code=404)
        return {"status": "ok", "mesh": {k: v for k, v in mesh.items() if k != "centroids"}}
    except Exception as e: functions.error("/dashboard/mesh", e)

@router.post("/field")
async def dashboard_field(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        project = _project(body, user)
        source, name = body.get("source", "hyd"), body.get("name")
        layer, when = body.get("layer", "surface"), body.get("time")
        pr = dres.ProjectResults(project)
        data = await asyncio.to_thread(pr.field, source, name, layer, when)
        return {"status": "ok", **data}
    except ValueError as e: functions.error("/dashboard/field", e, 404)
    except Exception as e: functions.error("/dashboard/field", e)

@router.post("/station")
async def dashboard_station(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        project = _project(body, user)
        def _series():                                    # open dataset + time window + read: worker thread
            pr = dres.ProjectResults(project)
            times = pr.times(body.get("source", "hyd"))
            start, end, _ = dfn.resolve_window(times, body.get("end"), body.get("period", "7d"))
            return pr.station_series(body.get("source", "hyd"),
                body.get("name"), body.get("layer", "surface"), start, end, body.get("stations"))
        data = await asyncio.to_thread(_series)
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/station", e)

@router.post("/profile")
async def dashboard_profile(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request)
        project = _project(body, user); pr = dres.ProjectResults(project)
        data = await asyncio.to_thread(pr.profile, body.get("source", "hyd"), 
            body.get("name", "temperature"), body.get("station"), body.get("time"))
        if data.get("empty"):
            return {"status": "empty", "message": data["reason"], "station": data.get("station")}
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/profile", e)

@router.post("/layers")
async def dashboard_layers(request: Request, user=Depends(functions.basic_auth)):
    try:
        project = _project(await _body(request), user)
        inventory = await asyncio.to_thread(dfn.project_inventory, project)
        key = f"layers:{project}:{','.join(inventory.get('gis_layers', []))}:{dfn.context_signature(project)}"
        data = await _cached(request, key, dfn.build_layers, project, inventory)
        return {"status": "ok", "layers": data}
    except Exception as e: functions.error("/dashboard/layers", e)

def _require_edit(request: Request, body: dict, user: str) -> None:
    """Saving thresholds changes the project: /dashboard/* counts as read-only in project_definer, so check here.
    Allowed: the owner, an 'edit' share, an administrator for the sample projects; never a viewer account."""
    if functions.can_edit_project(request, body.get("projectName"), user): return
    u = functions.current_user(request)
    if u is None or not u.can_write: raise HTTPException(status_code=403, detail=functions.READ_ONLY_ACCOUNT_MSG)
    name = (body.get("projectName") or "").strip().strip("/").split("/")[-1]
    owner, _ = functions.split_project_ref(name, user)
    if owner == functions.PUBLIC_OWNER or user == "admin":
        raise HTTPException(status_code=403, detail="The sample project is read-only. Copy it to your own projects first.")
    raise HTTPException(status_code=403, detail=functions.READ_ONLY_SHARE_MSG)

@router.post("/thresholds")
async def dashboard_thresholds(request: Request, user=Depends(functions.basic_auth)):
    """Body: {projectName} -> the project's thresholds (the defaults when it has none of its own)
    | {projectName, save: {substances, physics}} -> save them for this project | {projectName, reset: true} -> defaults again
    | {projectName, reload: true} -> read the files again. The summary cache key holds the thresholds version."""
    try:
        body = await _body(request)
        project = _project(body, user)
        if body.get("save") is not None:
            _require_edit(request, body, user)
            data = await asyncio.to_thread(dfn.save_thresholds, project, body["save"])
        elif body.get("reset"):
            _require_edit(request, body, user)
            data = await asyncio.to_thread(dfn.reset_thresholds, project)
        elif body.get("reload"): data = dfn.reload_thresholds(project)
        else: data = dfn.load_thresholds(project)
        return {"status": "ok", **json.loads(json.dumps(data))}
    except ValueError as e: functions.error("/dashboard/thresholds", e, 400)
    except Exception as e: functions.error("/dashboard/thresholds", e)

# Weather Live
@router.post("/weather")
async def dashboard_weather(request: Request, user=Depends(functions.basic_auth)):
    """Body: {projectName, sources: ["frost", "metno", "openmeteo"] | null, force: bool}. 
    Cached per source in dweather."""
    try:
        body = await _body(request)
        project = _project(body, user); sources = body.get("sources")
        if not sources and body.get("source") not in (None, "", "auto"):     # compatibility with the old body
            sources = [body["source"]]
        data = await asyncio.to_thread(dweather.get_weather, project, sources or None, bool(body.get("force")))
        return data if data.get("status") == "ok" else JSONResponse(data)
    except Exception as e: functions.error("/dashboard/weather", e)

# Pollutant spread (WAQ concentration + particles on HYD velocity)
@router.post("/pollution/init")
async def dashboard_pollution_init(request: Request, user=Depends(functions.basic_auth)):
    try:
        project = _project(await _body(request), user)
        data = await asyncio.to_thread(dpol.pollution_init, project)
        if data.get("error"): return {"status": "unavailable", "message": data["error"]}
        return {"status": "ok", **data}
    except ValueError as e: functions.error("/dashboard/pollution/init", e, 404)
    except Exception as e: functions.error("/dashboard/pollution/init", e)

@router.post("/pollution/frame")
async def dashboard_pollution_frame(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request); project = _project(body, user)
        data = await asyncio.to_thread(dpol.pollution_frame, project, body.get("name"), body.get("layer"), body.get("time"))
        return {"status": "ok", **data}
    except ValueError as e: functions.error("/dashboard/pollution/frame", e, 404)
    except Exception as e: functions.error("/dashboard/pollution/frame", e)

# Movement & Wflow
@router.post("/extras")
async def dashboard_extras_status(request: Request, user=Depends(functions.basic_auth)):
    try:
        project = _project(await _body(request), user)
        data = await asyncio.to_thread(dext.extras_status, project)
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/extras", e)

@router.post("/movement/init")
async def dashboard_movement_init(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request); project = _project(body, user)
        # Read-only users share the owner's cache: they may build it once (defaults) but never rebuild or change it
        editable = functions.can_edit_project(request, body.get("projectName"), user)
        async with dext.movement_lock(project):
            data = await asyncio.to_thread(dext.movement_init,
                project, body.get("res"), body.get("layer"), bool(body.get("rebuild")), editable)
        if data.get("error"): return {"status": "unavailable", "message": data["error"]}
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/movement/init", e)

@router.post("/wflow/init")
async def dashboard_wflow_init(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await _body(request); project = _project(body, user)
        # The page remembers the last scenario in the browser (one key for ALL projects), so the requested name
        # may belong to another project or to a scenario without output -> only accept a scenario of THIS
        # project that has a Wflow run output; otherwise open the default one (newest run)
        status = await asyncio.to_thread(dext.wflow_status, project)
        runs = [s["name"] for s in status.get("scenarios", []) if s.get("has_output")]
        if not runs:
            return {"status": "unavailable", "message": f"Project '{project}': {status.get('reason') or 'no Wflow run output.'}"}
        requested = body.get("flowName")
        flow = requested if requested in runs else status.get("default")
        fc = importlib.import_module("services.flow_connection")
        if fc.cache_busy(fc.wflow_dir(project, flow), constants.DASH_VIEW_DIR):
            return {"status": "unavailable", "message": f"Scenario '{flow}': data is being prepared by another tool, try again in a moment."}
        editable = functions.can_edit_project(request, body.get("projectName"), user)
        data = await asyncio.to_thread(dext.wflow_init, project, flow, body.get("res"), bool(body.get("rebuild")), editable)
        if data.get("error"): return {"status": "unavailable", "message": f"Scenario '{flow}': {data['error']}"}
        if requested and requested != flow: data["fallback_from"] = requested
        return {"status": "ok", **data}
    except Exception as e: functions.error("/dashboard/wflow/init", e)

def _wflow_ctx(project_name: str, flow: str, user):
    project = _project({"projectName": project_name}, user)
    return dext.wflow_context(project, flow)

@router.get("/wflow/mask")
async def dashboard_wflow_mask(request: Request, project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), user=Depends(functions.basic_auth)):
    try:
        model, _, fc = await asyncio.to_thread(_wflow_ctx, project_name, flow, user)
        import numpy as np
        m = np.load(os.path.join(fc.model_paths(model, constants.DASH_VIEW_DIR)["cache"], "mask.npy"))
        return fc.get_bin(request, np.ascontiguousarray(m, dtype=np.uint8).tobytes())
    except Exception as e: functions.error("/dashboard/wflow/mask", e, 404)

@router.get("/wflow/rivers")
async def dashboard_wflow_rivers(project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), user=Depends(functions.basic_auth)):
    try:
        model, _, fc = await asyncio.to_thread(_wflow_ctx, project_name, flow, user)
        path = os.path.join(fc.model_paths(model, constants.DASH_VIEW_DIR)["cache"], "rivers.geojson")
        if not os.path.exists(path):
            return JSONResponse({"type": "FeatureCollection", "features": []})
        return FileResponse(path, media_type="application/geo+json")
    except Exception as e: functions.error("/dashboard/wflow/rivers", e, 404)

@router.get("/wflow/geometry/{kind}")
async def dashboard_wflow_geometry(kind: str, project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), user=Depends(functions.basic_auth)):
    if kind not in ("basins", "water"):
        return JSONResponse({"status": "error", "message": "kind must be basins or water"}, status_code=400)
    try:
        project = _project({"projectName": project_name}, user)
        return JSONResponse(await asyncio.to_thread(dext.wflow_geometry, project, flow, kind))
    except Exception as e: functions.error("/dashboard/wflow/geometry", e, 404)

@router.get("/wflow/frame/{var}/{i}")
async def dashboard_wflow_frame(var: str, i: int, request: Request, project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), user=Depends(functions.basic_auth)):
    try:
        model, meta, fc = await asyncio.to_thread(_wflow_ctx, project_name, flow, user)
        if var not in meta.get("variables", {}):
            return JSONResponse({"status": "error", "message": f"Unknown variable {var}"}, status_code=404)
        if not 0 <= i < len(meta.get("times", [])):
            return JSONResponse({"status": "error", "message": f"Frame {i} out of range"}, status_code=404)
        data = await asyncio.to_thread(fc.frame_bytes, model, meta, var, i, constants.DASH_VIEW_DIR)
        return fc.get_bin(request, data)
    except Exception as e: functions.error("/dashboard/wflow/frame", e, 404)

def _bin(request: Request, data: bytes, headers: Optional[dict] = None):
    headers = {"Cache-Control": "private, max-age=86400", **(headers or {})}
    if "gzip" in request.headers.get("accept-encoding", "") and len(data) > 2048:
        data = gzip.compress(data, compresslevel=1, mtime=0)
        headers.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(data, media_type="application/octet-stream", headers=headers)

@router.get("/movement/mask")
async def dashboard_movement_mask(request: Request, 
    project_name: str = Query(alias="projectName"), user=Depends(functions.basic_auth)):
    try:
        project = _project({"projectName": project_name}, user)
        return _bin(request, await asyncio.to_thread(dext.movement_mask_bytes, project))
    except Exception as e: functions.error("/dashboard/movement/mask", e, 404)

@router.get("/movement/frame/{i}")
async def dashboard_movement_frame(i: int, request: Request, 
    project_name: str = Query(alias="projectName"), user=Depends(functions.basic_auth)):
    """Frame i: int16 u | v | depth on the valid cells (reads frames.npy directly, no /init_movement needed)."""
    try:
        project = _project({"projectName": project_name}, user)
        return _bin(request, await asyncio.to_thread(dext.movement_frame_bytes, project, i))
    except Exception as e: functions.error("/dashboard/movement/frame", e, 404)

@router.get("/wflow/velocity/{i}")
async def dashboard_wflow_velocity(i: int, request: Request, project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), user=Depends(functions.basic_auth)):
    """Wflow velocity field at step i: float16 (2, Nv) = u (east), v (north) m/s on the mask cells; NaN = dry.
    Reads the dashboard's own cache (viewer), not the Flow Estimation cache."""
    try:
        model, meta, fc = await asyncio.to_thread(_wflow_ctx, project_name, flow, user)
        if not meta.get("velocity"):
            return JSONResponse({"status": "error", "message": "No velocity field in this Wflow output "
                "(needs overland_flow / river_discharge on the grid)."}, status_code=404)
        if not 0 <= i < len(meta.get("times", [])):
            return JSONResponse({"status": "error", "message": f"Frame {i} out of range"}, status_code=404)
        data = await asyncio.to_thread(fc.velocity_bytes, model, meta, i, constants.DASH_VIEW_DIR)
        return fc.get_bin(request, data)
    except Exception as e: functions.error("/dashboard/wflow/velocity", e, 404)

@router.get("/wflow/stat/{var}/{stat}")
async def dashboard_wflow_stat(var: str, stat: str, request: Request, project_name: str = Query(alias="projectName"),
    flow: str = Query(alias="flowName"), threshold: float = Query(None), user=Depends(functions.basic_auth)):
    try:
        project = _project({"projectName": project_name}, user)
        data, lo, hi = await asyncio.to_thread(dext.wflow_stat, project, flow, var, stat, threshold)
        _, _, fc = await asyncio.to_thread(dext.wflow_context, project, flow)
        return fc.get_bin(request, data, {"X-Stat-Min": f"{lo:g}", "X-Stat-Max": f"{hi:g}",
            "Access-Control-Expose-Headers": "X-Stat-Min, X-Stat-Max"})
    except (ValueError, KeyError, FileNotFoundError) as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=400)
    except Exception as e: functions.error("/dashboard/wflow/stat", e)