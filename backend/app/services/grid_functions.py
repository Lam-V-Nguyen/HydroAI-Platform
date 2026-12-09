import os, pickle, warnings, optuna, json, netCDF4, threading, zipfile
from pyproj import Transformer, CRS
from scipy.spatial import KDTree
from config import SOURCE_BACKEND, DATA_DIR
import geopandas as gpd, numpy as np, xarray as xr, dask.array as da
from shapely.geometry import Polygon, MultiPolygon
from meshkernel import MeshKernel, GeometryList, \
    OrthogonalizationParameters, ProjectToLandBoundaryOption, Mesh2d
from services import functions, constants
from functools import partial
import multiprocessing as mp, queue, time
warnings.filterwarnings("ignore")
optuna.logging.set_verbosity(optuna.logging.ERROR)

# One shared, read-only copy of the national lake / depth database for the whole server
_LAKE_CACHE: dict = {}
_LAKE_LOCK = threading.Lock()
LAKE_CACHE_DIR = os.path.join(DATA_DIR, "lakes_cache")
LAKES_JSON = os.path.join(LAKE_CACHE_DIR, "lakes.json")              # {municipality: [lake names]}
LAKES_NAME_JSON = os.path.join(LAKE_CACHE_DIR, "lakes_name.json")    # unique lake names
LAKE_ZIP = os.path.join(SOURCE_BACKEND, "lakes_database.zip")

class GridError(ValueError):
    """Grid error"""

def _lake_source(name: str) -> tuple[str, str]:
    """(path geopandas can read, file whose time stamp tells when the data changed) for <name>.shp
    inside lakes_database.zip (GDAL /vsizip/, nothing is extracted)."""
    if os.path.isfile(LAKE_ZIP):
        with zipfile.ZipFile(LAKE_ZIP) as z:
            members = [m for m in z.namelist() if os.path.basename(m).lower() == f"{name}.shp"
                and not m.startswith("__MACOSX/")]
        if not members: raise GridError(f"'{name}.shp' is not in {os.path.basename(LAKE_ZIP)}.")
        return f"/vsizip/{os.path.abspath(LAKE_ZIP).replace(os.sep, '/')}/{members[0]}", LAKE_ZIP
    raise GridError(f"The lake database is missing: put lakes_database.zip (with lakes.shp and depth.shp) "
        f"in {SOURCE_BACKEND}.")

def _cache_is_stale(pkl: str, source_file: str | None) -> bool:
    """The cache is built again when it is missing or older than lakes_database.zip (no manual delete needed)."""
    if not os.path.exists(pkl): return True
    return source_file is not None and os.path.getmtime(pkl) < os.path.getmtime(source_file)

def _load_pkl(key: str, pkl: str) -> None:
    """(Re)load a pickle into memory only when the file on disk is not the one already loaded."""
    mtime = os.path.getmtime(pkl)
    if key not in _LAKE_CACHE or _LAKE_CACHE.get(f"{key}_mtime") != mtime:
        with open(pkl, "rb") as f: _LAKE_CACHE[key] = pickle.load(f)
        _LAKE_CACHE[f"{key}_mtime"] = mtime

def shared_lake_db():
    """Checked on every call (a few os.stat): lakes_cache deleted while the server runs, or a new
    lakes_database.zip, rebuilds the cache and reloads the data in memory - no restart needed."""
    with _LAKE_LOCK:
        os.makedirs(LAKE_CACHE_DIR, exist_ok=True)
        lake_pkl, depth_pkl = os.path.join(LAKE_CACHE_DIR, "lakes.pkl"), os.path.join(LAKE_CACHE_DIR, "depth.pkl")
        check = LAKE_ZIP if os.path.isfile(LAKE_ZIP) else None
        if _cache_is_stale(lake_pkl, check):
            initLakes(lake_path=lake_pkl, lake_src=_lake_source("lakes")[0])
            for js in (LAKES_JSON, LAKES_NAME_JSON):          # lists made from the old data
                if os.path.exists(js): os.remove(js)
        if _cache_is_stale(depth_pkl, check):
            initLakes(depth_path=depth_pkl, depth_src=_lake_source("depth")[0])
        _load_pkl("lake_db", lake_pkl); _load_pkl("depth_db", depth_pkl)
        return _LAKE_CACHE["lake_db"], _LAKE_CACHE["depth_db"]

def _write_json_atomic(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)      # lakes_cache may have been deleted
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f: json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp): os.remove(tmp)
        raise

def lake_generation(project_cache: dict | None = None) -> tuple[str, str]:
    """Load the shared lake database (into project_cache by reference) and make sure the two JSON lists exist.
    Returns (lakes.json, lakes_name.json) – shared by all projects, nothing is written into the project."""
    lake_db, depth_db = shared_lake_db()
    if project_cache is not None:
        project_cache['lake_db'], project_cache['depth_db'] = lake_db, depth_db      # references, not copies
    with functions.path_lock(LAKE_CACHE_DIR):
        if not os.path.exists(LAKES_JSON):
            _write_json_atomic(LAKES_JSON, lake_db.groupby("region")["name"].apply(list).to_dict())
        if not os.path.exists(LAKES_NAME_JSON):
            _write_json_atomic(LAKES_NAME_JSON, np.unique(lake_db['name'].values).tolist())
    return LAKES_JSON, LAKES_NAME_JSON

def _dump_atomic(obj, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, 'wb') as f: pickle.dump(obj, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp): os.remove(tmp)
        raise

def initLakes(lake_path=None, depth_path=None, lake_src=None, depth_src=None):
    """Read lakes.shp / depth.shp from lakes_database.zip once and cache them as pickle files."""
    if lake_path is not None:
        lake_db = gpd.read_file(lake_src or _lake_source("lakes")[0])
        if lake_db.crs != 'EPSG:4326': lake_db = lake_db.to_crs(crs='EPSG:4326')
        lake_db = lake_db.dropna(subset=['name', 'region', 'geometry'])
        lake_db['name'] = lake_db['name'].fillna('Unnamed Lake')
        lake_db['region'] = lake_db['region'].where(
            lake_db['region'].notna(),
            'Unknown Municipality' + lake_db["id"].fillna(-1).astype(int).map(str))
        lake_db['id'] = lake_db['id'].astype('int64')
        _dump_atomic(lake_db, lake_path)
    if depth_path is not None:
        depth_db = gpd.read_file(depth_src or _lake_source("depth")[0])
        depth_db['id'] = depth_db['id'].astype('int64')
        depth_db.set_index('id', inplace=True)
        if depth_db.crs != 'EPSG:4326': depth_db = depth_db.to_crs(crs='EPSG:4326')
        depth_db['depth'] = depth_db['depth'].astype(float)
        _dump_atomic(depth_db, depth_path)

def remove_holes(geom, cell_size: float | None = 0):
    geom = geom.buffer(0)
    cell_size_f: float = geom.area if cell_size is None else float(cell_size)
    if geom.geom_type == "Polygon":
        kept_interiors = [ring for ring in geom.interiors if Polygon(ring).area >= cell_size_f]
        return Polygon(geom.exterior, kept_interiors)
    elif geom.geom_type == "MultiPolygon":
        polygons = []
        for poly in geom.geoms:
            kept_interiors = [ring for ring in poly.interiors if Polygon(ring).area >= cell_size_f]
            polygons.append(Polygon(poly.exterior, kept_interiors))
        return MultiPolygon(polygons)
    else: return geom

def sort_face_ccw(nodes, x, y):
    xs, ys = x[nodes], y[nodes]
    cx, cy = xs.mean(), ys.mean()
    angles = np.arctan2(ys - cy, xs - cx)
    return nodes[np.argsort(angles)]

def clean_ring(x, y, tol=1e-10):
    x, y = np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64)
    if x.size != y.size or x.size < 3 or not (np.isfinite(x).all() and np.isfinite(y).all()):
        raise GridError("Invalid polygon: need at least 3 vertices with valid coordinates.")
    keep = np.ones(x.size, dtype=bool)
    keep[1:] = (np.abs(np.diff(x)) > tol) | (np.abs(np.diff(y)) > tol)
    x, y = x[keep], y[keep]
    while x.size > 1 and abs(x[-1] - x[0]) <= tol and abs(y[-1] - y[0]) <= tol:
        x, y = x[:-1], y[:-1]
    if x.size < 3: raise GridError("Polygon must have at least 3 distinct vertices.")
    poly = Polygon(np.column_stack([x, y]))
    if poly.area <= 0: raise GridError("Polygon has zero area (all vertices lie on a line).")
    if not poly.is_valid:
        raise GridError("Polygon is self-intersecting. Move or delete the crossing vertexes and try again.")
    return np.append(x, x[0]), np.append(y, y[0])

