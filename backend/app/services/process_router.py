import os, shutil, zipfile, json, msgpack, math, asyncio, httpx, dask
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, UploadFile, File, Form, Depends, Request, HTTPException, Query
from fastapi.responses import JSONResponse
from config import PROJECT_ROOT
from services import functions, constants, grid_functions
from services.dashboard_results import face_order
import geopandas as gpd, numpy as np, pandas as pd, xarray as xr, dask.array as da
from shapely.geometry import mapping

router = APIRouter()


@router.get("/github/latest-commit")
async def get_github_latest_commit(branch: str = Query(default="main")):
    token = os.getenv("GITHUB_TOKEN")
    username = os.getenv("GITHUB_OWNER", "Lam-V-Nguyen")
    repo = os.getenv("GITHUB_REPO", "HydroAI-Platform")
    if not token: raise HTTPException(status_code=500, detail="GitHub token is not configured")
    url = (f"https://api.github.com/repos/{username}/{repo}/commits")
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}", 
        "X-GitHub-Api-Version": "2022-11-28"}
    params = {"sha": branch, "per_page": 1}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(url, headers=headers, params=params)
        if response.status_code != 200:
            raise HTTPException(status_code=response.status_code, detail="Unable to retrieve GitHub commit")
        data = response.json()
        if not data: return {"date": None, "branch": branch}
        return {"date": data[0]["commit"]["committer"]["date"], "branch": branch, "sha": data[0]["sha"]}
    except httpx.RequestError: raise HTTPException(status_code=503,detail="Unable to connect to GitHub")

# Upload file from local computer to server
@router.post("/upload_data")
def upload_data(file: UploadFile = File(...), projectName: str = Form(...),
    fileName: str = Form(...), type: str = Form(...), user=Depends(functions.basic_auth)):
    project_name, _ = functions.project_definer(projectName, user)
    if (type == 'grid'): return upload_grid(file, project_name, fileName)
    elif (type == 'gis'): save_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "GIS"))
    else: return JSONResponse({"status": "error", "message": f"Invalid upload type: {type!r}"}, status_code=400)
    if not os.path.exists(save_dir): os.makedirs(save_dir)
    file_path = functions.safe_join(save_dir, fileName)
    try:
        if os.path.exists(file_path):
            return JSONResponse({"status": "error", "message": f"File '{fileName}' already exists."})
        zip_files = [f for f in os.listdir(save_dir) if f.endswith('.zip')]
        if len(zip_files) > 0:
            for f in zip_files: functions.safe_remove(os.path.normpath(os.path.join(save_dir, f)))
        temp_dir = os.path.normpath(os.path.join(save_dir, 'temp'))
        if os.path.exists(temp_dir): shutil.rmtree(temp_dir)
        with open(file_path, "wb") as f:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk: break
                f.write(chunk)
        if (file_path.endswith('.zip')):
            if not os.path.exists(temp_dir): os.makedirs(temp_dir)
            else: shutil.rmtree(temp_dir)
            try: functions.safe_extract(file_path, temp_dir)
            except (functions.UnsafeArchive, zipfile.BadZipFile) as e:
                functions.safe_remove(file_path); shutil.rmtree(temp_dir, ignore_errors=True)
                return JSONResponse({"status": "error", "message": f"Zip file refused: {e}"}, status_code=400)
            files = os.listdir(temp_dir)
            if (len(files) == 1 and os.path.isdir(os.path.normpath(os.path.join(temp_dir, files[0])))):
                temp_dir = os.path.normpath(os.path.join(temp_dir, files[0]))
                files = os.listdir(temp_dir)
            else: return JSONResponse({"status": 'error', "message": "Invalid zip file. File must contain one subfolder."})
            shp_files = [f for f in files if f.endswith('.shp')]
            if len(shp_files) > 0:
                for f in shp_files:
                    file_name = os.path.normpath(os.path.join(temp_dir, f))
                    gdf = gpd.read_file(file_name)
                    if gdf.empty: return JSONResponse({"status": 'error', "message": f"File '{f}' is empty."})
                    # Convert to WGS84 if not already
                    if gdf.crs is None: gdf.set_crs(epsg=4326, inplace=True)
                    if gdf.crs != '4326': gdf = gdf.to_crs(epsg=4326)
                    gdf["geometry"] = gdf.geometry.simplify(tolerance=0.0001, preserve_topology=True)
                    file_out = os.path.normpath(os.path.join(save_dir, f'{f.replace(".shp", "")}.geojson'))
                    gdf.to_file(file_out, driver='GeoJSON')
            functions.safe_remove(file_path); shutil.rmtree(temp_dir)
            if os.path.exists(temp_dir): shutil.rmtree(temp_dir)
        return JSONResponse({"status": "ok", "message": f"File '{file.filename}' uploaded successfully."})
    except Exception as e: functions.error('/upload_data', e)
    finally: 
        if file_path.endswith('.zip') and os.path.exists(file_path): functions.safe_remove(file_path)
        temp_dir = os.path.normpath(os.path.join(save_dir, 'temp'))
        if os.path.exists(temp_dir): shutil.rmtree(temp_dir)
        file.file.close()

