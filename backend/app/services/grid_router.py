import os, json, tempfile, threading, time
from fastapi import UploadFile, File, APIRouter, Request, Depends, Form
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from services import functions, grid_functions, constants
from config import PROJECT_ROOT
from shapely.geometry import Point, Polygon
import numpy as np, geopandas as gpd
import pandas as pd, dask.array as da
from meshkernel import GeometryList

router, processes = APIRouter(), {}
SCRATCH = "__scratch__"                 # prefix of the cache key used when no project is selected
SCRATCH_TTL = 6 * 3600                  # scratch caches not used for 6 h are dropped (they hold whole grids)
NO_GRID = "No grid in memory. Generate or optimize a grid first."
_CACHE_LOCK = threading.Lock()

def _error(message: str, **kw) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, **kw)

def _user_id(user) -> str:
    if isinstance(user, str): return user
    if isinstance(user, dict): return str(user.get('username') or user.get('id') or user)
    return str(getattr(user, 'username', None) or getattr(user, 'id', None) or user)

def workspace(body: dict | None, user) -> tuple[str, bool]:
    """(cache key, has_project). With a project: the project name from project_definer (as before).
    Without: '__scratch__:<user>[:<workspaceId>]' - the optional 'workspaceId' sent by the page keeps two
    browser tabs of the same user apart."""
    body = body or {}
    name = body.get('projectName')
    name = name.strip() if isinstance(name, str) else name
    if name and name not in ('null', 'undefined', 'None'):
        project_name, _ = functions.project_definer(name, user)
        return project_name, True
    tab = str(body.get('workspaceId') or '').strip()[:64]
    return f"{SCRATCH}:{_user_id(user)}" + (f":{tab}" if tab else ""), False

def _busy(key: str) -> bool:
    return any((processes.get(f"{key}:{kind}") or {}).get("status") in ("running", "finalizing")
        for kind in ("grid_optimization", "grid_local_optimization"))

def cache_of(request: Request, key: str) -> dict:
    """The in-memory cache of a workspace (created when missing). Old, idle scratch caches are dropped here."""
    now = time.time()
    with _CACHE_LOCK:
        root = getattr(request.app.state, 'project_cache', None)
        if not isinstance(root, dict):
            root = {}; request.app.state.project_cache = root
        for k in [k for k, v in root.items() if isinstance(k, str) and k.startswith(SCRATCH) and k != key
                and isinstance(v, dict) and now - v.get('_touched', now) > SCRATCH_TTL and not _busy(k)]:
            root.pop(k, None)
        cache = root.setdefault(key, {})
        if key.startswith(SCRATCH): cache['_touched'] = now
        return cache

def _process_key(key: str, body: dict) -> str:
    """{local: true} -> the local optimization of the workspace, otherwise the optimization of the whole grid."""
    return f"{key}:grid_local_optimization" if body.get('local') else f"{key}:grid_optimization"

@router.post("/polygon_generator")
def polygon_generator(body: dict = Depends(functions.json_body)):
    try:
        points = body.get('points', None)
        vertices = [{"id": i, "geometry": Point((coord[1], coord[0]))} for i, coord in enumerate(points)]
        point = gpd.GeoDataFrame(vertices, geometry="geometry", crs="EPSG:4326")
        coords = [(lon, lat) for lat, lon in points]
        data = { "Name": ["Unknown"], "Region": ["Unknown"], "max": ["Unknown"],
            "min": ["Unknown"], "avg": ["Unknown"]}
        gdf = gpd.GeoDataFrame(data=data, geometry=[Polygon(coords)], crs="EPSG:4326")
        temp_gdf = gdf.to_crs(gdf.estimate_utm_crs())
        gdf['perimeter'] = round(temp_gdf['geometry'].iloc[0].length, 2)
        gdf['area'] = round(temp_gdf['geometry'].iloc[0].area, 2)
        result = {"polygon": json.loads(gdf.to_json()), "point": json.loads(point.to_json())}
        return JSONResponse({'status': 'ok', 'content': result})
    except Exception as e: functions.error('/polygon_generator', e)