def _mesh_worker(x, y, scale, q):
    try:
        mk = MeshKernel(); poly = GeometryList(x, y)
        if scale is None: mk.mesh2d_make_triangular_mesh_from_polygon(poly)
        else: mk.mesh2d_make_triangular_mesh_from_polygon(poly, scale_factor=float(scale))
        q.put(("ok", mk.mesh2d_get()))
    except BaseException as e: q.put(("error", str(e)))

def _friendly(msg: str) -> str:
    for key, text in constants.FRIENDLY.items():
        if key.lower() in msg.lower(): return f"{text}\n\n(MeshKernel: {msg})"
    return msg

def build_triangular_mesh(x, y, scale=None, timeout=120) -> MeshKernel:
    ctx = mp.get_context("spawn"); q = ctx.Queue()
    p = ctx.Process(target=_mesh_worker, args=(x, y, scale, q), daemon=True)
    p.start(); deadline = time.monotonic() + timeout; result = None
    try:
        while result is None:
            try: result = q.get(timeout=0.5)
            except queue.Empty:
                if not p.is_alive():
                    raise GridError(
                        f"Mesh generation crashed (exit code {p.exitcode})."
                        "\nCheck the polygon or try a bigger value of 'Level'.")
                if time.monotonic() > deadline:
                    raise GridError(f"Mesh generation did not finish within {timeout} s."
                        "\nUse a larger scale factor or fewer vertexes.")
    finally:
        if p.is_alive(): p.terminate()
        p.join(5)
    status, payload = result
    if status == "error": raise GridError(_friendly(payload))
    mk = MeshKernel(); mk.mesh2d_set(payload)
    if mk.mesh2d_get().face_x.size == 0:
        raise GridError("MeshKernel produced an empty grid. Use a smaller scale factor or check the polygon.")
    return mk

def to_bed_level(z) -> tuple[np.ndarray, bool]:
    """D-Flow FM reads mesh2d_node_z as BED LEVEL (z positive upward): a 100 m deep point must be -100.
    Depths given as positive numbers (0 ... 100) are flipped to bed levels (0 ... -100).
    Returns (bed level, flipped?)."""
    z = np.asarray(z, dtype=np.float64)
    valid = np.isfinite(z) & (z != constants.FILL_DBL)
    if valid.any() and np.nanmedian(z[valid]) > 0:
        z = z.copy(); z[valid] = -z[valid]
        return z, True
    return z, False

def apply_min_depth(z, min_depth: float) -> tuple[np.ndarray, int]:
    """Lower every node shallower than min_depth to bed level -min_depth (z positive upward).
    Shoreline nodes at exactly 0 m give cells with bed = water level: they flip wet/dry as mm-thin films,
    get heat flux and are clipped by Tempmin ("Min. temperature limited"). Returns (bed level, nodes changed)."""
    z = np.asarray(z, dtype=np.float64)
    if not min_depth or min_depth <= 0: return z, 0
    shallow = np.isfinite(z) & (z != constants.FILL_DBL) & (z > -min_depth)
    if not shallow.any(): return z, 0
    z = z.copy(); z[shallow] = -float(min_depth)
    return z, int(shallow.sum())

def netCDF_creator(mk: MeshKernel, depth: gpd.GeoDataFrame | None = None):
    mesh = mk.mesh2d_get()
    node_x, node_y = mesh.node_x, mesh.node_y
    if depth is not None:
        if depth.crs is None: depth = depth.set_crs("EPSG:4326")
        crs_str = CRS.from_user_input(depth.crs).to_string()
        temp_grid = gpd.GeoDataFrame(geometry=gpd.points_from_xy(node_x, node_y), crs=depth.crs)
        node_z = functions.interpolation_Z(temp_grid, np.asarray(depth["geometry"].x), 
            np.asarray(depth["geometry"].y), np.asarray(depth["depth"].values, dtype=float), n_neighbors=2, geo_type='point')
        node_z, _ = to_bed_level(node_z)
    else: crs_str, node_z = "EPSG:4326", np.zeros(len(node_x))
    # Convert to Ugrid
    grid_uds = meshkernel_to_Ugrid(mk, crs_str)
    grid_uds['mesh2d_node_z'] = (("mesh2d_nNodes",), da.from_array(np.asarray(node_z, dtype=np.float64)))
    grid_uds.attrs.update({ "institution": 'Private', "references": 'vanlnNTNU@gmail.com',
        "Conventions": "CF-1.8 UGRID-1.0 Deltares-0.10"})
    return grid_uds

def ugrid_to_wgs84(ds: xr.Dataset, src_crs: str) -> xr.Dataset:
    """UGRID dataset whose coordinates are in `src_crs` (e.g. the UTM grid of the optimization) -> lon/lat (EPSG:4326),
    so every saved grid uses the same coordinate system as the grids made by /grid_creator."""
    if CRS.from_user_input(src_crs).equals(CRS.from_epsg(4326)): return ds
    from pyproj import Transformer
    tr = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)
    ds = ds.copy()
    for xv, yv in (("mesh2d_node_x", "mesh2d_node_y"), ("mesh2d_edge_x", "mesh2d_edge_y"),
        ("mesh2d_face_x", "mesh2d_face_y"), ("mesh2d_face_x_bnd", "mesh2d_face_y_bnd")):
        if xv not in ds or yv not in ds: continue
        lon, lat = tr.transform(np.asarray(ds[xv].values, dtype=np.float64), np.asarray(ds[yv].values, dtype=np.float64))
        ds[xv] = (ds[xv].dims, da.from_array(np.asarray(lon, dtype=np.float64)), ds[xv].attrs)
        ds[yv] = (ds[yv].dims, da.from_array(np.asarray(lat, dtype=np.float64)), ds[yv].attrs)
    ds["crs"].attrs.update({"grid_mapping_name": "latitude_longitude", "crs_wkt": CRS.from_epsg(4326).to_wkt()})
    return ds

def remove_small_flow_edges(mk: MeshKernel, threshold: float = constants.SMALL_FLOW_EDGE_THRESHOLD) -> int:
    n_before = mk.mesh2d_get().face_x.size
    if mk.mesh2d_get_small_flow_edge_centers(threshold).x_coordinates.size == 0: return 0
    mk.mesh2d_delete_small_flow_edges_and_small_triangles(
        small_flow_edges_length_threshold=threshold, min_fractional_area_triangles=0.0)
    if mk.mesh2d_get().face_x.size == 0:
        raise GridError("Removing small flow links left an empty grid.")
    return n_before - mk.mesh2d_get().face_x.size

def grid_creator_sync(points, level):
    scale = None if level in ('', None) else float(level)
    if scale is not None and not (np.isfinite(scale) and scale > 0):
        raise GridError("Scale factor must be a positive number.")
    lon, lat = clean_ring(points[:, 1], points[:, 0])
    utm_crs = gpd.GeoSeries(gpd.points_from_xy(lon, lat), crs="EPSG:4326").estimate_utm_crs()
    utm_crs_str = utm_crs.to_string()
    from pyproj import Transformer
    x, y = Transformer.from_crs("EPSG:4326", utm_crs, always_xy=True).transform(lon, lat)
    x, y = clean_ring(np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64))
    mk = build_triangular_mesh(x, y, scale)
    remove_small_flow_edges(mk)
    grid_uds = ugrid_to_wgs84(netCDF_creator(mk), utm_crs_str)
    grid = functions.unstructuredGridCreator(grid_uds)
    nodes = functions.nodes_from_grid(grid)
    nodes['Lat'], nodes['Lon'] = nodes.geometry.y, nodes.geometry.x
    content = {'point': json.loads(nodes.to_json()), 'polygon': json.loads(grid.to_json())}
    return mk, grid_uds, content, utm_crs_str