def upload_grid(file: UploadFile, project_name: str, fileName: str):
    """New grid for a scenario: check it, set NetFile in the MDU, delete the old grid file and its backups."""
    input_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
    os.makedirs(input_dir, exist_ok=True)
    file_name = os.path.basename(fileName or file.filename or "")
    if not file_name.lower().endswith('.nc'):
        return JSONResponse({"status": "error", "message": "The grid must be a NetCDF file (*.nc)."})
    tmp_path = os.path.join(input_dir, f".upload_{file_name}.tmp")
    try:
        with open(tmp_path, "wb") as f:
            while chunk := file.file.read(1024 * 1024): f.write(chunk)
        try: 
            info = grid_functions.inspect_net_file(tmp_path)          # reject files D-Flow FM cannot read
            depth = grid_functions.check_node_depth(tmp_path)          # are the node depths interpolated?
        except grid_functions.GridError as e:
            return JSONResponse({"status": "error", "message": f"Invalid grid file '{file_name}': {e}"})
        mdu_path = os.path.join(input_dir, "FlowFM.mdu")
        if os.path.exists(mdu_path):
            result = grid_functions.update_scenario_grid(input_dir, mdu_path, tmp_path, new_name=file_name)
        else:                                                            # no MDU yet: only replace the file
            os.replace(tmp_path, os.path.join(input_dir, file_name))
            result = {"grid": file_name, "old_grid": None,
                "deleted": grid_functions.remove_old_grid_files(input_dir, keep_file=file_name)}
        message = f"Grid '{file_name}' uploaded successfully."
        if result["deleted"]: message += f"\nRemoved old grid file(s): {', '.join(result['deleted'])}."
        if info["small_links"]:
            message += (f"\n\nWarning: the grid has {info['small_links']} small flow link(s). D-Flow FM will stop on them; "
                "You will be asked to repair the grid when the HYD simulation fails, or use 'Check Grid' while processing the grid.")
        if not depth["has_depth"]: message += f"\n\nWarning: {depth['message']}\n{grid_functions.DEPTH_MISSING_HINT}"
        return JSONResponse({"status": "ok", "message": message, "content": {**result, **info}})
    except Exception as e: functions.error('/upload_data', e)
    finally:
        if os.path.exists(tmp_path): os.remove(tmp_path)
        file.file.close()

# Process data
async def process_internal(query: str, key: str, redis, project_cache, project_name: str, time_zone: str):
    # Redis reads stay on the event loop; reading/processing the datasets runs in a worker thread
    raw = None
    if key in ['wq_obs', 'wq_loads']: raw = await redis.hget(functions.cache_key(project_name), "waq_obs")
    elif key == 'substance_check': raw = await redis.hget(functions.cache_key(project_name), 'config')
    return await run_in_threadpool(_process_internal_sync, query, key, raw, project_cache, project_name, time_zone)