@router.post("/init_lakes")
def init_lakes(body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        lake_json, _ = grid_functions.lake_generation()
        with open(lake_json, 'r', encoding='utf-8') as f:
            result = json.load(f)
        return JSONResponse({'content': result, 'status': 'ok'})
    except grid_functions.GridError as e: return _error(str(e))   # no lake database
    except Exception as e: functions.error('/init_lakes', e)

@router.post("/load_lakes")
def load_lakes(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        lake = body.get('lakeName') or 'all'
        lake_db, depth_db = grid_functions.shared_lake_db()
        if lake != 'all':
            lake_data = lake_db[lake_db['name'] == lake].copy()
            if lake_data.empty: return _error('Lake not found.')
            lake_id = lake_data['id'].iloc[0]
            depth_data = depth_db[depth_db.index == lake_id].copy()
            d = depth_data['depth']
            lake_data['min'] = round(float(d.min()), 2) if d.size else None
            lake_data['max'] = round(float(d.max()), 2) if d.size else None
            lake_data['avg'] = round(float(d.mean()), 2) if d.size else None
        else: lake_data, depth_data = lake_db.copy(), None
        lake_data["geometry"] = lake_data.geometry.apply(lambda geo: grid_functions.remove_holes(geo, None))
        temp = lake_data.to_crs(lake_data.estimate_utm_crs())
        lake_data['perimeter'] = temp.geometry.apply(
            lambda g: round(g.exterior.length if isinstance(g, Polygon)
                else sum(p.exterior.length for p in g.geoms), 2))
        key, _ = workspace(body, user); cache = cache_of(request, key)
        cache['lake'], cache['depth'] = lake_data, depth_data
        contents = {'lake': json.loads(lake_data.to_json()),
            'depth': json.loads(depth_data.to_json()) if depth_data is not None else None}
        return JSONResponse({'status': 'ok', 'content': contents})
    except grid_functions.GridError as e: return _error(str(e))
    except Exception as e: functions.error('/load_lakes', e)

@router.post("/search_lake")
def search_lake(body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        try: _, lake_name_path = grid_functions.lake_generation()
        except grid_functions.GridError as e: return _error(str(e))
        with open(lake_name_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        name = str(body.get('name') or '').strip().lower()
        result = data if not name else [x for x in data if name in x.lower()]
        return JSONResponse({'status': 'ok', 'content': result})
    except Exception as e: functions.error('/search_lake', e)

@router.post("/export_depth")
def export_depth(body: dict = Depends(functions.json_body)):
    try:
        data = body.get('depthData')
        depth = gpd.GeoDataFrame.from_features(
            data['features'] if data['type'] == 'FeatureCollection' else [data], crs="EPSG:4326")
        depth['geometry'] = depth['geometry'].centroid
        depth['Latitude'], depth['Longitude'], depth['Depth'] = depth.geometry.y, depth.geometry.x, depth['value']
        depth = depth[['Latitude', 'Longitude', 'Depth', 'geometry']]
        return JSONResponse({'status': 'ok', 'content': json.loads(depth.to_json())})
    except Exception as e: functions.error('/export_depth', e)

@router.post("/vertex_generator")
def vertex_generator(body: dict = Depends(functions.json_body)):
    try:
        polygon = gpd.GeoDataFrame.from_features(body.get('polygon')["features"], crs="EPSG:4326")
        coords, polygon = [], polygon["geometry"].iloc[0]
        if polygon.geom_type == "Polygon": coords = list(polygon.exterior.coords)
        elif polygon.geom_type == "MultiPolygon":
            for poly in polygon.geoms:
                coords.extend(list(poly.exterior.coords))
        vertices = [{"id": i, "coord": Point((coord[0], coord[1]))} for i, coord in enumerate(coords)]
        point = gpd.GeoDataFrame(vertices, geometry="coord", crs="EPSG:4326")
        return JSONResponse({'status': 'ok', 'content': json.loads(point.to_json())})
    except Exception as e: functions.error('/vertex_generator', e)

@router.post("/vertex_refiner")
def vertex_refiner(body: dict = Depends(functions.json_body)):
    try:
        start_point, end_point = int(body.get('startPoint')), int(body.get('endPoint'))
        polygon, distance = body.get('polygon', None), body.get('distance')
        if not polygon or len(polygon) < 3: return _error("Invalid polygon")
        poly = Polygon([(p[1], p[0]) for p in polygon])
        polygon_wgs84 = gpd.GeoDataFrame(geometry=[poly], crs="EPSG:4326")
        crs = polygon_wgs84.estimate_utm_crs()
        polygon_xy = polygon_wgs84.to_crs(crs)
        boundary = polygon_xy["geometry"].iloc[0].exterior
        boundary_coords = list(boundary.coords)
        if start_point == end_point: return _error("Start and end point must be different")
        start_dis = boundary.project(Point(boundary_coords[start_point]))
        end_dis = boundary.project(Point(boundary_coords[end_point]))
        total_length = boundary.length
        if end_dis < start_dis:
            distances = np.concatenate([np.arange(start_dis, total_length, distance),
                np.arange(0, end_dis, distance)])
        else: distances = np.arange(start_dis, end_dis, distance)
        if len(distances) == 0:
            return _error("Distance too large for selected segment.")
        points = [boundary.interpolate(d) for d in distances]
        new_point_xy = [Point((p.x, p.y)) for p in points]
        temp = gpd.GeoDataFrame(geometry=new_point_xy, crs=crs).to_crs("EPSG:4326")
        new_point_wgs84 = [[p.y, p.x] for p in temp['geometry'].values]
        if start_point < end_point: polygon_new = (polygon[:start_point] + new_point_wgs84 + polygon[end_point:])
        else: polygon_new = (new_point_wgs84 + polygon[end_point:start_point])
        if polygon_new[0] != polygon_new[-1]: polygon_new.append(polygon_new[0])
        vertices = [{"id": i, "geometry": Point((coord[1], coord[0]))} for i, coord in enumerate(polygon_new)]
        point = gpd.GeoDataFrame(vertices, geometry="geometry", crs="EPSG:4326")
        poly_new = Polygon([(p.x, p.y) for p in point['geometry'].values])
        lake_db = gpd.GeoDataFrame(geometry=[poly_new], crs="EPSG:4326")
        return JSONResponse({
            'status': 'ok', 'content': {"polygon": json.loads(lake_db.to_json()), 
            "point": json.loads(point.to_json())}
        })
    except Exception as e: functions.error('/vertex_refiner', e)

@router.post("/vertex_mover")
def vertex_mover(body: dict = Depends(functions.json_body)):
    try:
        points = np.array(body.get('pointCollection'))
        vertices = [{"id": i, "geometry": Point((coord[1], coord[0]))} for i, coord in enumerate(points)]
        point = gpd.GeoDataFrame(vertices, geometry="geometry", crs="EPSG:4326")
        poly = Polygon([(p.x, p.y) for p in point['geometry'].values])
        gdf = gpd.GeoDataFrame(geometry=[poly], crs="EPSG:4326")
        contents = {"polygon": json.loads(gdf.to_json()), "point": json.loads(point.to_json())}
        return JSONResponse({'status': 'ok', 'content': contents})
    except Exception as e: functions.error('/vertex_mover', e)

@router.post("/vertex_remover")
def vertex_remover(body: dict = Depends(functions.json_body)):
    try:
        start_point, end_point = int(body.get('startPoint')), int(body.get('endPoint'))
        polygon = body.get('polygon', None)
        if not polygon or len(polygon) < 3: return _error("Invalid polygon.")
        n = len(polygon)
        if not (0 <= start_point < n and 0 <= end_point < n):
            return _error("Invalid start or end point index.")
        if start_point <= end_point: polygon_new = polygon[:start_point + 1] + polygon[end_point:]
        else: polygon_new = polygon[:end_point + 1] + polygon[start_point:]
        if len(polygon_new) < 3: return _error("Polygon must have at least 3 vertices.")
        vertices = [{"id": i, "geometry": Point((coord[1], coord[0]))} for i, coord in enumerate(polygon_new)]
        point = gpd.GeoDataFrame(vertices, geometry="geometry", crs="EPSG:4326")
        poly_new = Polygon([(p.x, p.y) for p in point['geometry'].values])
        gdf = gpd.GeoDataFrame(geometry=[poly_new], crs="EPSG:4326")
        contents = {"polygon": json.loads(gdf.to_json()), "point": json.loads(point.to_json())}
        return JSONResponse({'status': 'ok', 'content': contents})
    except Exception as e: functions.error('/vertex_remover', e)

@router.post("/grid_creator")
async def grid_creator(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        key, _ = workspace(body, user)
        try: points = np.asarray(body.get('pointCollection') or [], dtype=float)
        except (TypeError, ValueError): return _error("Invalid vertex coordinates.")
        if points.ndim != 2 or points.shape[1] != 2 or points.shape[0] < 3:
            return _error("Polygon must have at least 3 vertexes.")
        try:
            mk, grid_uds, content, mk_crs = await run_in_threadpool(
                grid_functions.grid_creator_sync, points, body.get('levelValue'))
        except grid_functions.GridError as e: return _error(str(e))
        cache = cache_of(request, key)
        cache['grid_uds'], cache['mk'], cache['mk_crs'] = grid_uds, mk, mk_crs
        cache.pop('local_undo', None)          # a new grid: nothing to undo any more
        return JSONResponse({'status': 'ok', 'content': content})
    except Exception as e: functions.error('/grid_creator', e)

@router.post("/grid_ortho")
def grid_ortho(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        key, _ = workspace(body, user)
        cache = cache_of(request, key)
        mk = cache.get('mk')
        if mk is None: return _error(NO_GRID)
        mk_crs = cache.get('mk_crs', "EPSG:4326")
        mesh = mk.mesh2d_get()
        gdf = gpd.GeoDataFrame(geometry=gpd.points_from_xy(mesh.edge_x, mesh.edge_y), crs=mk_crs)
        gdf['orth'] = np.round(mk.mesh2d_get_orthogonality().values, 4)
        gdf = gdf[gdf.orth != -999]
        if mk_crs != "EPSG:4326": gdf = gdf.to_crs("EPSG:4326")
        values = gdf['orth'].to_numpy(dtype=float)
        if len(values) == 0: return _error("No valid orthogonality values found.")
        return JSONResponse({'status': 'ok', 'content': {"min": float(values.min()), "max": float(values.max()),
            "data": json.loads(gdf.to_json())}})
    except Exception as e: functions.error('/grid_ortho', e)

@router.post("/grid_quality_check")
def grid_quality_check(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        key, _ = workspace(body, user)
        cache = cache_of(request, key)
        mk = cache.get('mk')
        if mk is None: return _error(NO_GRID)
        report = grid_functions.grid_quality_report(mk, cache.get('mk_crs', "EPSG:4326"))
        # Depth of the grid nodes: the interpolated nodes only live on the page, so they are sent with the request
        point_data, depth_values = body.get('gridPoints'), []
        if point_data and point_data.get('type'):
            features = point_data['features'] if point_data['type'] == 'FeatureCollection' else [point_data]
            depth_values = [next((v for k, v in (f.get('properties') or {}).items() if k.lower() == 'depth'), None)
                for f in features]
            depth_values = pd.to_numeric(pd.Series(depth_values, dtype=object), errors='coerce').to_numpy(dtype=float)
        depth = grid_functions.check_depth_values(depth_values)
        if not depth["has_depth"]:
            depth["hint"] = ("Please interpolate the depth for the grid nodes (Interpolate) before saving the grid. "
                "Otherwise the HYD simulation cannot be run correctly.")
        report['depth'] = depth
        return JSONResponse({'status': 'ok', 'content': report})
    except Exception as e: functions.error('/grid_quality_check', e)

@router.post("/grid_fix_small_links")
def grid_fix_small_links(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        key, _ = workspace(body, user)
        if _busy(key): return _error("Wait until the optimization finishes.")
        try: result = grid_functions.fix_cached_grid_small_links(cache_of(request, key))
        except grid_functions.GridError as e: return _error(str(e))
        message = (f"Removed {result['small_links']} small flow link(s) "
            f"({result['removed_cells']} cells merged). Small flow links left: {result['left']}.")
        return JSONResponse({'status': 'ok', 'message': message, 'content': result['content']})
    except Exception as e: functions.error('/grid_fix_small_links', e)

@router.post("/check_grid_optimization")
async def check_grid_optimization(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        key, _ = workspace(body, user)
        process_key = _process_key(key, body)
        info = processes.get(process_key)
        if not info:
            return JSONResponse({"status": "not_started", "progress": 0, "message": 'No optimization running.', "his": []})
        if info["status"] in ("finished", "stopped"):
            processes.pop(process_key, None)
            return JSONResponse({"status": "finished", "progress": 100, "message": info["message"],
                "his": info["history"], "grid": info["grid"], "final_stats": info.get("final_stats")})
        if info["status"] == "failed":
            processes.pop(process_key, None)
            return JSONResponse({"status": "failed", "progress": info["progress"], "message": info["message"], "his": []})
        return JSONResponse({"status": info["status"], "progress": info["progress"],
            "message": info["message"], "his": info["history"]})
    except Exception as e: functions.error('/check_grid_optimization', e)

# Start a optimization
@router.post("/start_grid_optimization")
async def start_grid_optimization(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        key, _ = workspace(body, user)
        process_key = f"{key}:grid_optimization"
        cache = cache_of(request, key)
        lock = request.app.state.redis.lock(process_key, timeout=1000, blocking_timeout=10)
        async with lock:
            info = processes.get(process_key)
            local = processes.get(f"{key}:grid_local_optimization")
            if local and local["status"] in ("running", "finalizing"):
                return _error("A local optimization is running. Wait until it finishes.")
            if info and info["status"] == "running":               # already running: report progress
                return JSONResponse({"status": info["status"], "progress": info["progress"],
                    "message": info["message"], "his": info["history"]})
            # validate BEFORE marking the process as running (an early return must not leave it "running")
            auto_mode, custom_mode = bool(body.get('autoMode')), bool(body.get('customMode'))
            if not (auto_mode or custom_mode):
                return _error('Select at least Auto mode or Custom mode.')
            try: iterations = int(body.get('iterations'))
            except (TypeError, ValueError): iterations = 0
            if not 1 <= iterations <= 5000:
                return _error('Iterations must be a whole number between 1 and 5000.')
            level_range = None
            if custom_mode:    # the level range only matters for custom mode
                try: level_from, level_to = float(body.get('levelFrom')), float(body.get('levelTo'))
                except (TypeError, ValueError): level_from = level_to = 0.0
                if not (0 < level_from < level_to):
                    return _error('Level range must satisfy 0 < From < To.')
                level_range = [level_from, level_to]
            try: points = np.asarray(body.get('pointCollection') or [], dtype=float)
            except (TypeError, ValueError): return _error("Invalid vertex coordinates.")
            if points.ndim != 2 or points.shape[1] != 2 or points.shape[0] < 3:
                return _error("Polygon must have at least 3 vertexes.")
            gdf = gpd.GeoDataFrame(geometry=gpd.points_from_xy(points[:, 1], points[:, 0]), crs="EPSG:4326")
            utm_crs = gdf.estimate_utm_crs()
            utm_crs_str = utm_crs.to_string() if utm_crs is not None else "EPSG:4326"
            gdf_proj = gdf.to_crs(utm_crs)
            x = np.array(gdf_proj.geometry.x.to_numpy(), dtype=np.float64, copy=True)
            y = np.array(gdf_proj.geometry.y.to_numpy(), dtype=np.float64, copy=True)
            try: x, y = grid_functions.clean_ring(x, y)
            except grid_functions.GridError as e: return _error(str(e))
            polygon = GeometryList(x, y)
            modes = (['auto'] if auto_mode else []) + (['custom'] if custom_mode else [])
            params = {"level": level_range, "mode": modes,
                "outer_iterations": [1, 10], "boundary_iterations": [1, 50],
                "inner_iterations": [1, 50], "smoothing_factor": [0, 1]}
            # everything is valid: now mark it as running and start
            processes[process_key] = {"status": "running", "progress": 0.0, "history": [], "grid": None,
                "message": 'Preparing data for optimization ...', "stop": False}
            threading.Thread(target=grid_functions.run_grid_optimization, name=f"grid-opt:{process_key}", daemon=True,
                args=(processes, process_key, iterations, polygon, params, cache, utm_crs_str)).start()
        return JSONResponse({"status": "ok", "message": "Grid optimization started."})
    except Exception as e: functions.error('/start_grid_optimization', e)

# Local optimization: only the nodes inside the selected areas move
@router.post("/grid_worst_links")
def grid_worst_links(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        key, _ = workspace(body, user)
        cache = cache_of(request, key)
        mk = cache.get('mk')
        if mk is None: return _error(NO_GRID)
        try: count = min(max(int(body.get('count') or 10), 1), 100)
        except (TypeError, ValueError): count = 10
        links = grid_functions.worst_links(mk, cache.get('mk_crs', "EPSG:4326"), count)
        return JSONResponse({'status': 'ok', 'content': links})
    except Exception as e: functions.error('/grid_worst_links', e)

@router.post("/start_local_optimization")
async def start_local_optimization(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        key, _ = workspace(body, user)
        cache = cache_of(request, key)
        if cache.get('mk') is None: return _error(NO_GRID)
        areas = body.get('areas') or []
        if not isinstance(areas, list) or not areas:
            return _error("Select at least one area on the grid.")
        try: iterations = int(body.get('iterations'))
        except (TypeError, ValueError): iterations = 0
        if not 1 <= iterations <= 2000:
            return _error('Iterations must be a whole number between 1 and 2000.')
        try: band_cells = float(body.get('bandCells', 1))
        except (TypeError, ValueError): band_cells = -1
        if not 0 <= band_cells <= 5:
            return _error('Transition band must be between 0 and 5 cells.')
        process_key = f"{key}:grid_local_optimization"
        lock = request.app.state.redis.lock(process_key, timeout=1000, blocking_timeout=10)
        async with lock:
            if _busy(key): return _error("An optimization is already running for this grid.")
            space = {"outer_iterations": [1, 10], "boundary_iterations": [1, 50],
                "inner_iterations": [1, 50], "smoothing_factor": [0, 1]}
            processes[process_key] = {"status": "running", "progress": 0.0, "history": [], "grid": None,
                "message": 'Preparing the local optimization ...', "stop": False, "before": {"zone": {}, "grid": {}}}
            threading.Thread(target=grid_functions.run_local_optimization, name=f"grid-local:{process_key}", daemon=True,
                args=(processes, process_key, iterations, areas, band_cells, space, cache)).start()
        return JSONResponse({"status": "ok", "message": "Local optimization started."})
    except Exception as e: functions.error('/start_local_optimization', e)

@router.post("/undo_local_optimization")
def undo_local_optimization(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        key, _ = workspace(body, user)
        if _busy(key): return _error("Wait until the optimization finishes.")
        try: content = grid_functions.undo_local_optimization(cache_of(request, key))
        except grid_functions.GridError as e: return _error(str(e))
        return JSONResponse({'status': 'ok', 'content': content,
            'message': 'The grid from before the last local optimization is back.'})
    except Exception as e: functions.error('/undo_local_optimization', e)

@router.post("/stop_grid_optimization")
def stop_grid_optimization(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        key, _ = workspace(body, user)
        info = processes.get(_process_key(key, body))
        if not info: return _error("No optimization running.")
        if info["status"] == "running":
            info["stop"] = True
            # kept as 'error' as before (the page shows this message as a warning)
            return _error("Optimization stopped by user. The grid will be created with the current best parameters.")
        return JSONResponse({"status": "ok"})
    except Exception as e: functions.error('/stop_grid_optimization', e)

@router.post("/grid_checker")
def grid_checker(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        key, has_project = workspace(body, user)
        if not has_project: return JSONResponse({'status': 'ok'})     # nothing is stored on the server: no clash
        grid_name = os.path.basename(str(body.get('gridName') or ''))  # no '../' out of the grids folder
        if not grid_name: return _error("Grid name is missing.")
        grid_path = os.path.join(PROJECT_ROOT, key, "grids", grid_name)
        return JSONResponse({'status': 'error' if os.path.exists(grid_path) else 'ok'})
    except Exception as e: functions.error('/grid_checker', e)

@router.post("/grid_interpolation_upload")
def grid_interpolation_upload(projectName: str | None = Form(None), workspaceId: str | None = Form(None),
    file: UploadFile = File(...), user=Depends(functions.basic_auth)):
    try:
        key, has_project = workspace({'projectName': projectName, 'workspaceId': workspaceId}, user)
        df = pd.read_csv(file.file, low_memory=False)
        missing_columns = [col for col in ('Lat', 'Lon', 'Depth') if col not in df.columns]
        if missing_columns:
            return _error(f"Missing required columns: {', '.join(missing_columns)}", status_code=400)
        content = gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(x=df['Lon'], y=df['Lat']), crs="EPSG:4326")
        if has_project:
            # Depth points for the dashboard: <project>/others/bathymetry__<uploaded file name>.csv (one file per upload)
            df.to_csv(functions.context_file(key, 'bathymetry', file.filename, '.csv'), index=False)
        return JSONResponse({'status': 'ok', 'content': json.loads(content.to_json()), 'saved': has_project})
    except Exception as e: functions.error('/grid_interpolation_upload', e)
    finally: file.file.close()

@router.post("/grid_interpolation")
def grid_interpolation(body: dict = Depends(functions.json_body)):
    try:
        data_point, data_grid = np.array(body.get('pointCollection')), body.get('grid')
        grid = gpd.GeoDataFrame.from_features(
            data_grid['features'] if data_grid['type'] == 'FeatureCollection' else [data_grid], crs="EPSG:4326")
        points = pd.DataFrame(data_point, columns=['lat', 'lon', 'depth'])
        x_array = points['lon'].to_numpy(dtype=float)
        y_array = points['lat'].to_numpy(dtype=float)
        z_array = points['depth'].to_numpy(dtype=float)
        nodes = functions.nodes_from_grid(grid)
        nodes['Depth'] = functions.interpolation_Z(nodes, x_array, y_array, z_array, geo_type='point')
        return JSONResponse({'status': 'ok', 'content': json.loads(nodes.to_json())})
    except Exception as e: functions.error('/grid_interpolation', e)

@router.post("/grid_saver")
def grid_saver(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    temp_path = None
    try:
        key, _ = workspace(body, user)
        point_data = body.get('gridPoints')
        if not point_data or not point_data.get('type'):
            return _error("No interpolated grid points. Generate and interpolate the grid first.")
        grid_uds = cache_of(request, key).get('grid_uds')
        if grid_uds is None: return _error(NO_GRID)
        points = gpd.GeoDataFrame.from_features(
            point_data['features'] if point_data['type'] == 'FeatureCollection' else [point_data], crs="EPSG:4326")
        points['lat'], points['lon'] = points.geometry.y, points.geometry.x
        depth_col = next((c for c in points.columns if c.lower() == 'depth'), None)   # interpolated nodes carry 'Depth'
        if depth_col is None:
            return _error("The interpolated points have no depth values. Interpolate the grid again.")
        # Target = the grid nodes IN NODE ORDER (mesh2d_node_z[i] belongs to node i)
        node_x = np.asarray(grid_uds['mesh2d_node_x'].values, dtype=float)
        node_y = np.asarray(grid_uds['mesh2d_node_y'].values, dtype=float)
        nodes = gpd.GeoDataFrame(geometry=gpd.points_from_xy(node_x, node_y), crs="EPSG:4326")
        depth = functions.interpolation_Z(nodes, points['lon'].to_numpy(dtype=float),
            points['lat'].to_numpy(dtype=float), points[depth_col].to_numpy(dtype=float), geo_type='point')
        depth, flipped = grid_functions.to_bed_level(depth)   # positive depths -> negative bed levels
        try: min_depth = float(body.get('minDepth', constants.GRID_MIN_DEPTH))
        except (TypeError, ValueError): min_depth = constants.GRID_MIN_DEPTH
        depth, n_shallow = grid_functions.apply_min_depth(depth, max(min_depth, 0.0))
        grid_uds['mesh2d_node_z'] = (("mesh2d_nNodes",), da.from_array(depth))
        with tempfile.NamedTemporaryFile(suffix='_net.nc', delete=False) as temp_file:
            temp_path = temp_file.name
        grid_functions.save_dflowfm_net(grid_uds, temp_path, node_z=depth)
        def file_iterator(path=temp_path):
            try:
                with open(path, 'rb') as f:
                    while chunk := f.read(1024 * 1024):
                        yield chunk
            finally:
                if os.path.exists(path): os.remove(path)
        return StreamingResponse(file_iterator(), media_type="application/x-netcdf",
            headers={"X-Depth-Flipped": "1" if flipped else "0", "X-Min-Depth-Nodes": str(n_shallow)})
    except Exception as e:
        if temp_path and os.path.exists(temp_path): os.remove(temp_path)
        functions.error('/grid_saver', e)