def meshkernel_to_Ugrid(mk: MeshKernel, crs: str):
    mesh = mk.mesh2d_get()
    node_x = np.asarray(mesh.node_x, dtype=np.float64)
    node_y = np.asarray(mesh.node_y, dtype=np.float64)
    edge_x = np.asarray(mesh.edge_x, dtype=np.float64)
    edge_y = np.asarray(mesh.edge_y, dtype=np.float64)
    edge_nodes = mesh.edge_nodes.reshape((-1, 2)).astype(np.int32)  # 0-based
    face_nodes_flat = mesh.face_nodes.astype(np.int32)
    nodes_per_face = mesh.nodes_per_face.astype(np.int32)
    face_x = np.asarray(mesh.face_x, dtype=np.float64)
    face_y = np.asarray(mesh.face_y, dtype=np.float64)
    nEdges, nFaces = edge_x.size, face_x.size
    max_n = int(nodes_per_face.max()) if nFaces > 0 else 0
    face_nodes = np.full((nFaces, max_n), np.nan, dtype=np.float32)
    if nFaces > 0:
        offset = np.zeros(nFaces, dtype=int)
        offset[1:] = np.cumsum(nodes_per_face[:-1])
        for i, n in enumerate(nodes_per_face):
            if n < 3: continue
            nodes = face_nodes_flat[offset[i]:offset[i] + n]
            # remove duplicates, keep order
            _, idx = np.unique(nodes, return_index=True)
            nodes = nodes[np.sort(idx)]
            if nodes.size < 3: continue
            nodes = sort_face_ccw(nodes, node_x, node_y)
            face_nodes[i, :nodes.size] = nodes + 1
    edge_faces = np.full((nEdges, 2), -1, dtype=np.int32)
    if nEdges > 0 and nFaces > 0:
        edge_dict = {tuple(sorted(edge_nodes[i])): i for i in range(nEdges)}
        offset = np.zeros(nFaces, dtype=int)
        offset[1:] = np.cumsum(nodes_per_face[:-1])
        for fidx in range(nFaces):
            n = nodes_per_face[fidx]
            nodes = face_nodes_flat[offset[fidx]:offset[fidx] + n]
            for i in range(n):
                n1, n2 = nodes[i], nodes[(i + 1) % n]
                key = tuple(sorted((n1, n2))); eidx = edge_dict.get(key)
                if eidx is None: continue
                if edge_faces[eidx, 0] == -1: edge_faces[eidx, 0] = fidx
                elif edge_faces[eidx, 1] == -1: edge_faces[eidx, 1] = fidx
    ds = xr.Dataset()
    crs_obj = CRS.from_user_input(crs)
    if crs_obj.is_geographic: grid_mapping_name = 'latitude_longitude'
    else: grid_mapping_name = 'transverse_mercator'
    ds["crs"] = xr.DataArray(0, attrs={ "grid_mapping_name": grid_mapping_name, "crs_wkt": crs_obj.to_wkt()})
    ds["mesh2d_edge_x"] = (("mesh2d_nEdges",), da.from_array(edge_x))
    ds["mesh2d_edge_y"] = (("mesh2d_nEdges",), da.from_array(edge_y))
    ds["mesh2d_edge_nodes"] = (("mesh2d_nEdges", "Two"), da.from_array(edge_nodes))
    ds["mesh2d_face_nodes"] = ( ("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), da.from_array(face_nodes))
    ds["mesh2d_edge_faces"] = (("mesh2d_nEdges", "Two"), da.from_array(edge_faces))    
    ds["mesh2d_face_x"] = (("mesh2d_nFaces",), da.from_array(face_x))
    ds["mesh2d_face_y"] = (("mesh2d_nFaces",), da.from_array(face_y))
    ds["mesh2d_node_x"] = (("mesh2d_nNodes",), da.from_array(node_x))
    ds["mesh2d_node_y"] = (("mesh2d_nNodes",), da.from_array(node_y))
    ds["mesh2d_node_x"].attrs["grid_mapping"] = "crs"
    ds["mesh2d_node_y"].attrs["grid_mapping"] = "crs"
    x_bnd = np.full_like(face_nodes, np.nan, dtype=np.float64)
    y_bnd = np.full_like(face_nodes, np.nan, dtype=np.float64)
    for i in range(nFaces):
        fn = face_nodes[i]; valid = ~np.isnan(fn)
        if valid.sum() < 3: continue
        idx = fn[valid].astype(int) - 1
        x_bnd[i, valid] = node_x[idx]
        y_bnd[i, valid] = node_y[idx]
    ds["mesh2d_face_x_bnd"] = (("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), da.from_array(x_bnd))
    ds["mesh2d_face_y_bnd"] = (("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), da.from_array(y_bnd))
    # ---- UGRID topology variable ----
    ds["mesh2d"] = xr.DataArray(0,
        attrs={"cf_role": "mesh_topology", "topology_dimension": 2,
            "long_name": "Topology data of 2D mesh",
            "node_coordinates": "mesh2d_node_x mesh2d_node_y",
            "node_dimension": "mesh2d_nNodes",
            "max_face_nodes_dimension": "mesh2d_nMax_face_nodes",
            "edge_node_connectivity": "mesh2d_edge_nodes",
            "edge_dimension": "mesh2d_nEdges",
            "face_node_connectivity": "mesh2d_face_nodes",
            "edge_face_connectivity": "mesh2d_edge_faces",
            "face_dimension": "mesh2d_nFaces",
            "face_coordinates": "mesh2d_face_x mesh2d_face_y",
            "edge_coordinates": "mesh2d_edge_x mesh2d_edge_y"})
    ds["mesh2d"].attrs["grid_mapping"] = "crs"
    ds = ds.set_coords(["mesh2d_node_x", "mesh2d_node_y"])
    return ds

def _start_kernel(mode, level, polygon, base_meshes=None) -> MeshKernel:
    """Triangular mesh to orthogonalize. 'auto' always gives the same mesh -> reuse the one built once
    (base_meshes['auto']) instead of triangulating the polygon again in every trial."""
    mk = MeshKernel()
    base = (base_meshes or {}).get('auto') if mode == 'auto' else None
    if base is not None: mk.mesh2d_set(base)
    elif mode == 'auto': mk.mesh2d_make_triangular_mesh_from_polygon(polygon)
    else: mk.mesh2d_make_triangular_mesh_from_polygon(polygon, scale_factor=float(level))
    return mk

def objective_function(trial: optuna.trial.Trial, polygon, space, stop_checker=None, base_meshes=None):
    """Minimizes the largest orthogonality of the whole grid (0 = perfect)."""
    if stop_checker and stop_checker():
        trial.study.stop()
        raise optuna.TrialPruned("Stopped by user before execution.")
    try:
        type_choice = trial.suggest_categorical("mode", space['mode'])
        # 'level' (scale factor) is only used by custom mode -> only sampled there (log scale: range spans decades)
        level = (trial.suggest_float("level", space['level'][0], space['level'][1], log=True)
            if type_choice == 'custom' else None)
        outer_iterations = trial.suggest_int("outer_iterations", space['outer_iterations'][0], space['outer_iterations'][1])
        boundary_iterations = trial.suggest_int("boundary_iterations", space['boundary_iterations'][0], space['boundary_iterations'][1])
        inner_iterations = trial.suggest_int("inner_iterations", space['inner_iterations'][0], space['inner_iterations'][1])
        smoothing_factor = trial.suggest_float("smoothing_factor", space['smoothing_factor'][0], space['smoothing_factor'][1])
        mk = _start_kernel(type_choice, level, polygon, base_meshes)
        ortho_params = OrthogonalizationParameters(outer_iterations=outer_iterations, boundary_iterations=boundary_iterations,
            inner_iterations=inner_iterations, orthogonalization_to_smoothing_factor=smoothing_factor)        
        mk.mesh2d_compute_orthogonalization(project_to_land_boundary_option=ProjectToLandBoundaryOption.DO_NOT_PROJECT_TO_LANDBOUNDARY,
            orthogonalization_parameters=ortho_params, land_boundaries=polygon)
        # Score the grid the user will get: the final grid has its small flow links removed (D-Flow FM stops on
        # them), and merging those cells changes the orthogonality around them -> remove them here too
        remove_small_flow_edges(mk); stats = ortho_stats(mk)
        if not stats.get("n"):
            trial.set_user_attr("stats", None)
            return 1e6
        trial.set_user_attr("stats", stats)
        if stop_checker and stop_checker(): trial.study.stop()
        if stats["max"] == 0: trial.study.stop()                # perfectly orthogonal: nothing left to improve
        return stats["max"]
    except optuna.TrialPruned: raise
    except BaseException: 
        trial.set_user_attr("stats", None)
        return 1e6

def optuna_callback(study: optuna.study.Study, trial: optuna.trial.FrozenTrial, info: dict, n: int):
    iteration = trial.number + 1
    progress = round(iteration / n * 100, 2)
    stats = trial.user_attrs.get("stats") or {}
    try:
        best_trial = study.best_trial
        best_stats = best_trial.user_attrs.get("stats") or {}  # orthogonality of the best grid so far
        best_type = best_trial.params.get("mode", "")
        best_level = best_trial.params.get("level")          # None when the best trial used auto mode
    except ValueError:
        best_stats, best_type, best_level = {}, "", None
    inner, edge = stats.get("interior") or {}, stats.get("boundary") or {}
    b_inner, b_edge = best_stats.get("interior") or {}, best_stats.get("boundary") or {}
    fmt = lambda v: "-" if v is None else f"{v:.4f}"
    level_txt = f"{best_level:.2f}" if best_level is not None else "-"
    message = (f"Completed: {progress:.1f}% ({iteration}/{n}) - Current: max {fmt(stats.get('max'))} "
        f"(inner {fmt(inner.get('max'))}, boundary {fmt(edge.get('max'))})"
        f" [Best: max {fmt(best_stats.get('max'))} (inner {fmt(b_inner.get('max'))}, boundary {fmt(b_edge.get('max'))})"
        f" - mode '{best_type}', level {level_txt}]")
    info["progress"], info["message"] = progress, message
    info["history"].append({"iteration": iteration,
        "max": stats.get("max"), "mean": stats.get("mean"), "p95": stats.get("p95"),
        "interior_max": inner.get("max"), "boundary_max": edge.get("max"),
        "best": best_stats.get("max"), "best_interior_max": b_inner.get("max"), "best_boundary_max": b_edge.get("max")})
    if info.get("stop"): study.stop()

def run_grid_optimization(processes: dict, key: str, iterations: int, polygon:GeometryList, 
    space: dict, project_cache: dict, utm_crs: str) -> None:
    info = processes[key]
    try:
        def stop_checker():
            current = processes.get(key)
            return current.get("stop", False) if current else True
        base_meshes = {}
        if 'auto' in space['mode']:
            # Auto mode: the triangular mesh does not depend on any parameter -> build it ONCE (in a separate
            # process, so a MeshKernel crash cannot take the server down); trials only tune the orthogonalization
            info["message"] = "Generating the base grid (auto mode) ..."
            try:
                base_meshes['auto'] = build_triangular_mesh(
                    np.asarray(polygon.x_coordinates, dtype=np.float64), np.asarray(polygon.y_coordinates, dtype=np.float64)
                ).mesh2d_get()
            except GridError as e:
                if space['mode'] == ['auto']:                 # auto only: nothing left to optimize
                    info["status"], info["message"], info["grid"] = "failed", f"Auto grid generation failed: {e}", None
                    return
                space = {**space, 'mode': [m for m in space['mode'] if m != 'auto']}   # continue with custom only
        optuna_func = partial(objective_function, polygon=polygon, space=space, stop_checker=stop_checker, base_meshes=base_meshes)
        study = optuna.create_study(sampler=optuna.samplers.TPESampler(seed=42), direction="minimize")
        callback = partial(optuna_callback, info=info, n=iterations)
        study.optimize(optuna_func, n_trials=iterations, callbacks=[callback])
        completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE]
        if not completed:
            info["status"] = "stopped" if info.get("stop") else "failed"
            info["message"] = "Stopped before any valid trial completed. No grid generated."
            info["grid"] = None
            return
        best_params = study.best_params
        info["status"], info["message"] = 'finalizing', "Generating final grid..."
        try:
            mk = mk_from_params(best_params, polygon, base_meshes)
            remove_small_flow_edges(mk)          # mk in UTM (meter)
        except Exception as grid_err:
            info["status"] = "stopped" if info.get("stop") else "failed"
            info["message"] = f"Optimization found best params but grid generation failed: {grid_err}"
            info["grid"], info["best_params"] = None, best_params
            return
        project_cache["mk"], project_cache["mk_crs"] = mk, utm_crs
        project_cache.pop("local_undo", None)          # a new grid: nothing to undo any more
        info["final_stats"] = ortho_stats(mk)   # the grid that is shown (after small-link removal)
        # The optimization works in metres (UTM); the grid that is shown / saved / interpolated is in lon/lat
        # (netCDF_creator labels it EPSG:4326, so it must really be lon/lat – before, it held UTM metres)
        grid_uds = ugrid_to_wgs84(netCDF_creator(mk), utm_crs)
        best_grid = functions.unstructuredGridCreator(grid_uds)
        info["grid"] = json.loads(best_grid.to_json())
        # 'level' exists only when the best trial used custom mode (auto has no level -> was KeyError: 'level')
        display_params = {k: (f"{v:.3f}" if isinstance(v, float) else v) for k, v in best_params.items()}
        project_cache['grid_uds'] = grid_uds; info["best_params"] = study.best_params
        info["status"] = "finished"
        info["message"] = f"Completed {len(completed)} trials - Best parameters: {display_params}"
    except Exception as e:
        if info:
            info["status"], info["message"] = "failed", f"Internal Error: {e}"

# Local optimization: only the nodes inside the selected areas + a transition band around them move;
# every node outside the band keeps its position and every link outside the band stays as it is
def _copy_kernel(mesh: Mesh2d) -> MeshKernel:
    k = MeshKernel()
    k.mesh2d_set(Mesh2d(np.array(mesh.node_x, dtype=np.float64), np.array(mesh.node_y, dtype=np.float64),
        np.array(mesh.edge_nodes, dtype=np.int32)))
    return k

def _rings_to_geometry(polys) -> GeometryList:
    """Shapely polygons -> one GeometryList (rings separated by -999) for MeshKernel."""
    xs, ys = [], []
    for poly in polys:
        x, y = np.asarray(poly.exterior.coords.xy[0], dtype=np.float64), np.asarray(poly.exterior.coords.xy[1], dtype=np.float64)
        if xs: xs.append(np.array([-999.0])); ys.append(np.array([-999.0]))
        xs.append(x); ys.append(y)
    return GeometryList(np.concatenate(xs), np.concatenate(ys))

def _median_link_length(mesh, polygon) -> float:
    """Median length of the links inside `polygon` (shapely, grid CRS): the cell size there."""
    from shapely import contains_xy
    en = np.asarray(mesh.edge_nodes, dtype=np.int64).reshape(-1, 2)
    length = np.hypot(mesh.node_x[en[:, 0]] - mesh.node_x[en[:, 1]], mesh.node_y[en[:, 0]] - mesh.node_y[en[:, 1]])
    inside = contains_xy(polygon, np.asarray(mesh.edge_x), np.asarray(mesh.edge_y))
    return float(np.median(length[inside] if inside.any() else length))

def local_selection(mesh, areas: list, crs: str, band_cells: float = 1.0) -> dict:
    """Areas drawn on the map ([[ [lat, lon], ... ], ...]) -> the selection of the local optimization (grid CRS):
    'core' = the areas, 'movable' = the areas + a transition band of `band_cells` cells around them
    (the nodes there may move so the optimized area joins the rest of the grid smoothly)."""
    from shapely.ops import unary_union
    from shapely.geometry import MultiPolygon as MP
    tr = Transformer.from_crs("EPSG:4326", crs, always_xy=True); polys = []
    for ring in areas or []:
        pts = np.asarray(ring, dtype=np.float64)
        if pts.ndim != 2 or pts.shape[0] < 3 or pts.shape[1] != 2: continue
        x, y = tr.transform(pts[:, 1], pts[:, 0])
        poly = Polygon(np.column_stack([x, y])).buffer(0)
        if not poly.is_empty and poly.area > 0: polys.append(poly)
    if not polys: raise GridError("Select at least one valid area (3 or more vertices).")
    core = unary_union(polys)
    band = max(0.0, float(band_cells)) * _median_link_length(mesh, core)
    movable = core.buffer(band) if band > 0 else core
    parts = lambda g: list(g.geoms) if isinstance(g, MP) else [g]
    return {"core": core, "movable": movable, "band_m": round(band, 1),
        "core_geom": _rings_to_geometry(parts(core)), "movable_geom": _rings_to_geometry(parts(movable))}

def _node_mask(mesh, polygon) -> np.ndarray:
    from shapely import contains_xy
    return contains_xy(polygon, np.asarray(mesh.node_x), np.asarray(mesh.node_y))

def region_stats(mk: MeshKernel, polygon) -> dict:
    """Orthogonality of the links with at least one node inside `polygon` (shapely, grid CRS): n, max, mean, p95."""
    mesh = mk.mesh2d_get()
    orth = np.asarray(mk.mesh2d_get_orthogonality().values, dtype=np.float64)
    en = np.asarray(mesh.edge_nodes, dtype=np.int64).reshape(-1, 2)
    mask = _node_mask(mesh, polygon)[en].any(axis=1)
    if mask.size != orth.size: return {"n": 0}
    o = orth[mask & (orth != -999)]
    if not o.size: return {"n": 0}
    r4 = lambda v: round(float(v), 4)
    return {"n": int(o.size), "max": r4(o.max()), "mean": r4(o.mean()), "p95": r4(np.percentile(o, 95))}

def _fixed_edges(mesh, movable) -> set:
    """Links with both nodes outside the movable zone, as rounded coordinate pairs (independent of node numbering)."""
    en = np.asarray(mesh.edge_nodes, dtype=np.int64).reshape(-1, 2)
    out = ~_node_mask(mesh, movable)
    keep = en[out[en].all(axis=1)]
    x, y = np.round(np.asarray(mesh.node_x), 6), np.round(np.asarray(mesh.node_y), 6)
    a, b = list(zip(x[keep[:, 0]], y[keep[:, 0]])), list(zip(x[keep[:, 1]], y[keep[:, 1]]))
    return {(p, q) if p <= q else (q, p) for p, q in zip(a, b)}

def worst_links(mk: MeshKernel, crs: str, count: int = 10, rings: float = 3.0) -> list:
    """The `count` links with the largest orthogonality, each with a suggested area: a circle around the link with
    a radius of `rings` times the local link length (enough cells for the nodes to move). Coordinates in lat/lon."""
    k, crs_m = to_metric_kernel(mk, crs)
    mesh = k.mesh2d_get()
    orth = np.asarray(k.mesh2d_get_orthogonality().values, dtype=np.float64)
    en = np.asarray(mesh.edge_nodes, dtype=np.int64).reshape(-1, 2)
    length = np.hypot(mesh.node_x[en[:, 0]] - mesh.node_x[en[:, 1]], mesh.node_y[en[:, 0]] - mesh.node_y[en[:, 1]])
    valid = np.flatnonzero(orth != -999)
    if not valid.size: return []
    order = valid[np.argsort(orth[valid])[::-1][:max(1, int(count))]]
    tr = Transformer.from_crs(crs_m, "EPSG:4326", always_xy=True)
    angle, out = np.linspace(0, 2 * np.pi, 25), []
    for i in order:
        cx, cy = float(mesh.edge_x[i]), float(mesh.edge_y[i])
        near = np.hypot(mesh.edge_x - cx, mesh.edge_y - cy) < 2 * length[i]       # local cell size around the link
        radius = float(rings * np.median(length[near])) if near.any() else float(rings * length[i])
        lon, lat = tr.transform(cx + radius * np.cos(angle), cy + radius * np.sin(angle))
        clon, clat = tr.transform(cx, cy)
        out.append({"lat": float(clat), "lon": float(clon), "orth": round(float(orth[i]), 4), "radius": round(radius, 1),
            "area": [[float(a), float(b)] for a, b in zip(lat, lon)]})
    return out

def local_kernel(base_mesh: Mesh2d, sel: dict, land: GeometryList, flip: bool,
    params: OrthogonalizationParameters, fixed: set) -> MeshKernel:
    """Orthogonalize (and optionally flip edges) inside the movable zone only. Small flow links are removed only
    when that does not touch the grid outside the zone. ValueError if anything outside the zone changed."""
    mk = _copy_kernel(base_mesh)
    if flip: mk.mesh2d_flip_edges(True, False, sel["movable_geom"], land)
    mk.mesh2d_compute_orthogonalization(
        project_to_land_boundary_option=ProjectToLandBoundaryOption.DO_NOT_PROJECT_TO_LANDBOUNDARY,
        orthogonalization_parameters=params, land_boundaries=land, selecting_polygon=sel["movable_geom"])
    if not fixed <= _fixed_edges(mk.mesh2d_get(), sel["movable"]):
        raise ValueError("The grid outside the selected zone was changed.")
    trial = _copy_kernel(mk.mesh2d_get())
    try:
        remove_small_flow_edges(trial)
        if fixed <= _fixed_edges(trial.mesh2d_get(), sel["movable"]): mk = trial   # only small links inside the zone
    except GridError: pass
    return mk

def local_objective(trial: optuna.trial.Trial, base_mesh: Mesh2d, sel: dict, land: GeometryList, fixed: set,
    space: dict, stop_checker=None):
    """One trial. Minimizes the largest orthogonality of the links in the movable zone (areas + transition band);
    the links outside it do not change."""
    if stop_checker and stop_checker():
        trial.study.stop()
        raise optuna.TrialPruned("Stopped by user before execution.")
    try:
        flip = trial.suggest_categorical("flip_edges", [False, True])
        params = OrthogonalizationParameters(
            outer_iterations=trial.suggest_int("outer_iterations", *space["outer_iterations"]),
            boundary_iterations=trial.suggest_int("boundary_iterations", *space["boundary_iterations"]),
            inner_iterations=trial.suggest_int("inner_iterations", *space["inner_iterations"]),
            orthogonalization_to_smoothing_factor=trial.suggest_float("smoothing_factor", *space["smoothing_factor"]))
        mk = local_kernel(base_mesh, sel, land, flip, params, fixed)
        zone, core, stats = region_stats(mk, sel["movable"]), region_stats(mk, sel["core"]), ortho_stats(mk)
        if not zone.get("n"):
            trial.set_user_attr("stats", None)
            return 1e6
        trial.set_user_attr("stats", {**stats, "zone": zone, "core": core})
        if stop_checker and stop_checker(): trial.study.stop()
        if zone["max"] == 0: trial.study.stop()
        return zone["max"]
    except optuna.TrialPruned: raise
    except BaseException:
        trial.set_user_attr("stats", None)
        return 1e6

def local_callback(study: optuna.study.Study, trial: optuna.trial.FrozenTrial, info: dict, n: int):
    iteration = trial.number + 1
    progress = round(iteration / n * 100, 2)
    stats = trial.user_attrs.get("stats") or {}
    try: best = study.best_trial.user_attrs.get("stats") or {}
    except ValueError: best = {}
    zone, b_zone = stats.get("zone") or {}, best.get("zone") or {}
    fmt = lambda v: "-" if v is None else f"{v:.4f}"
    info["progress"] = progress
    info["message"] = (f"Completed: {progress:.1f}% ({iteration}/{n}) - Current: area max {fmt(zone.get('max'))} "
        f"[Best: area max {fmt(b_zone.get('max'))} (whole grid {fmt(best.get('max'))})"
        f" - before: area max {fmt(info['before']['zone'].get('max'))}]")
    info["history"].append({"iteration": iteration,
        "area_max": zone.get("max"), "area_p95": zone.get("p95"), "grid_max": stats.get("max"),
        "best_area_max": b_zone.get("max"), "best_grid_max": best.get("max")})
    if info.get("stop"): study.stop()

def run_local_optimization(processes: dict, key: str, iterations: int, areas: list, band_cells: float,
    space: dict, project_cache: dict) -> None:
    """Optimize the selected areas (+ transition band) of the grid in memory. The result is kept only when the
    largest orthogonality in the zone goes down; the previous grid is kept for Undo."""
    info = processes[key]
    try:
        def stop_checker():
            current = processes.get(key)
            return current.get("stop", False) if current else True
        mk_old, crs = to_metric_kernel(project_cache["mk"], project_cache.get("mk_crs", "EPSG:4326"))
        base_mesh = mk_old.mesh2d_get()
        sel = local_selection(base_mesh, areas, crs, band_cells)
        before = {"zone": region_stats(mk_old, sel["movable"]), "grid": ortho_stats(mk_old)}
        if not before["zone"].get("n"):
            info["status"], info["message"] = "failed", "The selected areas contain no grid nodes. Draw them over the grid."
            return
        info["before"] = before
        land, fixed = mk_old.mesh2d_get_mesh_boundaries_as_polygons(), _fixed_edges(base_mesh, sel["movable"])
        study = optuna.create_study(sampler=optuna.samplers.TPESampler(seed=42), direction="minimize")
        study.optimize(partial(local_objective, base_mesh=base_mesh, sel=sel, land=land, fixed=fixed, space=space,
            stop_checker=stop_checker), n_trials=iterations, callbacks=[partial(local_callback, info=info, n=iterations)])
        completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE and t.value < 1e6]
        if not completed:
            info["status"] = "stopped" if info.get("stop") else "failed"
            info["message"], info["grid"] = "No valid trial completed. The grid was not changed.", None
            return
        best = study.best_trial
        if best.value >= before["zone"]["max"]:
            info["status"], info["grid"] = "finished", None
            info["message"] = (f"Completed {len(completed)} trials - no improvement: area max stays "
                f"{before['zone']['max']:.4f}. The grid was not changed.")
            return
        info["status"], info["message"] = "finalizing", "Generating final grid..."
        p = best.params
        mk = local_kernel(base_mesh, sel, land, p["flip_edges"], OrthogonalizationParameters(
            outer_iterations=p["outer_iterations"], boundary_iterations=p["boundary_iterations"],
            inner_iterations=p["inner_iterations"], orthogonalization_to_smoothing_factor=p["smoothing_factor"]), fixed)
        grid_uds = ugrid_to_wgs84(netCDF_creator(mk), crs)
        project_cache["local_undo"] = {"mk": project_cache["mk"], "mk_crs": project_cache.get("mk_crs"),
            "grid_uds": project_cache.get("grid_uds")}                       # one step back (Undo)
        project_cache["mk"], project_cache["mk_crs"], project_cache["grid_uds"] = mk, crs, grid_uds
        after = {"zone": region_stats(mk, sel["movable"]), "grid": ortho_stats(mk)}
        info["final_stats"], info["grid"] = after["grid"], grid_content(grid_uds)
        info["status"] = "finished"
        info["message"] = (f"Completed {len(completed)} trials - area max (incl. {sel['band_m']} m transition band) "
            f"{before['zone']['max']:.4f} -> {after['zone']['max']:.4f}, whole grid max {before['grid']['max']:.4f} -> "
            f"{after['grid']['max']:.4f}. The grid outside the areas is unchanged. Interpolate the depth again before saving.")
    except GridError as e:
        info["status"], info["message"] = "failed", str(e)
    except Exception as e:
        if info: info["status"], info["message"] = "failed", f"Internal Error: {e}"

def undo_local_optimization(project_cache: dict) -> dict:
    """Put back the grid from before the last local optimization."""
    prev = project_cache.pop("local_undo", None)
    if not prev: raise GridError("Nothing to undo.")
    project_cache["mk"], project_cache["mk_crs"], project_cache["grid_uds"] = prev["mk"], prev["mk_crs"], prev["grid_uds"]
    return grid_content(prev["grid_uds"])

def mk_from_params(params, polygon, base_meshes=None):
    mk = _start_kernel(params['mode'], params.get('level'), polygon, base_meshes)
    ortho_params = OrthogonalizationParameters(outer_iterations=params['outer_iterations'],
        boundary_iterations=params['boundary_iterations'],
        inner_iterations=params['inner_iterations'],
        orthogonalization_to_smoothing_factor=params['smoothing_factor'])
    mk.mesh2d_compute_orthogonalization(project_to_land_boundary_option=ProjectToLandBoundaryOption.DO_NOT_PROJECT_TO_LANDBOUNDARY,
        orthogonalization_parameters=ortho_params, land_boundaries=polygon)
    return mk

def write_dflowfm_net(path, node_x, node_y, node_z, face_nodes, spherical=True, epsg=4326):
    import netCDF4
    node_x = np.asarray(node_x, dtype=np.float64)
    node_y = np.asarray(node_y, dtype=np.float64)
    node_z = np.asarray(node_z, dtype=np.float64)
    fn = np.asarray(face_nodes, dtype=np.float64)
    fn = np.where(np.isfinite(fn), fn, -1).astype(np.int64)
    nmax, nnode, faces = fn.shape[1], node_x.size, []
    for row in fn:
        ids = row[row >= 0]
        _, first = np.unique(ids, return_index=True); ids = ids[np.sort(first)]
        if ids.size < 3: continue
        xs, ys = node_x[ids], node_y[ids]
        if np.sum(xs * np.roll(ys, -1) - np.roll(xs, -1) * ys) < 0: ids = ids[::-1]
        faces.append(ids)
    if not faces: raise GridError("Grid has no valid cells to save.")
    nface = len(faces)
    edge_index, edge_nodes, edge_faces = {}, [], []
    for f, ids in enumerate(faces):
        for a, b in zip(ids, np.roll(ids, -1)):
            key = (int(min(a, b)), int(max(a, b)))
            e = edge_index.get(key)
            if e is None:
                edge_index[key] = len(edge_nodes); edge_nodes.append(key); edge_faces.append([f, -1])
            else: edge_faces[e][1] = f
    edge_nodes = np.asarray(edge_nodes, dtype=np.int32)
    edge_faces = np.asarray(edge_faces, dtype=np.int32)
    fn_out = np.full((nface, nmax), constants.FILL_INT, dtype=np.int32)
    xb = np.full((nface, nmax), constants.FILL_DBL); yb = np.full((nface, nmax), constants.FILL_DBL)
    fx, fy = np.empty(nface), np.empty(nface)
    for f, ids in enumerate(faces):
        k = ids.size
        fn_out[f, :k] = ids + 1
        xb[f, :k], yb[f, :k] = node_x[ids], node_y[ids]
        fx[f], fy[f] = node_x[ids].mean(), node_y[ids].mean()
    ex, ey = node_x[edge_nodes].mean(axis=1), node_y[edge_nodes].mean(axis=1)
    if spherical:
        xunit, yunit, xstd, ystd, crs_name = "degrees_east", "degrees_north", "longitude", "latitude", "wgs84"
    else:
        xunit = yunit = "m"; xstd, ystd = "projection_x_coordinate", "projection_y_coordinate"
        crs_name = "projected_coordinate_system"
    with netCDF4.Dataset(path, "w", format="NETCDF3_CLASSIC") as d:
        d.setncatts({"institution": "Private", "references": "vanlnNTNU@gmail.com",
            "source": "Fjord-Platform", "Conventions": "CF-1.8 UGRID-1.0 Deltares-0.10"})
        for name, size in (("Two", 2), ("mesh2d_nEdges", len(edge_nodes)), ("mesh2d_nNodes", nnode),
            ("mesh2d_nFaces", nface), ("mesh2d_nMax_face_nodes", nmax)):
            d.createDimension(name, size)
        crs = d.createVariable(crs_name, "i4")
        crs_attrs = {"name": "WGS 84" if spherical else f"EPSG:{epsg}", "epsg": np.int32(epsg),
            "EPSG_code": f"EPSG:{epsg}", "grid_mapping_name": "latitude_longitude" if spherical else "transverse_mercator"}
        if spherical:
            crs_attrs.update({"longitude_of_prime_meridian": 0.0, "semi_major_axis": 6378137.0,
                "semi_minor_axis": 6356752.314245, "inverse_flattening": 298.257223563})
        crs.setncatts(crs_attrs); crs.assignValue(epsg)
        m = d.createVariable("mesh2d", "i4")
        m.setncatts({
            "cf_role": "mesh_topology", "long_name": "Topology data of 2D mesh", "topology_dimension": np.int32(2),
            "node_coordinates": "mesh2d_node_x mesh2d_node_y", "node_dimension": "mesh2d_nNodes",
            "max_face_nodes_dimension": "mesh2d_nMax_face_nodes",
            "edge_node_connectivity": "mesh2d_edge_nodes", "edge_dimension": "mesh2d_nEdges",
            "edge_coordinates": "mesh2d_edge_x mesh2d_edge_y",
            "face_node_connectivity": "mesh2d_face_nodes", "face_dimension": "mesh2d_nFaces",
            "edge_face_connectivity": "mesh2d_edge_faces", "face_coordinates": "mesh2d_face_x mesh2d_face_y"})
        def var(name, dtype, dims, data, fill=None, **attrs):
            v = d.createVariable(name, dtype, dims, fill_value=fill)
            v.setncatts(attrs); v[:] = data
            return v
        var("mesh2d_node_x", "f8", ("mesh2d_nNodes",), node_x, units=xunit, standard_name=xstd, long_name="x-coordinate of mesh nodes", grid_mapping=crs_name)
        var("mesh2d_node_y", "f8", ("mesh2d_nNodes",), node_y, units=yunit, standard_name=ystd, long_name="y-coordinate of mesh nodes", grid_mapping=crs_name)
        var("mesh2d_node_z", "f8", ("mesh2d_nNodes",), np.where(np.isfinite(node_z), node_z, constants.FILL_DBL), constants.FILL_DBL,
            mesh="mesh2d", location="node", coordinates="mesh2d_node_x mesh2d_node_y", standard_name="altitude",
            long_name="z-coordinate of mesh nodes", units="m", grid_mapping=crs_name)
        var("mesh2d_edge_x", "f8", ("mesh2d_nEdges",), ex, units=xunit, standard_name=xstd, long_name="characteristic x-coordinate of the mesh edge (e.g. midpoint)")
        var("mesh2d_edge_y", "f8", ("mesh2d_nEdges",), ey, units=yunit, standard_name=ystd, long_name="characteristic y-coordinate of the mesh edge (e.g. midpoint)")
        var("mesh2d_edge_nodes", "i4", ("mesh2d_nEdges", "Two"), edge_nodes + 1,
            cf_role="edge_node_connectivity", long_name="Start and end nodes of mesh edges", start_index=np.int32(1))
        var("mesh2d_face_nodes", "i4", ("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), fn_out, constants.FILL_INT,
            cf_role="face_node_connectivity", long_name="Vertex nodes of mesh faces (counterclockwise)", start_index=np.int32(1))
        var("mesh2d_edge_faces", "i4", ("mesh2d_nEdges", "Two"), edge_faces + 1, constants.FILL_INT,   # cạnh biên: 0
            cf_role="edge_face_connectivity", long_name="Neighboring faces of mesh edges", start_index=np.int32(1))
        var("mesh2d_face_x", "f8", ("mesh2d_nFaces",), fx, units=xunit, standard_name=xstd, long_name="Characteristic x-coordinate of mesh face", bounds="mesh2d_face_x_bnd")
        var("mesh2d_face_y", "f8", ("mesh2d_nFaces",), fy, units=yunit, standard_name=ystd, long_name="Characteristic y-coordinate of mesh face", bounds="mesh2d_face_y_bnd")
        var("mesh2d_face_x_bnd", "f8", ("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), xb, constants.FILL_DBL, units=xunit, standard_name=xstd, long_name="x-coordinate bounds of mesh faces (i.e. corner coordinates)")
        var("mesh2d_face_y_bnd", "f8", ("mesh2d_nFaces", "mesh2d_nMax_face_nodes"), yb, constants.FILL_DBL, units=yunit, standard_name=ystd, long_name="y-coordinate bounds of mesh faces (i.e. corner coordinates)")

def save_dflowfm_net(grid_uds: xr.Dataset, path: str, node_z=None):
    fn = np.asarray(grid_uds['mesh2d_face_nodes'].values, dtype=np.float64)
    start = grid_uds['mesh2d_face_nodes'].attrs.get('start_index', 1)
    if node_z is None: node_z = grid_uds['mesh2d_node_z'].values
    write_dflowfm_net(path, grid_uds['mesh2d_node_x'].values, 
        grid_uds['mesh2d_node_y'].values, node_z, fn - start, spherical=True, epsg=4326)

# Grid quality check / repair of small flow links
def to_metric_kernel(mk: MeshKernel, crs: str):
    """MeshKernel in metres. A grid in lon/lat is copied to its UTM zone (small-flow-link and angle checks need metres)."""
    c = CRS.from_user_input(crs)
    if not c.is_geographic: return mk, c.to_string()
    from pyproj import Transformer
    mesh = mk.mesh2d_get()
    utm = gpd.GeoSeries(gpd.points_from_xy(mesh.node_x, mesh.node_y), crs="EPSG:4326").estimate_utm_crs()
    x, y = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform(mesh.node_x, mesh.node_y)
    k = MeshKernel()
    k.mesh2d_set(Mesh2d(np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64), mesh.edge_nodes.astype(np.int32)))
    return k, utm.to_string()

def _face_matrix(mesh):
    npf = np.asarray(mesh.nodes_per_face, dtype=int)
    fn = np.full((npf.size, max(int(npf.max()), 3) if npf.size else 3), -1, dtype=np.int64)
    off = np.r_[0, np.cumsum(npf)[:-1]]
    for i, (o, n) in enumerate(zip(off, npf)): fn[i, :n] = mesh.face_nodes[o:o + n]
    return fn

def _boundary_band(mesh) -> np.ndarray:
    """True for every edge that touches the grid boundary (one of its nodes lies on an edge used by one cell)."""
    edge_nodes = np.asarray(mesh.edge_nodes, dtype=np.int64).reshape(-1, 2)
    face_nodes, npf = np.asarray(mesh.face_nodes, dtype=np.int64), np.asarray(mesh.nodes_per_face, dtype=np.int64)
    pairs, start = [], 0
    for n in npf:                                       # the sides of every cell
        nodes = face_nodes[start:start + n]; start += n
        pairs.append(np.sort(np.c_[nodes, np.roll(nodes, -1)], axis=1))
    if not pairs: return np.zeros(len(edge_nodes), dtype=bool)
    sides, count = np.unique(np.vstack(pairs), axis=0, return_counts=True)
    boundary_nodes = np.zeros(len(mesh.node_x), dtype=bool)
    boundary_nodes[sides[count == 1].ravel()] = True    # a side used by one cell only is on the boundary
    return boundary_nodes[edge_nodes].any(axis=1)

def ortho_stats(mk: MeshKernel) -> dict:
    """Orthogonality statistics of a grid (0 = perfect): max, mean and 95th percentile of all flow links, and
    the max / 95th percentile of the band along the boundary and of the inner grid (where the worst links are)."""
    mesh = mk.mesh2d_get()
    orth = np.asarray(mk.mesh2d_get_orthogonality().values, dtype=np.float64)
    valid = orth != -999                                # boundary sides have no flow link
    band = _boundary_band(mesh)
    if band.size != orth.size: band = np.zeros(orth.size, dtype=bool)
    o, ob, oi = orth[valid], orth[valid & band], orth[valid & ~band]
    r4 = lambda v: round(float(v), 4)
    def part(a):
        if not a.size: return {"n": 0, "max": None, "p95": None}
        return {"n": int(a.size), "max": r4(a.max()), "p95": r4(np.percentile(a, 95))}
    if not o.size: return {"n": 0}
    return {"n": int(o.size), "min": r4(o.min()), "mean": r4(o.mean()), "max": r4(o.max()),
        "p95": r4(np.percentile(o, 95)), "interior": part(oi), "boundary": part(ob)}

def _triangle_angles(mesh):
    """(min angle, max angle) in degrees of every triangle."""
    fn = _face_matrix(mesh)
    tri = fn[(fn[:, :3] >= 0).all(axis=1) & ((fn.shape[1] == 3) | (fn[:, 3:] < 0).all(axis=1)), :3]
    if tri.size == 0: return np.array([]), np.array([])
    P, ang = np.stack([mesh.node_x[tri], mesh.node_y[tri]], axis=-1), []
    for j in range(3):
        u, v = P[:, (j + 1) % 3] - P[:, j], P[:, (j + 2) % 3] - P[:, j]
        cos = (u * v).sum(-1) / (np.linalg.norm(u, axis=-1) * np.linalg.norm(v, axis=-1))
        ang.append(np.degrees(np.arccos(np.clip(cos, -1, 1))))
    ang = np.stack(ang, axis=1)
    return ang.min(axis=1), ang.max(axis=1)

def grid_quality_report(mk: MeshKernel, crs: str) -> dict:
    """What D-Flow FM will complain about, plus the angle/orthogonality statistics of the grid."""
    from pyproj import Transformer
    k, crs_m = to_metric_kernel(mk, crs)
    mesh = k.mesh2d_get()
    centers = k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD)
    cx, cy = np.asarray(centers.x_coordinates), np.asarray(centers.y_coordinates); points = []
    if cx.size:
        lon, lat = Transformer.from_crs(crs_m, "EPSG:4326", always_xy=True).transform(cx, cy)
        points = [[float(a), float(b)] for a, b in zip(lat, lon)]
    amin, amax = _triangle_angles(mesh)
    orth = np.asarray(k.mesh2d_get_orthogonality().values); 
    orth, stats = orth[orth != -999], ortho_stats(k)
    return {"n_nodes": int(mesh.node_x.size), "n_edges": int(mesh.edge_x.size), "n_faces": int(mesh.face_x.size),
        "small_links": int(cx.size), "small_link_points": points,           # [lat, lon] for Leaflet
        "obtuse_cells": int((amax > 90).sum()),
        "max_angle": round(float(amax.max()), 1) if amax.size else None,
        "min_angle": round(float(amin.min()), 1) if amin.size else None,
        "max_orthogonality": round(float(orth.max()), 4) if orth.size else None,
        "mean_orthogonality": round(float(orth.mean()), 4) if orth.size else None, "orthogonality": stats}

def grid_content(grid_uds: xr.Dataset) -> dict:
    """GeoJSON of cells and nodes for the map (same as grid_creator_sync returns)."""
    grid = functions.unstructuredGridCreator(grid_uds)
    nodes = functions.nodes_from_grid(grid)
    nodes['Lat'], nodes['Lon'] = nodes.geometry.y, nodes.geometry.x
    return {'point': json.loads(nodes.to_json()), 'polygon': json.loads(grid.to_json())}

def fix_cached_grid_small_links(project_cache: dict) -> dict:
    """Remove the small flow links of the grid in memory (grid page). Updates mk, mk_crs and grid_uds."""
    mk = project_cache.get('mk')
    if mk is None: raise GridError("No grid in memory. Generate or optimize a grid first.")
    k, crs_m = to_metric_kernel(mk, project_cache.get('mk_crs', "EPSG:4326"))
    n_links = k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD).x_coordinates.size
    removed = remove_small_flow_edges(k)
    left = k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD).x_coordinates.size
    grid_uds = ugrid_to_wgs84(netCDF_creator(k), crs_m)
    project_cache['mk'], project_cache['mk_crs'], project_cache['grid_uds'] = k, crs_m, grid_uds
    project_cache.pop('local_undo', None)          # Undo would bring the removed small links back
    return {"small_links": int(n_links), "removed_cells": int(removed), "left": int(left), "content": grid_content(grid_uds)}

def fix_net_file_small_flow_links(path: str, threshold: float = constants.SMALL_FLOW_EDGE_THRESHOLD) -> dict:
    """Remove small flow links from a saved *_net.nc (scenario input). The original file is kept as a backup;
    the depth of every node is taken from the nearest node of the original grid."""
    with netCDF4.Dataset(path) as d:
        d.set_auto_mask(False)
        if 'mesh2d_node_x' not in d.variables or 'mesh2d_edge_nodes' not in d.variables:
            raise GridError("The grid file is not a UGRID (mesh2d) file. Save the grid again from the Grid tab.")
        x, y = d['mesh2d_node_x'][:].astype(np.float64), d['mesh2d_node_y'][:].astype(np.float64)
        z = d['mesh2d_node_z'][:].astype(np.float64) if 'mesh2d_node_z' in d.variables else np.zeros_like(x)
        ev = d['mesh2d_edge_nodes']; en = ev[:].astype(np.int64) - int(getattr(ev, 'start_index', 1))
        spherical = 'degree' in str(getattr(d['mesh2d_node_x'], 'units', '')).lower()
        epsg = 4326
        for v in d.variables.values():
            if hasattr(v, 'epsg'): epsg = int(np.asarray(v.epsg).ravel()[0]); break
    if spherical:
        utm = gpd.GeoSeries(gpd.points_from_xy(x, y), crs="EPSG:4326").estimate_utm_crs()
        xm, ym = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform(x, y)
        xm, ym = np.asarray(xm, dtype=np.float64), np.asarray(ym, dtype=np.float64)
    else: xm, ym = x, y
    k = MeshKernel(); k.mesh2d_set(Mesh2d(xm, ym, en.ravel().astype(np.int32)))
    n_links = k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD).x_coordinates.size
    n_before = k.mesh2d_get().face_x.size
    removed = remove_small_flow_edges(k, threshold)
    if removed == 0: return {"changed": False, "small_links": int(n_links), "removed_cells": 0, "backup": None,
        "message": "No small flow links found in the grid."}
    mesh = k.mesh2d_get()
    z_new = z[KDTree(np.c_[xm, ym]).query(np.c_[mesh.node_x, mesh.node_y])[1]]
    nx, ny = mesh.node_x, mesh.node_y
    if spherical: nx, ny = Transformer.from_crs(utm, "EPSG:4326", always_xy=True).transform(nx, ny)
    # Write to a temporary file first, then replace the old grid in one step (no half-written grid on errors)
    root, ext = os.path.splitext(path); tmp = f"{root}_tmp{ext}"
    try:
        write_dflowfm_net(tmp, nx, ny, z_new, _face_matrix(mesh), spherical=spherical, epsg=epsg)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.remove(tmp)
    deleted = remove_old_grid_files(os.path.dirname(path), keep_file=os.path.basename(path))
    left = k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD).x_coordinates.size
    return {"changed": True, "small_links": int(n_links), "removed_cells": int(n_before - mesh.face_x.size),
        "left": int(left), "deleted": deleted,
        "message": f"Removed {n_links} small flow link(s) ({n_before - mesh.face_x.size} of {n_before} cells merged). "
        f"The grid file '{os.path.basename(path)}' was replaced."}

def remove_old_grid_files(folder: str, keep_file: str, old_file: str | None = None) -> list:
    """Delete the previous grid of a scenario and all backup copies. Only grid files are touched:
    the old NetFile, other *_net.nc files and *_backup_*.nc / *_tmp.nc copies. Other .nc inputs
    (meteo, boundary data, ...) are never deleted. Returns the names of the deleted files."""
    import glob, re
    keep = os.path.normcase(os.path.abspath(os.path.join(folder, keep_file)))
    candidates = set(glob.glob(os.path.join(folder, "*_net.nc")))
    candidates |= {p for p in glob.glob(os.path.join(folder, "*.nc"))
        if re.search(r"_backup_\d{8}_\d{6}\.nc$|_tmp\.nc$", os.path.basename(p), re.IGNORECASE)}
    if old_file: candidates.add(os.path.join(folder, old_file))
    deleted = []
    for p in candidates:
        if os.path.normcase(os.path.abspath(p)) == keep or not os.path.isfile(p): continue
        try: os.remove(p); deleted.append(os.path.basename(p))
        except OSError as e: print(f"Could not delete old grid file {p}: {e}")
    return sorted(deleted)

def update_scenario_grid(input_dir: str, mdu_path: str, new_grid_path: str, new_name: str | None = None) -> dict:
    """Put a new grid into a scenario: copy it to the input folder, point NetFile in the MDU to it,
    then delete the old grid file and its backups."""
    import shutil, re
    new_name = new_name or os.path.basename(new_grid_path)
    dst = os.path.join(input_dir, new_name)
    with open(mdu_path, 'r', encoding='utf-8', errors='ignore') as f: lines = f.readlines()
    old_name = None
    for i, line in enumerate(lines):
        m = re.match(r'^(\s*NetFile\s*=\s*)([^#\r\n]*?)(\s*(#.*)?)(\r?\n?)$', line, re.IGNORECASE)
        if m:
            old_name = m.group(2).strip() or None
            lines[i] = f"{m.group(1)}{new_name}{m.group(3)}{m.group(5) or os.linesep}"
            break
    else: raise GridError("NetFile not found in the MDU file.")
    if os.path.normcase(os.path.abspath(new_grid_path)) != os.path.normcase(os.path.abspath(dst)):
        tmp = dst + ".copying"
        shutil.copy2(new_grid_path, tmp); os.replace(tmp, dst)
    with open(mdu_path, 'w', encoding='utf-8') as f: f.writelines(lines)
    deleted = remove_old_grid_files(input_dir, keep_file=new_name, old_file=old_name)
    return {"grid": new_name, "old_grid": old_name, "deleted": deleted}

def inspect_net_file(path: str) -> dict:
    """Check an uploaded grid file: format (UGRID / old D-Flow FM 'NetNode' format) and number of small flow links."""
    import netCDF4
    from pyproj import Transformer
    try: d = netCDF4.Dataset(path)
    except OSError: raise GridError("The file is not a NetCDF file.")
    with d:
        d.set_auto_mask(False)
        if 'mesh2d_node_x' in d.variables and 'mesh2d_edge_nodes' in d.variables:
            if 'UGRID' not in str(getattr(d, 'Conventions', '')).upper():
                raise GridError("The grid file has no 'Conventions = UGRID-1.0' attribute, "
                    "so D-Flow FM cannot read it. Save the grid again.")
            x, y = d['mesh2d_node_x'][:].astype(np.float64), d['mesh2d_node_y'][:].astype(np.float64)
            ev = d['mesh2d_edge_nodes']; en = ev[:].astype(np.int64) - int(getattr(ev, 'start_index', 1))
            spherical = 'degree' in str(getattr(d['mesh2d_node_x'], 'units', '')).lower()
            fmt = "UGRID"
        elif 'NetNode_x' in d.variables:
            return {"format": "old", "small_links": None}      # old D-Flow FM format: readable, not checked here
        else: raise GridError("The file does not contain a 2D grid (no mesh2d or NetNode variables).")
    if spherical:
        utm = gpd.GeoSeries(gpd.points_from_xy(x, y), crs="EPSG:4326").estimate_utm_crs()
        x, y = (np.asarray(v, dtype=np.float64) for v in Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform(x, y))
    k = MeshKernel(); k.mesh2d_set(Mesh2d(x, y, en.ravel().astype(np.int32)))
    return {"format": fmt, "small_links": int(k.mesh2d_get_small_flow_edge_centers(constants.DFM_SMALL_LINK_THRESHOLD).x_coordinates.size)}

def check_depth_values(z, fill: float = constants.FILL_DBL) -> dict:
    """Evaluate the depth values of the grid nodes (shared by the saved-file check and the 'Check Grid' button)."""
    result = {"has_depth": False, "n_nodes": 0, "n_missing": 0, "message": ""}
    z = np.asarray(z, dtype=np.float64).ravel()
    if z.size == 0:
        result["message"] = "The depth has not been interpolated for the grid nodes."
        return result
    valid = np.isfinite(z) & (z != fill) & (z != constants.FILL_DBL)
    result["n_nodes"], result["n_missing"] = int(z.size), int(z.size - valid.sum())
    if not valid.any():
        result["message"] = "No grid node has a depth value."
    elif np.allclose(z[valid], z[valid][0]):
        result["message"] = f"All grid nodes have the same depth ({z[valid][0]:g}); the depth has not been interpolated."
    elif result["n_missing"] > 0:
        result["message"] = f"{result['n_missing']} of {result['n_nodes']} grid nodes have no depth value."
    else: result["has_depth"] = True
    return result

def check_node_depth(path: str) -> dict:
    """Check whether the grid nodes carry interpolated depths (mesh2d_node_z / NetNode_z).
    Depth is treated as missing when the variable is absent, every value is NaN / fill value,
    or all nodes have the same value (e.g. the 0.0 written by netCDF_creator when no depth was given)."""
    result = {"has_depth": False, "n_nodes": 0, "n_missing": 0, "message": ""}
    try: d = netCDF4.Dataset(path)
    except OSError: raise GridError("The file is not a NetCDF file.")
    with d:
        d.set_auto_mask(False)
        name = 'mesh2d_node_z' if 'mesh2d_node_z' in d.variables else ('NetNode_z' if 'NetNode_z' in d.variables else None)
        if name is None:
            n = d['mesh2d_node_x'].size if 'mesh2d_node_x' in d.variables else (d['NetNode_x'].size if 'NetNode_x' in d.variables else 0)
            result.update(n_nodes=int(n), n_missing=int(n), message="The grid has no depth variable (mesh2d_node_z).")
            return result
        var = d[name]
        z = np.asarray(var[:], dtype=np.float64).ravel()
        fill = float(getattr(var, '_FillValue', constants.FILL_DBL))
    return check_depth_values(z, fill)