def _process_internal_sync(query: str, key: str, raw, project_cache, project_name: str, time_zone: str):
    # Internal function to process data
    message = ''
    if key == 'summary':
        dia_path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "output", "HYD", "FlowFM.dia"))
        hyd_his, waq_his = project_cache.get("hyd_his"), project_cache.get("waq_his")
        data = functions.getSummary(dia_path, [hyd_his, waq_his], time_zone)
    elif key == 'hyd_station':
        temp, message = functions.hydCreator(project_cache.get("hyd_his"))
        data = json.loads(temp.to_json())
    elif key in ['wq_obs', 'wq_loads']:
        waq_obs = msgpack.unpackb(raw, raw=False)
        data = json.loads(functions.obsCreator(waq_obs[key]).to_json())
    elif key == 'sources':
        data = json.loads(functions.sourceCreator(project_cache.get("hyd_his")).to_json())
    elif key == 'crosssections':
        temp, message = functions.crosssectionCreator(project_cache.get("hyd_his"))
        data = json.loads(temp.to_json())
    elif key == '_in-situ':
        name, station_id, typ = query.split('*')
        temp = functions.selectInsitu(project_cache.get("hyd_his"), project_cache.get("hyd_map"), name, station_id, typ, time_zone)
        data = { 'columns': temp.columns.tolist(), 'rows': temp.values.tolist() }
    elif key == 'substance_check':
        substance = msgpack.unpackb(raw, raw=False)[query]
        if len(substance) > 0: 
            data = sorted(substance)
            message = functions.valueToKeyConverter(data)
        else: data, message = None, f"No substance defined."
    elif key == 'substance':
        temp = functions.timeseriesCreator(project_cache.get("waq_his"), query, time_zone, 'nTimesDlwq')
        data = { 'columns': temp.columns.tolist(), 'rows': temp.values.tolist() }
    elif key == 'static':
        # Create static data for map
        grid, hyd_map = project_cache.get("grid"), project_cache.get("hyd_map")
        x = hyd_map['mesh2d_node_x'].data.compute()
        y = hyd_map['mesh2d_node_y'].data.compute()
        z = hyd_map['mesh2d_node_z'].data.compute()
        if 'depth' in query: values = functions.interpolation_Z(grid, x, y, z)
        else: values = z 
        # Convert GeoDataFrame to expected format
        fnm = functions.numberFormatter
        features = [{ "type": "Feature", "properties": {"index": idx}, 
            "geometry": mapping(row['geometry'])} for idx, row in grid.iterrows()]
        data = { 'meshes': { 'type': 'FeatureCollection', 'features': features }, 'values': values.tolist(),
            'min_max': [fnm(np.nanmin(values)).tolist(), fnm(np.nanmax(values)).tolist()]}
    else:
        # Create time series data
        temp = functions.timeseriesCreator(project_cache.get("hyd_his"), key, time_zone)
        data = {'columns': temp.columns.tolist(), 'rows': temp.values.tolist()}
    return message, data

@router.post("/process_data")
async def process_data(request: Request, user=Depends(functions.basic_auth)):
    try:
        # Get body data
        body = await request.json()
        query, key, redis = body.get('query'), body.get('key'), request.app.state.redis
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        project_cache = request.app.state.project_cache.setdefault(functions.cache_key(project_name))
        lock, time_zone = redis.lock(f"{project_name}:{key}", timeout=10), body.get('timeZone')
        async with lock:
            message, data = await process_internal(query, key, redis, project_cache, project_name, time_zone)
            if data is None: return JSONResponse({'status': 'error', 'message': message})
            return JSONResponse({'content': data, 'status': 'ok', 'message': message})
    except Exception as e: functions.error('/process_data', e)

@router.post("/initiate_options")
async def initiate_options(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        key, data, redis = body.get('key'), [], request.app.state.redis
        lock = redis.lock(f"{project_name}:initiate_options", timeout=10)
        async with lock:
            if key == 'vector': data = functions.getVectorNames()
            elif key == 'layer_hyd':
                layer_reverse_raw = await redis.hget(functions.cache_key(project_name), "layer_reverse_hyd")
                layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False)
                if layer_reverse: data = [(idx, value) for idx, value in layer_reverse.items()]
            elif key == 'sigma_waq':
                layer_reverse_raw = await redis.hget(functions.cache_key(project_name), "layer_reverse_waq")
                layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False)
                if layer_reverse: data = [(idx, value) for idx, value in layer_reverse.items()]
            elif key == 'thermocline_waq':
                config_raw = await redis.hget(functions.cache_key(project_name), "config")
                config = msgpack.unpackb(config_raw, raw=False)
                item = [x for x in config.keys() if x.startswith('waq_map_') and x.endswith('_selector')]
                if len(item) > 0: 
                    temp, temp_data = config[item[0]], []
                    for i in temp:
                        temp_data.append((i, i))
                    data = temp_data
            return JSONResponse({"status": 'ok', "content": data})
    except Exception as e: functions.error('/initiate_options', e)

def _waq_face_order(project_cache: dict):
    """WAQ map cell order -> order of project_cache['grid'] (built from the HYD map). Cached per WAQ dataset."""
    hyd_map, waq_map = project_cache.get("hyd_map"), project_cache.get("waq_map")
    if hyd_map is None or waq_map is None: return None
    hit = project_cache.get("waq_face_order")
    if hit is not None and hit[0] is waq_map: return hit[1]      # recomputed when another WAQ model is opened
    order = face_order(hyd_map, waq_map)
    project_cache["waq_face_order"] = (waq_map, order)
    return order

# Load general dynamic data
def _time_step(a, i):
    """One time step of a (time, cells) array – numpy or lazy xarray (only that step is read from disk)."""
    return np.asarray(a[i, :] if a.ndim == 2 else a)

def _layer_min_max(a, is_hyd: bool, order=None, label: str = "") -> tuple[float, float]:
    """Min / max over all time steps of the displayed (time, cells) array, ONLY on the cells drawn on the map
    (WAQ: the cells mapped onto the HYD mesh), without fill values (-999) and, for WAQ, without the tiny negative
    round-off concentrations DELWAQ writes (e.g. -2.6e-6). Logs where the max occurs (time step, map cell)."""
    if order is not None: a = a[..., order]               # same cells as on the map
    v = np.asarray(a, dtype=float)
    v = np.where(np.isfinite(v) & (v > constants.FILL_LIMIT), v, np.nan)
    if np.isnan(v).all(): return 0.0, 0.0
    vmin, vmax = float(np.nanmin(v)), float(np.nanmax(v))
    loc = np.unravel_index(int(np.nanargmax(v)), v.shape)
    print(f"[visualization] {label}: min={vmin:.4g}, max={vmax:.4g} at time step {loc[0] if v.ndim > 1 else '-'}"
        f" / map cell {loc[-1]} ({v.shape[0] if v.ndim > 1 else 1} steps, {v.shape[-1]} cells)", flush=True)
    if not is_hyd and vmin < 0 and abs(vmin) <= 1e-3 * max(abs(vmax), 1e-12): vmin = 0.0
    return vmin, vmax

def _layer_view(data_ds, var, name: str, is_hyd: bool, value_type: str, row_idx: int):
    """(time, cells) view of the selected layer, LAZY: nothing is read from disk here.
    HYD variables are (time, cells, layers), WAQ variables (time, layers, cells).
    WAQ on a z-layer grid: layers below the bed of a shallow cell are inactive (volume 0) and hold 0.0.
    They are masked (NaN = not drawn) and left out of the depth average."""
    if is_hyd: return var.mean(dim=var.dims[2], skipna=True) if value_type == 'Average' else var[:, :, row_idx]
    vol = data_ds['mesh2d_volume'] if 'mesh2d_volume' in data_ds else None
    if vol is not None and vol.dims != var.dims: vol = None
    if value_type == 'Average':
        name_2d = name.replace("mesh2d_", "mesh2d_2d_", 1)          # '<sub>_avg' of DELWAQ: volume-weighted mean
        if name_2d in data_ds: return data_ds[name_2d]
        layer_dim = var.dims[1]
        if vol is None: return var.mean(dim=layer_dim, skipna=True)
        w = vol.where(vol > 0)                                      # active layers only
        return (var * w).sum(dim=layer_dim, skipna=True) / w.sum(dim=layer_dim, skipna=True)
    layer = var[:, row_idx, :]
    return layer.where(vol[:, row_idx, :] > 0) if vol is not None else layer

def _grid_features(project_cache: dict) -> dict:
    """Mesh polygons as GeoJSON, built once per grid (was rebuilt with iterrows() on every map load)."""
    grid = project_cache["grid"]
    hit = project_cache.get("grid_features")
    if hit is not None and hit[0] is grid: return hit[1]
    fc = {'type': 'FeatureCollection', 'features': [{"type": "Feature", "properties": {"index": idx},
        "geometry": mapping(geom)} for idx, geom in zip(grid.index, grid.geometry)]}
    project_cache["grid_features"] = (grid, fc)
    return fc

def _local_timestamps(project_cache: dict, data_ds, time_column: str, time_zone) -> list:
    """Time axis in the user's time zone, cached per dataset / time zone."""
    cache = project_cache.setdefault("timestamps_cache", {})
    k = (id(data_ds), time_column, time_zone)
    if k not in cache:
        cache[k] = functions.utc_to_local(pd.DatetimeIndex(pd.to_datetime(data_ds[time_column].values, utc=True)), time_zone)
    return cache[k]

@router.post("/load_general_dynamic")
async def load_general_dynamic(request: Request, user=Depends(functions.basic_auth)):
    try:
        # Get body data
        body = await request.json()
        redis, query, key = request.app.state.redis, body.get('query'), body.get('key')
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        project_cache = request.app.state.project_cache.setdefault(functions.cache_key(project_name))
        if not project_cache: 
            return JSONResponse({"status": "error", "message": "Project is not available in memory"})
        hyd_his, hyd_map = project_cache.get("hyd_his"), project_cache.get("hyd_map")
        waq_his, waq_map = project_cache.get("waq_his"), project_cache.get("waq_map")
        if not any([hyd_his, hyd_map, waq_his, waq_map]): 
            return JSONResponse({"status": "error", "message": "Project not initialized."})        
        temp, time_zone = query.split('|'), body.get('timeZone')
        is_hyd = temp[0] == '' # hydrodynamic or waq
        # Split cache data by hydrodynamic or waq
        dataset_type = "hyd" if is_hyd else "waq"
        data_ds = hyd_map if is_hyd else waq_map
        time_column = 'time' if is_hyd else 'nTimesDlwq'
        name = constants.VARIABLES_NAME.get(key, key) if is_hyd else temp[0]
        if name is None: return JSONResponse({"status": "error", "message": f"Unknown variable: {key!r}"})
        var = data_ds[name]                              # lazy (dask/zarr): only what is needed is read
        layer_reverse_raw = await redis.hget(functions.cache_key(project_name), f"layer_reverse_{dataset_type}")
        layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False) if layer_reverse_raw else {}
        # Displayed (time, cells) array, still LAZY. Was: the whole layer read, base64-encoded and stored in Redis,
        # then the whole array fetched + decoded again on EVERY frame request. Now one time step is read per frame.
        if 'single' in key: view = var
        else:
            value_type = layer_reverse.get(temp[1])
            if value_type is None: return JSONResponse({"status": "error", "message": f"Unknown layer: {temp[1]!r}"})
            row_idx = int(temp[1]) if not is_hyd else len(layer_reverse) - int(temp[1]) - 2
            view = _layer_view(data_ds, var, name, is_hyd, value_type, row_idx)
        # WAQ values are stored in the waqgeom cell order, the polygons come from the HYD map grid
        order = None if is_hyd else _waq_face_order(project_cache)
        fmt = functions.numberFormatter
        if temp[2] == 'load': # First load: last frame, legend range, timestamps (+ mesh only if the browser has none)
            grid = project_cache.get("grid")
            if grid is None: return JSONResponse({"status": "error", "message": "Grid data not found in cache"})
            # Legend range of this variable / layer: computed once per dataset (was: the whole layer re-read on each load)
            mm_cache = project_cache.setdefault("min_max_cache", {})
            mm_key = (dataset_type, id(data_ds), name, temp[1])
            def _first_load():
                new_arr = _time_step(view, -1)
                if mm_key not in mm_cache:
                    mm_cache[mm_key] = _layer_min_max(view, is_hyd, order, f"{name} layer {temp[1]}")
                return new_arr, mm_cache[mm_key]
            new_arr, (vmin, vmax) = await asyncio.to_thread(_first_load)
            if order is not None: new_arr = new_arr[order]
            data = {'values': functions.encode_array(fmt(new_arr)), 'n_cells': len(grid), 'min_max': [
                    fmt(np.float64(vmin)).tolist(), fmt(np.float64(vmax)).tolist()
                ], 'timestamps': _local_timestamps(project_cache, data_ds, time_column, time_zone)}
            if body.get('withMesh', True):               # the browser keeps the mesh: sent only when it has none
                data['meshes'] = await asyncio.to_thread(_grid_features, project_cache)
        else: # Update value of polygons: read ONE time step
            new_arr = await asyncio.to_thread(_time_step, view, int(temp[2]))
            if order is not None: new_arr = new_arr[order]
            data = {'values': functions.encode_array(fmt(new_arr))}
        return await asyncio.to_thread(JSONResponse, {'status': 'ok', 'content': data})   # large mesh JSON: worker thread
    except Exception as e: functions.error('/load_general_dynamic', e)

# Load vector dynamic data
@router.post("/load_vector_dynamic")
async def load_vector_dynamic(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        query, key, time_zone = body.get('query'), body.get('key'), body.get('timeZone')
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        redis, vector_cache_key = request.app.state.redis, f"{project_name}:vector_cache"
        project_cache = request.app.state.project_cache.setdefault(functions.cache_key(project_name))
        if not project_cache: return JSONResponse({"status": "error", "message": "Project is not available in memory"})  
        layer_reverse_raw = await redis.hget(functions.cache_key(project_name), "layer_reverse_hyd")
        layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False)
        value_type, row_idx = layer_reverse[key], len(layer_reverse) - int(key) - 2
        data_ds, fnm = project_cache.get("hyd_map"), functions.numberFormatter
        raw_cache = await redis.get(vector_cache_key)
        if raw_cache: vector_cache = msgpack.unpackb(raw_cache, raw=False)
        else: vector_cache = {"layers": {}}
        if not value_type in vector_cache['layers']:
            layer_dict = await run_in_threadpool(functions.vectorComputer, data_ds, value_type, row_idx, time_zone, -1)
            lock = redis.lock(f"{project_name}:vector:{value_type}", timeout=10)
            async with lock:
                vector_cache['layers'][value_type] = layer_dict
                await redis.set(vector_cache_key, msgpack.packb(vector_cache, use_bin_type=True), ex=600)
        else: layer_dict = vector_cache['layers'][value_type]
        if query == 'load': # Initiate skeleton polygon for the first load
            await redis.delete(vector_cache_key)
            # Get global vmin and vmax
            data = layer_dict
            def _range_and_times():                       # whole-variable min/max (once per dataset) + time axis
                mm_cache = project_cache.setdefault("vector_min_max", {})
                mm_key = (id(data_ds), value_type)
                if mm_key not in mm_cache:
                    mag = data_ds['mesh2d_ucmaga'] if value_type == 'Average' else data_ds['mesh2d_ucmag']
                    lo, hi = dask.compute(mag.min(skipna=True), mag.max(skipna=True))      # ONE pass over the data
                    mm_cache[mm_key] = [fnm(np.float64(lo)).tolist(), fnm(np.float64(hi)).tolist()]
                times = functions.utc_to_local(pd.DatetimeIndex(pd.to_datetime(data_ds['time'].values, utc=True)), time_zone)
                return mm_cache[mm_key], times
            data['min_max'], data['timestamps'] = await run_in_threadpool(_range_and_times)
        else: data = await run_in_threadpool(functions.vectorComputer, data_ds, value_type, row_idx, time_zone, int(query))
        return JSONResponse({'content': data, 'status': 'ok'})
    except Exception as e: functions.error('/load_vector_dynamic', e)

# Select meshes based on ids
@router.post("/select_meshes")
async def select_meshes(request: Request, user=Depends(functions.basic_auth)):    
    try:
        body = await request.json()
        key, query, idx = body.get('key'), body.get('query'), body.get('idx')
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        redis, points, time_zone = request.app.state.redis, body.get('points'), body.get('timeZone')
        project_cache = request.app.state.project_cache.setdefault(functions.cache_key(project_name))
        if not project_cache: return JSONResponse({"status": "error", "message": "Project is not available in memory"})
        hyd_map, waq_map = project_cache.get("hyd_map"), project_cache.get("waq_map")
        lock = redis.lock(f"{project_name}:select_meshes", timeout=20)
        is_hyd = key == 'hyd'; dataset_type = "hyd" if is_hyd else "waq"
        mesh_cache_key = f"{project_name}:mesh_cache:{dataset_type}"
        async with lock:
            if '_waq_multi_dynamic' in query: query = 'mesh2d_' + query[:-len('_waq_multi_dynamic')]
            data_ds = hyd_map if is_hyd else waq_map
            name = constants.VARIABLES_NAME.get(query, query)
            # read ONE time step only (was: data_ds[name].values loaded the whole time x cells x layers array
            # from disk on every frame request)
            var, fnm = data_ds[name], functions.numberFormatter
            def _frame(i):
                a = np.asarray(var[i].values)
                return a if is_hyd else a.T
            # Initiate data for the first load
            if idx == 'load':
                # Initialize mesh cache in Redis if not exists
                await redis.delete(mesh_cache_key)
                layer_reverse_raw = await redis.hget(functions.cache_key(project_name), f"layer_reverse_{dataset_type}")
                layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False)
                depth_values = [float(v.split(' ')[1]) for k, v in layer_reverse.items() if int(k) >= 0]
                max_layer = float(max(np.array(depth_values), key=abs))
                n_rows = math.ceil(abs(max_layer)/10)*10+1 if max_layer < 0 else -(math.ceil(abs(max_layer)/10)*10+1)
                mesh_cache = { "depth_values": depth_values, "n_rows": n_rows, "df": None}
                await redis.set(mesh_cache_key, msgpack.packb(mesh_cache, use_bin_type=True), ex=600)
                time_column = 'time' if is_hyd else 'nTimesDlwq'
                time_stamps = pd.to_datetime(data_ds[time_column], utc=True)
                time_stamps = functions.utc_to_local(time_stamps, time_zone)
                arr = await asyncio.to_thread(_frame, 0)
                # Create GeoDataFrame for interpolation
                grid, points_arr = project_cache.get("grid"), np.array(points)
                def _section_points():                    # depth interpolation + spatial join: worker thread
                    x_coords, y_coords = points_arr[:, 2], points_arr[:, 1]
                    gdf = gpd.GeoDataFrame(geometry=gpd.points_from_xy(x_coords, y_coords), crs=grid.crs)
                    gdf['depth'] = functions.interpolation_Z(gdf, hyd_map['mesh2d_node_x'].values,
                        hyd_map['mesh2d_node_y'].values, hyd_map['mesh2d_node_z'].values)
                    # Find polygons that the points are in
                    gdf_filtered = gpd.sjoin(gdf, grid, how="left", predicate="intersects")
                    gdf_filtered.set_index('index_right', inplace=True)
                    return gdf_filtered.drop(columns=['geometry']).to_dict(orient='split')
                mesh_cache["df"] = await asyncio.to_thread(_section_points)
                # Compute frame in thread to avoid blocking
                frame = await asyncio.to_thread(functions.meshProcess, is_hyd, arr, mesh_cache)
                vmin, vmax = fnm(np.nanmin(frame)).tolist(), fnm(np.nanmax(frame)).tolist()
                depths_idx = np.arange(0, frame.shape[0]) if mesh_cache["n_rows"] > 0 else np.arange(0, -frame.shape[0], -1)
                data = {"timestamps": time_stamps, "distance": np.round(points_arr[:, 0], 0).tolist(),
                    "values": fnm(frame).tolist(), "depths": depths_idx.tolist(), "local_minmax": [vmin, vmax]}
                await redis.set(mesh_cache_key, msgpack.packb(mesh_cache, use_bin_type=True), ex=600)
            else: # Load next frame
                raw_cache = await redis.get(mesh_cache_key)
                if raw_cache is None: return JSONResponse({"status": 'error', "message": "Mesh cache is not initialized."})
                mesh_cache = msgpack.unpackb(raw_cache, raw=False)
                arr = await asyncio.to_thread(_frame, int(idx))
                frame = await asyncio.to_thread(functions.meshProcess, is_hyd, arr, mesh_cache)
                vmin, vmax = fnm(np.nanmin(frame)).tolist(), fnm(np.nanmax(frame)).tolist()
                data = {"values": fnm(frame).tolist(), "local_minmax": [vmin, vmax]}
        return JSONResponse({'content': data, 'status': 'ok'})
    except Exception as e: functions.error('/select_meshes', e)

@router.post("/get_gis_layer")
async def get_gis_layer(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        gis_folder = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, 'GIS'))
        redis, file = request.app.state.redis, body.get('layer')
        lock = redis.lock(f"{project_name}:get_gis_layer", timeout=200)
        def _read():                                      # file reading / reprojection in a worker thread
            file_name = os.path.normpath(os.path.join(gis_folder, f"{file}.geojson"))
            if not os.path.exists(file_name):
                return JSONResponse({"status": 'error', "message": f"Path '{file_name}' does not exist."})
            gdf = gpd.read_file(file_name)
            # Check if the file is empty
            if gdf.empty: return JSONResponse({"status": 'error', "message": f"File '{file_name}' is empty."})
            # Convert to WGS84 if not already
            if gdf.crs is None: gdf.set_crs(epsg=4326, inplace=True)
            if gdf.crs != '4326': gdf = gdf.to_crs(epsg=4326)
            gdf["geometry"] = gdf.geometry.simplify(tolerance=0.0001, preserve_topology=True)
            # Convert datetime to string
            for col in gdf.columns:
                if pd.api.types.is_datetime64_any_dtype(gdf[col]): gdf[col] = gdf[col].astype(str)
            return functions.json_response({"status": 'ok', "content": functions.RawJSON(gdf.to_json())})
        async with lock:
            return await run_in_threadpool(_read)
    except Exception as e: functions.error('/get_gis_layer', e)

@router.post("/delete_gis")
async def delete_gis(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        gis_folder = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, 'GIS'))
        redis, file = request.app.state.redis, body.get('name')
        lock = redis.lock(f"{project_name}:delete_gis", timeout=200)
        async with lock:
            file_name = os.path.normpath(os.path.join(gis_folder, f"{file}.geojson"))
            if not os.path.exists(file_name): 
                return JSONResponse({"status": 'error', "message": f"Path '{file_name}' does not exist."})
            await run_in_threadpool(functions.safe_remove, file_name)
        return JSONResponse({"status": 'ok'})
    except Exception as e: functions.error('/delete_gis', e)

def _all_nan_cells(project_cache: dict, data_ds, name: str, col_idx: int) -> np.ndarray:
    """Cells that are NaN at every time step and layer – computed once per dataset / variable, streamed with dask."""
    cache = project_cache.setdefault("all_nan_cells", {})
    k = (id(data_ds), name)
    if k not in cache:
        v = data_ds[name].data
        m = da.isnan(v).all(axis=(0, col_idx)) if hasattr(v, "dask") else np.isnan(np.asarray(v)).all(axis=(0, col_idx))
        cache[k] = np.asarray(m.compute() if hasattr(m, "compute") else m)
    return cache[k]

# Working with thermocline plots
@router.post("/select_thermocline")
async def select_thermocline(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        key, query, typ = body.get('key'), body.get('query'), body.get('type')
        idx, time_zone = body.get('idx'), body.get('timeZone')
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        redis, thermo_cache_key = request.app.state.redis, f"{project_name}:thermocline_cache"
        project_cache = request.app.state.project_cache.setdefault(functions.cache_key(project_name))
        hyd_map, waq_map = project_cache.get("hyd_map"), project_cache.get("waq_map")
        lock = redis.lock(f"{project_name}:thermocline", timeout=30, blocking_timeout=25)
        async with lock:
            is_hyd = key == 'thermocline_hyd'
            data_ds = hyd_map if is_hyd else waq_map
            col_idx = 2 if is_hyd else 1
            name, data = constants.VARIABLES_NAME.get(query, query), []
            # Initiate data for the first load
            if typ == 'thermocline_grid':
                temp_grid = project_cache.get("grid")
                def _grid():                              # all-NaN mask (cached, streamed) + GeoJSON: worker thread
                    mask_all_nan = _all_nan_cells(project_cache, data_ds, name, col_idx)
                    grid = temp_grid.drop(index=np.where(mask_all_nan)[0]).reset_index()
                    return json.loads(grid.to_json())
                data = await run_in_threadpool(_grid)
                await redis.delete(thermo_cache_key)
            elif typ == 'thermocline_init':
                time_column = 'time' if is_hyd else 'nTimesDlwq'
                # Load layer reverse from Redis
                layer_key = "layer_reverse_hyd" if is_hyd else "layer_reverse_waq"
                layer_reverse_raw = await redis.hget(functions.cache_key(project_name), layer_key)
                layer_reverse = msgpack.unpackb(layer_reverse_raw, raw=False)
                layers_values = [float(v.split(' ')[1]) for k, v in layer_reverse.items() if int(k) >= 0]
                max_values = int(abs(np.min(layers_values)))
                new_depth = [x + max_values for x in layers_values]
                idx = int(idx)
                def _column():                            # ONE cell column (time x layers), not the whole variable
                    mask_all_nan = _all_nan_cells(project_cache, data_ds, name, col_idx)
                    cell = int(np.flatnonzero(~mask_all_nan)[idx])          # idx counts the cells kept in the grid
                    var = data_ds[name]
                    sel = np.asarray((var[:, cell, :] if is_hyd else var[:, :, cell]).values)
                    times = functions.utc_to_local(pd.DatetimeIndex(pd.to_datetime(data_ds[time_column].values, utc=True)), time_zone)
                    return sel, json.dumps(sel.tolist()), times
                data_selected, cache_json, time_stamps = await run_in_threadpool(_column)
                await redis.set(thermo_cache_key, cache_json)
                values = [None if np.isnan(x) else functions.numberFormatter(x).tolist() for x in data_selected[0,:]]
                # Get the first frame for the first timestamp
                data = { "timestamps": time_stamps, "depths": new_depth, "values": values }
            elif typ == 'thermocline_update':
                raw_cache = await redis.get(thermo_cache_key)
                if not raw_cache:
                    return JSONResponse({"status": "error", "message": "Thermocline cache not initialized."})
                data_selected = np.array(json.loads(raw_cache))
                data = [None if np.isnan(x) else functions.numberFormatter(x).tolist() for x in data_selected[int(idx),:]]
            return JSONResponse({"status": 'ok', "content": data})
    except Exception as e: functions.error('/select_thermocline', e)

@router.post("/unstructure_grid_plot")
async def unstructure_grid_plot(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        redis, grid_name = request.app.state.redis, body.get('gridName')
        if body.get('key') == 'hyd':
            grid_path = os.path.join(PROJECT_ROOT, project_name, 'input', grid_name)
        else: grid_path = os.path.join(PROJECT_ROOT, project_name, 'DFM_DELWAQ', grid_name)
        lock = redis.lock(f"{project_name}:unstructure-grid", timeout=30, blocking_timeout=25)
        def _plot():                                      # NetCDF reading / grid building in a worker thread
            with xr.open_dataset(grid_path) as ds:
                grid = functions.unstructuredGridCreator(ds)
                if len(grid) == 0: return JSONResponse({"status": 'error', "message": "No Grid loaded. Please check the grid."})
            return functions.json_response({"status": 'ok', "content": functions.RawJSON(grid.to_json())})
        async with lock:
            return await run_in_threadpool(_plot)
    except Exception as e: functions.error('/unstructure_grid_plot', e)