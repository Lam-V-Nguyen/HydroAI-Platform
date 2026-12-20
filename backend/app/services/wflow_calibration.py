"""
Calibration of a Wflow (wflow_sbm, Wflow.jl v1) model against observed river discharge.

Workflow (one call per step from wflow_calibration_router.py):
    1. load_observations / qc_discharge   -> clean observed series (UTC)
    2. snap_gauge                          -> river cell of the gauge in model coordinates
    3. run_warmup                          -> warm state at the start of the calibration period
    4. run_calibration                     -> Latin hypercube batch, one Wflow run per sample (TOML only, no map copies)
    5. surrogate / optimize_direct         -> GP + TPE on the batch (reuse calibration_functions) or TPE on Wflow itself
    6. run_and_evaluate                    -> validation period
    7. save_calibrated                     -> write the parameters into wflow_sbm.toml (backup kept)

Parameter names (same three forms as the HYD calibration, keys are Wflow standard names):
    '<name>'          value: set a uniform value          -> [input.static] <name>.value = v (replaces a map)
    '<name>_factor'   factor: multiply the map or value  -> scale = f (map) / value * f (uniform value)
    '<name>[i]'       layer i (1-based) of a layered parameter, value or factor ('<name>_factor[i]')
    optional section prefix 'forcing:' or 'cyclic:' (default 'static'), e.g.
    'forcing:atmosphere_water__precipitation_volume_flux_factor' = precipitation correction factor.
TOML syntax (Wflow.jl v1 docs): <name>.value = 2.5 | [input.static.<name>] netcdf_variable_name = "x", scale = 1.2,
offset = 0.0 | layered: scale = [2.0, 1.5], offset = [0.0, 0.0], layer = [1, 2].
"""
import os, re, json, copy, time, shutil, tomllib, subprocess, threading
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import numpy as np, pandas as pd, xarray as xr
import tomli_w, optuna
from pyproj import Transformer, Geod
from config import WFLOW_PATH, WFLOW_THREADS
from services import functions, cpu_slots, flow_connection, calibration_functions as cf

TOML_NAME, ORIGINAL_NAME, CAL_DIR = "wflow_sbm.toml", "wflow_sbm.uncalibrated.toml", "calibration"
Q_PARAM, Q_HEADER = "river_water__volume_flow_rate", "Q"
SECTIONS = ("static", "forcing", "cyclic")
UPAREA_VARS = ("meta_upstream_area", "uparea", "wflow_uparea")       # km2, written by HydroMT-Wflow
RIVER_VARS = ("river_mask", "wflow_river", "river_location__mask")
METRICS = ("KGE", "NSE", "logNSE", "PBIAS")
DIRECTION = {"KGE": "maximize", "NSE": "maximize", "logNSE": "maximize", "PBIAS": "minimize"}   # PBIAS -> |PBIAS|
STOP_FILE, RESULTS_FILE, SUMMARY_FILE = "stop.flag", "results_all.csv", "calibration_summary.csv"
DAY = 86400
# Forcing Wflow reads as mm per time step (summed when aggregated); every other forcing variable is averaged.
SUM_FORCING = ("atmosphere_water__precipitation_volume_flux", "land_surface_water__potential_evaporation_volume_flux")


# paths and config
def cal_dir(model_dir: str) -> str:
    return os.path.join(model_dir, CAL_DIR)

def new_log(log_path: str, title: str) -> None:
    """Starts the log of a job again (the client shows it live through /wflow_calib_log)."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(f"===== {title} - started {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")

def wflow_exe() -> str:
    exe = os.path.normpath(os.path.join(WFLOW_PATH, "wflow_cli", "bin", "wflow_cli.exe"))
    if not os.path.isfile(exe): raise FileNotFoundError(f"Wflow executable not found: {exe}")
    return exe

def read_config(model_dir: str, name: str = TOML_NAME) -> dict:
    path = os.path.join(model_dir, name)
    if not os.path.isfile(path): raise FileNotFoundError(f"TOML config not found: {path}")
    with open(path, "rb") as f: return tomllib.load(f)

def original_config(model_dir: str) -> dict:
    """Configuration BEFORE calibration: wflow_sbm.uncalibrated.toml once parameters were saved, else wflow_sbm.toml.
    Every trial starts from it, so saved factors are never applied twice."""
    name = ORIGINAL_NAME if os.path.isfile(os.path.join(model_dir, ORIGINAL_NAME)) else TOML_NAME
    return read_config(model_dir, name)

def write_config(cfg: dict, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f: tomli_w.dump(cfg, f)
    os.replace(tmp, path)

def _posix(path: str) -> str:
    """Absolute path with forward slashes (Julia accepts them on Windows too)."""
    return os.path.abspath(path).replace("\\", "/")

def _input_dir(model_dir: str, cfg: dict) -> str:
    """Directory Wflow resolves [input] paths against (dir_input relative to the TOML, default: the TOML folder)."""
    return os.path.normpath(os.path.join(model_dir, cfg.get("dir_input", ".")))

# run time step (e.g. daily runs of an hourly model)
def model_step(cfg: dict) -> int:
    """Time step (s) of a configuration."""
    return int((cfg.get("time") or {}).get("timestepsecs", DAY))

def run_step(settings: dict, base_cfg: dict) -> int:
    """Time step of the calibration runs: settings['timestep'] = 'day' | 'hour' | '' (model step).
    Parameters need no change: Wflow.jl v1 reads rates such as the degree-day factor or KsatVer per day."""
    native = model_step(base_cfg)
    step = {"day": DAY, "hour": 3600}.get(str(settings.get("timestep") or "").lower(), native)
    if step < native or step % native:
        raise ValueError(f"Runs at {step} s are not possible with the {native} s model forcing.")
    return step

def _forcing_vars(cfg: dict) -> dict:
    """[input.forcing]: standard name -> NetCDF variable name."""
    out = {}
    for key, e in ((cfg.get("input") or {}).get("forcing") or {}).items():
        name = e if isinstance(e, str) else (e or {}).get("netcdf_variable_name")
        if name: out[key] = name
    return out

def aggregated_forcing(model_dir: str, base_cfg: dict, step: int, log_path: str | None = None) -> str:
    """Forcing at `step` s built from the model forcing: precipitation and potential evaporation summed
    (mm per step), the other variables averaged. Each value is labelled with the END of its interval
    (closed right), as in the model forcing and the Wflow clock; incomplete intervals are dropped.
    Cached as calibration/forcing_<step>s.nc, rebuilt when the model forcing is newer."""
    src = os.path.join(_input_dir(model_dir, base_cfg), (base_cfg.get("input") or {}).get("path_forcing", ""))
    if not os.path.isfile(src): raise FileNotFoundError(f"Model forcing not found: {src}")
    dst = os.path.join(cal_dir(model_dir), f"forcing_{step}s.nc")
    if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src): return dst
    n_per = step // model_step(base_cfg)
    sums = set(v for k, v in _forcing_vars(base_cfg).items() if k in SUM_FORCING)
    os.makedirs(cal_dir(model_dir), exist_ok=True)
    tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.part"
    with xr.open_dataset(src, chunks={"time": n_per * 31}) as ds:
        tvars = [v for v in ds.data_vars if "time" in ds[v].dims]
        rs = dict(time=f"{step}s", label="right", closed="right")
        parts = [ds[[v for v in tvars if v in sums]].resample(**rs).sum(min_count=1),
                 ds[[v for v in tvars if v not in sums]].resample(**rs).mean(),
                 ds[[v for v in ds.data_vars if v not in tvars]]]
        count = ds["time"].resample(**rs).count()
        out = xr.merge(parts).sel(time=count["time"][count == n_per])
        out.attrs = {**ds.attrs, "aggregation": f"{step} s: sum of {sorted(sums)}, mean of the others (label = interval end)"}
        enc = {v: {"zlib": True, "complevel": 3, "dtype": "float32"} for v in tvars}
        enc["time"] = {k: ds["time"].encoding[k] for k in ("units", "calendar") if k in ds["time"].encoding}
        out.to_netcdf(tmp, encoding=enc)
    os.replace(tmp, dst)
    if log_path:
        functions.append_log(log_path, f"Forcing aggregated to {step} s: {os.path.basename(dst)} "
            f"({out.sizes['time']} steps, summed: {', '.join(sorted(sums)) or 'none'}).")
    return dst

def run_options(model_dir: str, settings: dict, log_path: str | None = None) -> dict:
    """Keyword arguments of trial_config for the chosen run step ({} = model step and forcing)."""
    base = original_config(model_dir)
    step = run_step(settings, base)
    if step == model_step(base): return {}
    return {"step": step, "forcing": aggregated_forcing(model_dir, base, step, log_path)}

def compare_freq(sim: pd.Series, freq: str | None) -> str | None:
    """Comparison step: `freq`, or daily means when the runs themselves are daily (hourly observations)."""
    if freq: return freq
    return "D" if len(sim) > 1 and sim.index[1] - sim.index[0] >= pd.Timedelta(days=1) else None

# 1. observations
def load_observations(source, time_col: str = "Time", value_col: str | None = None) -> pd.Series:
    """Observed discharge (m3/s) as a Series with a UTC DatetimeIndex. `source` = CSV path or DataFrame.
    value_col None -> first numeric column other than time_col. Naive times are taken as UTC."""
    df = pd.read_csv(source) if isinstance(source, (str, os.PathLike)) else source.copy()
    if time_col not in df.columns: raise ValueError(f"Column '{time_col}' not found in observations.")
    if value_col is None:
        cand = [c for c in df.columns if c != time_col and pd.to_numeric(df[c], errors="coerce").notna().any()]
        if not cand: raise ValueError("No numeric discharge column found in observations.")
        value_col = cand[0]
    t = pd.to_datetime(df[time_col], utc=True, errors="coerce")
    s = pd.Series(pd.to_numeric(df[value_col], errors="coerce").to_numpy(float), index=t, name="Q_obs")
    s = s[s.index.notna()].sort_index()
    return s[~s.index.duplicated(keep="first")]

def qc_discharge(s: pd.Series, max_flat_steps: int = 72, flat_tol: float = 1e-6,
    exclude: list | None = None) -> tuple[pd.Series, pd.DataFrame]:
    """Removes values Wflow cannot be compared with. Returns (clean, removed[time, value, reason]).
    - 'missing'  : NaN
    - 'negative' : Q < 0
    - 'flatline' : more than `max_flat_steps` identical values in a row (logger stuck, ice-affected estimates)
    - 'excluded' : inside a user period, e.g. ice season: [["2021-01-01", "2021-03-31"], ...] (UTC, inclusive)."""
    reason = pd.Series("", index=s.index, dtype=object)
    reason[s.isna()] = "missing"
    reason[(reason == "") & (s < 0)] = "negative"
    v = s.to_numpy(float)
    same = np.r_[False, np.abs(np.diff(v)) <= flat_tol]                  # equal to the previous value
    run_id = np.cumsum(~same)
    run_len = pd.Series(run_id).map(pd.Series(run_id).value_counts()).to_numpy()
    reason[(reason == "") & (run_len > max_flat_steps)] = "flatline"
    for start, end in (exclude or []):
        t0, t1 = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        reason[(reason == "") & (s.index >= t0) & (s.index <= t1)] = "excluded"
    ok = reason == ""
    removed = pd.DataFrame({"time": s.index[~ok], "value": s[~ok].to_numpy(), "reason": reason[~ok].to_numpy()})
    return s[ok], removed

def _gap_periods(s: pd.Series, step: pd.Timedelta) -> pd.DataFrame:
    """Missing time steps (no row in the file) as periods: start, end, n."""
    t = s.index.to_series()
    gap = t.diff() > 1.5 * step
    rows = [{"start": prev + step, "end": cur - step, "n": int(round((cur - prev) / step)) - 1, "reason": "no data"}
        for prev, cur in zip(t.shift()[gap], t[gap])]
    return pd.DataFrame(rows, columns=["start", "end", "n", "reason"])

def observation_summary(model_dir: str, exclude: list | None = None, max_rows: int = 300) -> dict | None:
    """Overview of calibration/observed.csv for the 'Observed Discharge' tile: record statistics (after the
    quality control) and the values not used, merged into periods (also written to observations_removed.csv)."""
    path = os.path.join(cal_dir(model_dir), "observed.csv")
    if not os.path.isfile(path): return None
    s = load_observations(path)
    if s.empty: return None
    clean, removed = qc_discharge(s, exclude=exclude)
    removed.to_csv(os.path.join(cal_dir(model_dir), "observations_removed.csv"), index=False)
    step = s.index.to_series().diff().median()
    step = step if pd.notna(step) and step > pd.Timedelta(0) else pd.Timedelta(hours=1)
    expected = int((s.index.max() - s.index.min()) / step) + 1
    periods = _gap_periods(s, step)
    if len(removed):
        r = removed.sort_values("time").reset_index(drop=True)
        new = (r["reason"] != r["reason"].shift()) | (r["time"].diff() > 1.5 * step)
        g = r.groupby(new.cumsum())
        periods = pd.concat([periods, pd.DataFrame({"start": g["time"].first(), "end": g["time"].last(),
            "n": g.size(), "reason": g["reason"].first()})], ignore_index=True)
    periods = periods.sort_values("start").reset_index(drop=True)
    q = clean.to_numpy(float)
    fmt = lambda t: pd.Timestamp(t).strftime("%Y-%m-%d %H:%M")
    return {
        "count": int(len(s)), "kept": int(len(clean)), "start": str(s.index.min()), "end": str(s.index.max()),
        "step_hours": round(step / pd.Timedelta(hours=1), 3),
        "completeness": round(100.0 * len(clean) / max(expected, 1), 1),
        # Q95 = flow exceeded 95 % of the time (low flow) = 5th percentile; Q5 = high flow
        "stats": ({"mean": float(np.mean(q)), "min": float(np.min(q)), "max": float(np.max(q)),
            "q95": float(np.percentile(q, 5)), "q50": float(np.median(q)), "q5": float(np.percentile(q, 95))}
            if len(q) else {}),
        "removed": removed["reason"].value_counts().to_dict(),
        "missing_steps": int(periods.loc[periods["reason"] == "no data", "n"].sum()) if len(periods) else 0,
        "periods_total": int(len(periods)),
        "periods": [{"start": fmt(r.start), "end": fmt(r.end), "n": int(r.n), "reason": r.reason}
            for r in periods.head(max_rows).itertuples()],
    }

# 2. gauge location
def _first_var(ds, names):
    return next((n for n in names if n in ds.variables), None)

_GEOD = Geod(ellps="WGS84")

def _river_grid(model_dir: str):
    """x, y, CRS, river mask and upstream area (km2, or None) of the static grid."""
    static_path = flow_connection.model_paths(model_dir)["static"]
    if not os.path.isfile(static_path): raise FileNotFoundError(f"Static grid not found: {static_path}")
    with xr.open_dataset(static_path) as ds:
        crs = flow_connection.get_crs(ds)
        xn = "x" if "x" in ds.dims else "lon"; yn = "y" if "y" in ds.dims else "lat"
        xs, ys = ds[xn].to_numpy(), ds[yn].to_numpy()
        river_name, upa_name = _first_var(ds, RIVER_VARS), _first_var(ds, UPAREA_VARS)
        river = (ds[river_name].to_numpy() > 0) if river_name else np.ones((ys.size, xs.size), bool)
        upa = ds[upa_name].to_numpy().astype(float) if upa_name else None
    return xs, ys, crs, river, upa

def snap_gauge(model_dir: str, lat: float, lon: float, area_km2: float | None = None,
    radius_cells: int = 3, obs_mean: float | None = None, pick: tuple | None = None) -> dict:
    """River cell of the gauge. Searches river cells within `radius_cells` of the gauge. With a known catchment
    area the cell whose upstream area matches best is taken, otherwise the nearest river cell; `pick` = (lat, lon)
    of a river cell chosen on the map overrides the choice (the gauge position is kept for the distance).
    Returns x, y (model CRS, cell centre), lat/lon of the cell, its upstream area, the error against `area_km2`
    and all candidate cells (distance, upstream area and, with the mean observed discharge `obs_mean` in m3/s,
    the specific runoff in l/s/km2 the cell would imply) so the user can check the choice."""
    xs, ys, crs, river, upa = _river_grid(model_dir)
    gx, gy = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform(lon, lat)
    ix, iy = int(np.abs(xs - gx).argmin()), int(np.abs(ys - gy).argmin())
    y0, y1 = max(0, iy - radius_cells), min(ys.size, iy + radius_cells + 1)
    x0, x1 = max(0, ix - radius_cells), min(xs.size, ix + radius_cells + 1)
    cand = [(j, i) for j in range(y0, y1) for i in range(x0, x1) if river[j, i]]
    picked = None
    if pick is not None:
        px, py = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform(pick[1], pick[0])
        picked = (int(np.abs(ys - py).argmin()), int(np.abs(xs - px).argmin()))
        if not river[picked]: raise ValueError("The picked cell is not a river cell of the model.")
        if picked not in cand: cand.append(picked)
    if not cand: raise ValueError(f"No river cell within {radius_cells} cells of the gauge ({lat:.5f}, {lon:.5f}). "
        "Click closer to a river cell on the map or increase the search radius.")
    to_ll = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    info = {}
    for c in cand:                                     # distance in metres, also for a geographic model CRS
        clon, clat = to_ll.transform(xs[c[1]], ys[c[0]])
        info[c] = (clon, clat, float(_GEOD.inv(lon, lat, clon, clat)[2]))
    if picked is not None:
        best = picked
    elif area_km2 and upa is not None:
        best = min(cand, key=lambda c: (abs(upa[c] - area_km2) / area_km2, info[c][2]))
    else:
        best = min(cand, key=lambda c: info[c][2])
    model_area = float(upa[best]) if upa is not None else None
    candidates = []
    for c in sorted(cand, key=lambda c: info[c][2]):
        a = float(upa[c]) if upa is not None else None
        candidates.append({"lat": round(info[c][1], 6), "lon": round(info[c][0], 6), "distance_m": round(info[c][2], 1),
            "area_km2": a, "q_lskm2": (round(1000 * obs_mean / a, 1) if obs_mean and a else None), "selected": c == best})
    areas = [c["area_km2"] for c in candidates if c["area_km2"]]
    return {"x": float(xs[best[1]]), "y": float(ys[best[0]]), "lat": round(info[best][1], 6), "lon": round(info[best][0], 6),
        "gauge_lat": lat, "gauge_lon": lon, "distance_m": round(info[best][2], 1),
        "model_area_km2": model_area, "observed_area_km2": area_km2,
        "area_error_pct": (round(100 * (model_area - area_km2) / area_km2, 1) if model_area and area_km2 else None),
        "q_lskm2": (round(1000 * obs_mean / model_area, 1) if obs_mean and model_area else None),
        "several_rivers": bool(len(areas) > 1 and max(areas) / max(min(areas), 1e-9) > 2),   # e.g. a confluence
        "candidates": candidates, "crs": crs.to_string()}

def river_network(model_dir: str, max_cells: int = 15000) -> dict:
    """River cells of the model for the gauge map: lat, lon and upstream area (km2). Large models keep the
    `max_cells` cells with the largest upstream area (main rivers); min_area_km2 tells where the cut was."""
    xs, ys, crs, river, upa = _river_grid(model_dir)
    j, i = np.nonzero(river)
    area = upa[j, i] if upa is not None else np.full(j.size, np.nan)
    total, min_area = int(j.size), None
    if j.size > max_cells and upa is not None:
        keep = np.argsort(np.nan_to_num(area, nan=-1))[::-1][:max_cells]
        j, i, area = j[keep], i[keep], area[keep]; min_area = round(float(np.nanmin(area)), 1)
    to_ll = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    lon, lat = to_ll.transform(xs[i], ys[j])
    blon, blat = to_ll.transform(np.array([xs.min(), xs.max(), xs.min(), xs.max()]), np.array([ys.min(), ys.min(), ys.max(), ys.max()]))
    return {"lat": np.round(lat, 5).tolist(), "lon": np.round(lon, 5).tolist(),
        "area": [None if not np.isfinite(a) else round(float(a), 1) for a in area],
        "total": total, "shown": int(j.size), "min_area_km2": min_area, "has_area": upa is not None,
        "bounds": [[float(np.min(blat)), float(np.min(blon))], [float(np.max(blat)), float(np.max(blon))]]}

def observed_mean(settings: dict) -> float | None:
    """Mean of the quality-controlled observations (m3/s), or None without observations."""
    path = settings.get("observed")
    if not path or not os.path.isfile(path): return None
    obs, _ = qc_discharge(load_observations(path), exclude=settings.get("exclude"))
    return float(obs.mean()) if obs.notna().any() else None


# 3. parameters
_NAME = re.compile(r"^(?:(static|forcing|cyclic):)?([A-Za-z0-9_]+?)(_factor)?(?:\[(\d+)\])?$")

def param_target(name: str) -> tuple[str, str, str, int | None]:
    """'<section>:<name>_factor[i]' -> (section, standard name, 'value'|'factor', layer or None)."""
    m = _NAME.match(name.strip())
    if not m: raise ValueError(f"Invalid parameter name '{name}'.")
    section, key, factor, layer = m.groups()
    layer = int(layer) if layer else None
    if layer is not None and layer < 1: raise ValueError(f"'{name}': layers are counted from 1.")
    return section or "static", key, ("factor" if factor else "value"), layer

def _entry(cfg: dict, section: str, key: str):
    return ((cfg.get("input") or {}).get(section) or {}).get(key)

def list_parameters(cfg: dict) -> list[dict]:
    """Parameters the TOML exposes (for the parameter picker): name, section, map name or uniform value."""
    out = []
    for section in SECTIONS:
        for key, e in ((cfg.get("input") or {}).get(section) or {}).items():
            if isinstance(e, str): out.append({"section": section, "name": key, "map": e})
            elif isinstance(e, dict):
                out.append({"section": section, "name": key, "map": e.get("netcdf_variable_name"),
                    "value": e.get("value"), "scale": e.get("scale")})
    return out

def validate_params(cfg: dict, names) -> list[str]:
    errors = []
    for n in names:
        try: section, key, mode, layer = param_target(n)
        except ValueError as e: errors.append(str(e)); continue
        e = _entry(cfg, section, key)
        if e is None: errors.append(f"'{key}' is not in [input.{section}] of {TOML_NAME}"); continue
        if isinstance(e, dict) and "value" not in e and "netcdf_variable_name" not in e:
            errors.append(f"'{key}' has neither a value nor a map to calibrate")
        if layer is not None and isinstance(e, dict) and isinstance(e.get("value"), list) and layer > len(e["value"]):
            errors.append(f"'{key}' has {len(e['value'])} layer value(s): layer [{layer}] is invalid")
        if layer is None and isinstance(e, dict) and isinstance(e.get("value"), list) and mode == "value":
            errors.append(f"'{key}' is layered: use '{key}[i]' or '{key}_factor'")
    return errors

def _merge_layer(entry: dict, field: str, layer: int, value: float, neutral: float) -> None:
    """scale/offset for one layer: keeps the other layers listed in entry['layer']."""
    layers = list(entry.get("layer") or [])
    vals = entry.get(field)
    vals = list(vals) if isinstance(vals, list) else [vals if vals is not None else neutral] * len(layers)
    if layer in layers: vals[layers.index(layer)] = value
    else: layers.append(layer); vals.append(value)
    entry["layer"], entry[field] = layers, vals
    other = "offset" if field == "scale" else "scale"
    ov = entry.get(other)
    ov = list(ov) if isinstance(ov, list) else [ov if ov is not None else (0.0 if other == "offset" else 1.0)] * (len(layers) - 1)
    entry[other] = (ov + [0.0 if other == "offset" else 1.0])[:len(layers)]

def apply_param(cfg: dict, name: str, value: float) -> None:
    """Writes one sampled value into cfg (in place). A factor keeps the spatial pattern of the map."""
    section, key, mode, layer = param_target(name)
    inp = cfg.setdefault("input", {}).setdefault(section, {})
    e = inp.get(key)
    if e is None: raise KeyError(f"'{key}' is not in [input.{section}]")
    e = {"netcdf_variable_name": e} if isinstance(e, str) else dict(e)
    v = float(value)
    if mode == "value":
        if layer is None: e = {"value": v}
        else:
            if not isinstance(e.get("value"), list): raise ValueError(f"'{key}' has no layered value to replace")
            vals = list(e["value"]); vals[layer - 1] = v; e = {"value": vals}
    else:                                                       # factor
        if "value" in e:
            if isinstance(e["value"], list):
                vals = [float(x) * v for x in e["value"]] if layer is None else list(e["value"])
                if layer is not None: vals[layer - 1] = float(vals[layer - 1]) * v
                e["value"] = vals
            else: e["value"] = float(e["value"]) * v
        elif layer is None:
            old = e.get("scale", 1.0)
            e["scale"] = [float(s) * v for s in old] if isinstance(old, list) else float(old) * v
        else: _merge_layer(e, "scale", layer, v, 1.0)
    inp[key] = e


# 4. run configuration and solver
def trial_config(base_cfg: dict, model_dir: str, run_dir: str, params: dict, gauge: dict,
    start: str, end: str, state_in: str | None = None, state_out: str | None = None,
    step: int | None = None, forcing: str | None = None) -> dict:
    """TOML of one run: parameters applied, period set, only the gauge discharge written (CSV).
    Model maps are read from the model folder (absolute dir_input): nothing is copied.
    step / forcing (from run_options): other time step and the forcing aggregated to it."""
    cfg = copy.deepcopy(base_cfg)
    cfg["dir_input"] = _posix(_input_dir(model_dir, base_cfg))
    cfg["dir_output"] = _posix(run_dir)
    for name, v in params.items(): apply_param(cfg, name, v)
    t = cfg.setdefault("time", {})
    t0, t1 = pd.Timestamp(str(start)[:19]), pd.Timestamp(str(end)[:19])
    if step:
        t["timestepsecs"] = int(step)
        if step % DAY == 0: t0, t1 = t0.floor("D"), t1.floor("D")     # daily forcing is labelled at 00:00 UTC
    if forcing: cfg.setdefault("input", {})["path_forcing"] = _posix(forcing)
    t["starttime"], t["endtime"] = t0.to_pydatetime(), t1.to_pydatetime()
    model, state = cfg.setdefault("model", {}), cfg.setdefault("state", {})
    model["cold_start__flag"] = state_in is None
    if state_in: state["path_input"] = _posix(state_in)
    state["path_output"] = _posix(state_out) if state_out else "outstates.nc"
    cfg["output"] = {"csv": {"path": "output.csv", "column": [
        {"header": Q_HEADER, "parameter": Q_PARAM, "coordinate": {"x": gauge["x"], "y": gauge["y"]}}]}}
    return cfg

def run_wflow(toml_path: str, user: str, label: str, log_path: str | None = None,
    stop_file: str | None = None, threads: int | None = None) -> int:
    """Runs wflow_cli on `toml_path` with cores leased from the server pool. Returns the exit code
    (-1 when stopped through `stop_file`). Solver output goes to `log_path` (appended)."""
    threads = max(1, min(threads or WFLOW_THREADS, cpu_slots.budget()))
    env = os.environ.copy(); env["JULIA_NUM_THREADS"] = str(threads)
    stopped = lambda: bool(stop_file) and os.path.exists(stop_file)
    lease = cpu_slots.acquire(user, threads, "wflow", label, cancelled=stopped)
    if lease is None or stopped():
        if lease is not None: lease.release()
        return -1
    log = open(log_path, "a", encoding="utf-8") if log_path else subprocess.DEVNULL
    try:
        proc = subprocess.Popen([wflow_exe(), toml_path], cwd=os.path.dirname(toml_path), stdout=log,
            stderr=subprocess.STDOUT, env=env, **cpu_slots.popen_kwargs())
        cpu_slots.solver_priority(proc.pid); lease.attach(proc.pid)
        while proc.poll() is None:
            if stopped():
                proc.terminate()
                try: proc.wait(timeout=30)
                except subprocess.TimeoutExpired: proc.kill()
                return -1
            time.sleep(2)
        return proc.returncode
    finally:
        lease.release()
        if log_path: log.close()

def run_logged(toml_path: str, user: str, label: str, log_path: str | None = None,
    stop_file: str | None = None) -> int:
    """run_wflow with the solver output in <run dir>/wflow.log; the job log only gets one line per run
    (and the end of the solver log when the run fails), so it stays readable with parallel runs."""
    run_log = os.path.join(os.path.dirname(toml_path), "wflow.log")
    stamp = lambda: time.strftime("%H:%M:%S")
    if log_path: functions.append_log(log_path, f"{stamp()} {label}: started.")
    t0 = time.time()
    code = run_wflow(toml_path, user, label, run_log, stop_file)
    if log_path and code not in (0, -1):
        try:
            with open(run_log, encoding="utf-8", errors="replace") as f: tail = f.readlines()[-25:]
        except OSError: tail = []
        functions.append_log(log_path, f"{stamp()} {label}: FAILED (exit code {code}, {time.time() - t0:.0f} s). "
            f"End of {os.path.relpath(run_log, os.path.dirname(log_path))}:\n" + "".join("    | " + l for l in tail))
    elif log_path and code == 0 and "warm-up" in label:
        functions.append_log(log_path, f"{stamp()} {label}: finished ({time.time() - t0:.0f} s).")
    return code

def read_simulated(run_dir: str) -> pd.Series:
    path = os.path.join(run_dir, "output.csv")
    if not os.path.isfile(path): raise FileNotFoundError(f"No Wflow output: {path}")
    df = pd.read_csv(path)
    tcol = next((c for c in df.columns if c.lower() == "time"), df.columns[0])
    qcol = next((c for c in df.columns if c == Q_HEADER or c.startswith(Q_HEADER + "_")), df.columns[1])
    t = pd.to_datetime(df[tcol], errors="coerce")
    t = t.dt.tz_localize("UTC") if t.dt.tz is None else t.dt.tz_convert("UTC")
    run_toml = os.path.join(run_dir, TOML_NAME)
    step = model_step(read_config(run_dir)) if os.path.isfile(run_toml) else 0
    if step >= DAY: t = t - pd.Timedelta(seconds=step)     # Wflow labels the step mean with its END: use the start
    return pd.Series(pd.to_numeric(df[qcol], errors="coerce").to_numpy(float), index=t, name="Q_sim")


# 5. metrics
def kge(sim, obs) -> float:
    """Kling-Gupta efficiency (Gupta et al., 2009): 1 - sqrt((r-1)^2 + (alpha-1)^2 + (beta-1)^2)."""
    if len(obs) < 3 or np.std(obs) == 0 or np.mean(obs) == 0: return np.nan
    r = np.corrcoef(sim, obs)[0, 1]
    alpha, beta = np.std(sim) / np.std(obs), np.mean(sim) / np.mean(obs)
    return float(1 - np.sqrt((r - 1) ** 2 + (alpha - 1) ** 2 + (beta - 1) ** 2))

def nse(sim, obs) -> float:
    den = np.sum((obs - np.mean(obs)) ** 2)
    return float(1 - np.sum((sim - obs) ** 2) / den) if den > 0 else np.nan

def log_nse(sim, obs, eps_frac: float = 0.01) -> float:
    """NSE of log(Q + eps), eps = 1 % of mean observed flow: weights low flows."""
    eps = eps_frac * np.mean(obs)
    return nse(np.log(np.maximum(sim, 0) + eps), np.log(np.maximum(obs, 0) + eps))

def pbias(sim, obs) -> float:
    return float(100 * np.sum(sim - obs) / np.sum(obs)) if np.sum(obs) != 0 else np.nan

def evaluate(sim: pd.Series, obs: pd.Series, start=None, end=None, freq: str | None = "D") -> dict:
    """Metrics on the common, gap-free period. freq='D': daily means first (both series), None: native step."""
    if start is not None:
        sim, obs = sim[sim.index >= pd.Timestamp(start, tz="UTC")], obs[obs.index >= pd.Timestamp(start, tz="UTC")]
    if end is not None:
        sim, obs = sim[sim.index <= pd.Timestamp(end, tz="UTC")], obs[obs.index <= pd.Timestamp(end, tz="UTC")]
    freq = compare_freq(sim, freq)
    if freq:
        sim, obs = sim.resample(freq).mean(), obs.resample(freq).mean()
    df = pd.concat([sim.rename("sim"), obs.rename("obs")], axis=1, join="inner").dropna()
    if len(df) < 3: return {**{m: np.nan for m in METRICS}, "n": int(len(df))}
    s, o = df["sim"].to_numpy(), df["obs"].to_numpy()
    return {"KGE": kge(s, o), "NSE": nse(s, o), "logNSE": log_nse(s, o), "PBIAS": pbias(s, o), "n": int(len(df))}

def objective_value(metrics: dict, objective: str) -> float:
    """Value Optuna / the surrogate work with: the metric itself, |PBIAS| for PBIAS."""
    v = metrics.get(objective, np.nan)
    return abs(v) if objective == "PBIAS" and np.isfinite(v) else v


# 6. warm-up and single evaluation
def run_warmup(model_dir: str, gauge: dict, warmup_start: str, calib_start: str, user: str,
    params: dict | None = None, log_path: str | None = None, opts: dict | None = None) -> str:
    """One cold-start run from warmup_start to calib_start; its end state starts every trial.
    Returns the path of the state file (calibration/warmup/outstates.nc)."""
    base = original_config(model_dir)
    run_dir = os.path.join(cal_dir(model_dir), "warmup")
    shutil.rmtree(run_dir, ignore_errors=True); os.makedirs(run_dir)
    state_out = os.path.join(run_dir, "outstates.nc")
    toml = os.path.join(run_dir, TOML_NAME)
    write_config(trial_config(base, model_dir, run_dir, params or {}, 
        gauge, warmup_start, calib_start, state_out=state_out, **(opts or {})), toml)
    code = run_logged(toml, user, "wflow warm-up", log_path)
    if code != 0 or not os.path.isfile(state_out):
        raise RuntimeError(f"Warm-up run failed (exit code {code}). See the log.")
    return state_out

def run_and_evaluate(model_dir: str, run_dir: str, params: dict, gauge: dict, obs: pd.Series,
    start: str, end: str, user: str, label: str, state_in: str | None = None, spinup_start: str | None = None,
    freq: str | None = "D", log_path: str | None = None, stop_file: str | None = None, opts: dict | None = None) -> dict:
    """One Wflow run + metrics. Without state_in a cold start from spinup_start (or start) is used and the
    metrics cover start..end only (validation)."""
    base = original_config(model_dir)
    shutil.rmtree(run_dir, ignore_errors=True); os.makedirs(run_dir)
    toml = os.path.join(run_dir, TOML_NAME)
    write_config(trial_config(base, model_dir, run_dir, params, gauge,
        start if state_in else (spinup_start or start), end, state_in=state_in, **(opts or {})), toml)
    code = run_logged(toml, user, label, log_path, stop_file)
    if code == -1: return {"status": "stopped"}
    if code != 0: return {"status": "failed", "code": code}
    m = evaluate(read_simulated(run_dir), obs, start, end, freq)
    return {"status": "ok", **m}


# 7. batch (Latin hypercube)
def _write_parameters(directory: str, params: dict) -> None:
    with open(os.path.join(directory, "parameters.json"), "w", encoding="utf-8") as f:
        json.dump(params, f, indent=2)

def run_calibration(processes: dict, key: str, model_dir: str, user: str, settings: dict) -> None:
    """Latin hypercube batch on the real model.
    settings = {
      "params": [[name, lower, upper, "linear"|"log"], ...],
      "n_samples": 60, "seed": 42, "parallel": 2,
      "gauge": {...from snap_gauge...}, "observed": "<csv path>", "exclude": [[start, end], ...],
      "warmup_start": "2014-09-01", "calib_start": "2015-09-01", "calib_end": "2020-08-31",
      "objective": "KGE", "freq": "D"}
    Writes calibration/<results_all.csv> (parameters + all metrics) and <calibration_summary.csv>
    (parameters + objective, last column = target: the format calibration_functions.surrogate_model reads)."""
    directory = cal_dir(model_dir); os.makedirs(directory, exist_ok=True)
    log_path, stop_file = os.path.join(directory, "calibration.log"), os.path.join(directory, STOP_FILE)
    fc = functions.append_log
    if os.path.exists(stop_file): os.remove(stop_file)
    new_log(log_path, "Calibration batch (Latin hypercube)")
    try:
        cf._set_state(processes, key, "Checking parameters ...", 0.0, "running")
        base = original_config(model_dir)
        params = cf._normalize_params(settings["params"])
        errors = validate_params(base, params.keys())
        if errors: raise ValueError("; ".join(errors))
        objective = settings.get("objective", "KGE")
        if objective not in METRICS: raise ValueError(f"Unknown objective '{objective}'.")
        obs, removed = qc_discharge(load_observations(settings["observed"]), exclude=settings.get("exclude"))
        fc(log_path, f"Observations: {len(obs)} values kept, {len(removed)} removed "
            f"({removed['reason'].value_counts().to_dict() if len(removed) else {}}).")
        removed.to_csv(os.path.join(directory, "observations_removed.csv"), index=False)
        gauge = settings["gauge"]
        cf._set_state(processes, key, "Preparing the forcing ...", 0.5)
        opts = run_options(model_dir, settings, log_path)
        fc(log_path, f"Run time step: {opts.get('step') or model_step(base)} s.")
        cf._set_state(processes, key, "Warm-up run ...", 1.0)
        state = run_warmup(model_dir, gauge, settings["warmup_start"], settings["calib_start"], user, log_path=log_path, opts=opts)
        samples = cf._generate_lhs_samples(params, int(settings.get("n_samples", 60)), int(settings.get("seed", 42)))
        samples.index.name = "id"; samples.to_csv(os.path.join(directory, "samples.csv"))
        _write_parameters(directory, params)
        runs_dir = os.path.join(directory, "runs")
        total, done, rows, lock = len(samples), 0, [], threading.Lock()
        processes[key].update({"total": total, "current": 0})

        def one(i, row):
            return i, row.to_dict(), run_and_evaluate(model_dir, os.path.join(runs_dir, str(i)), row.to_dict(),
                gauge, obs, settings["calib_start"], settings["calib_end"], user, f"wflow calibration {i}",
                state_in=state, freq=settings.get("freq", "D"), log_path=log_path, stop_file=stop_file, opts=opts)

        with ThreadPoolExecutor(max_workers=max(1, int(settings.get("parallel", 1)))) as pool:
            futures = [pool.submit(one, i, r) for i, r in samples.iterrows()]
            for fut in as_completed(futures):
                i, p, res = fut.result()
                with lock:
                    done += 1
                    rows.append({"id": i, **p, **{m: res.get(m) for m in METRICS}, "n": res.get("n"), "status": res["status"]})
                    fc(log_path, f"Run {i}: {res['status']} " + " ".join(
                        f"{m}={res[m]:.3f}" for m in METRICS if isinstance(res.get(m), float) and np.isfinite(res[m])))
                    processes[key].update({"current": done})
                    cf._set_state(processes, key, f"Run {done} of {total} finished.", 100.0 * done / total, history=False)
                    pd.DataFrame(rows).sort_values("id").to_csv(os.path.join(directory, RESULTS_FILE), index=False)
        df = pd.DataFrame(rows).sort_values("id")
        ok = df[(df["status"] == "ok") & np.isfinite(df[objective].astype(float))]
        summary = ok[list(params.keys())].copy()
        summary[objective] = [objective_value(r, objective) for r in ok.to_dict("records")]
        summary.to_csv(os.path.join(directory, SUMMARY_FILE), index=False)
        if os.path.exists(stop_file):
            cf._set_state(processes, key, f"Stopped: {len(ok)} of {total} runs usable.", status="stopped"); return
        if ok.empty: raise RuntimeError("No run produced usable results. See calibration.log.")
        best = ok.loc[ok[objective].astype(float).abs().idxmin() if objective == "PBIAS"
            else ok[objective].astype(float).idxmax()]
        processes[key]["best"] = {"id": int(best["id"]), "params": {p: float(best[p]) for p in params},
            **{m: float(best[m]) for m in METRICS}}
        cf._set_state(processes, key, f"Batch finished: {len(ok)} of {total} runs usable, best {objective} = "
            f"{float(best[objective]):.3f} (run {int(best['id'])}).", 100.0, "finished")
    except Exception as e:
        fc(log_path, f"[ERROR] {e}")
        cf._set_state(processes, key, f"Calibration failed: {e}", status="failed")


# 8. optimisation
def optimize_direct(processes: dict, key: str, model_dir: str, user: str, settings: dict, n_trials: int = 100,
    warm_start: int = 5) -> None:
    """TPE (Optuna) on Wflow itself: each trial is one Wflow run (affordable: minutes per run).
    The `warm_start` best runs of an earlier batch (results_all.csv) are enqueued first.
    Uses the warm state of run_calibration (calibration/warmup/outstates.nc)."""
    directory = cal_dir(model_dir)
    log_path, stop_file = os.path.join(directory, "optimization.log"), os.path.join(directory, STOP_FILE)
    state = os.path.join(directory, "warmup", "outstates.nc")
    fc = functions.append_log
    if os.path.exists(stop_file): os.remove(stop_file)
    new_log(log_path, "Optimisation: TPE on Wflow")
    try:
        if not os.path.isfile(state): raise FileNotFoundError("No warm state: run the calibration batch (or warm-up) first.")
        params = cf._normalize_params(settings["params"])
        errors = validate_params(original_config(model_dir), params.keys())
        if errors: raise ValueError("; ".join(errors))
        objective = settings.get("objective", "KGE")
        obs, _ = qc_discharge(load_observations(settings["observed"]), exclude=settings.get("exclude"))
        opts = run_options(model_dir, settings, log_path)
        if model_step(read_config(os.path.join(directory, "warmup"))) != (opts.get("step") or model_step(original_config(model_dir))):
            raise ValueError("The warm state was made with another run time step: run the calibration batch again.")
        study = optuna.create_study(direction=DIRECTION[objective], sampler=optuna.samplers.TPESampler(seed=42),
            study_name="wflow_calibration")
        res_path = os.path.join(directory, RESULTS_FILE)
        if warm_start and os.path.isfile(res_path):
            prev = pd.read_csv(res_path)
            prev = prev[(prev["status"] == "ok") & prev[objective].notna()]
            if objective == "PBIAS": prev = prev.assign(_k=prev[objective].abs()).sort_values("_k")
            else: prev = prev.sort_values(objective, ascending=False)
            for _, r in prev.head(warm_start).iterrows():
                p = {k: float(np.clip(r[k], *params[k]["bounds"])) for k in params if k in r}
                if len(p) == len(params): study.enqueue_trial(p)
        processes[key].update({"total": n_trials, "current": 0})
        def objective_fn(trial):
            if os.path.exists(stop_file): study.stop(); raise optuna.TrialPruned()
            p = {}
            for name, spec in params.items():
                lo, hi, log = cf._param_spec(spec)
                p[name] = trial.suggest_float(name, lo, hi, log=log)
            res = run_and_evaluate(model_dir, os.path.join(directory, "optuna_runs", str(trial.number)), p, gauge=settings["gauge"],
                obs=obs, start=settings["calib_start"], end=settings["calib_end"], user=user,
                label=f"wflow optimisation {trial.number}", state_in=state, freq=settings.get("freq", "D"),
                log_path=log_path, stop_file=stop_file, opts=opts)
            if res["status"] != "ok": raise optuna.TrialPruned()
            for m in METRICS: trial.set_user_attr(m, res[m])
            v = objective_value(res, objective)
            if not np.isfinite(v): raise optuna.TrialPruned()
            shutil.rmtree(os.path.join(directory, "optuna_runs", str(trial.number)), ignore_errors=True)   # keep disk small
            return v

        def callback(st, tr):
            processes[key]["current"] = tr.number + 1
            best = f", best={st.best_value:.4f}" if any(t.state.name == "COMPLETE" for t in st.trials) else ""
            fc(log_path, f"Trial {tr.number}: {tr.state.name} value={tr.value}{best}")
            cf._set_state(processes, key, f"Trial {tr.number + 1} of {n_trials}{best}.",
                100.0 * (tr.number + 1) / n_trials, history=False)

        study.optimize(objective_fn, n_trials=n_trials, callbacks=[callback])
        study.trials_dataframe().to_csv(os.path.join(directory, "optuna_direct.csv"), index=False)
        complete = [t for t in study.trials if t.state.name == "COMPLETE"]
        if not complete: raise RuntimeError("No trial completed.")
        processes[key]["best"] = {"params": study.best_params, **study.best_trial.user_attrs}
        with open(os.path.join(directory, "best_optimization.json"), "w", encoding="utf-8") as f:
            json.dump({"trial": study.best_trial.number, **processes[key]["best"]}, f, indent=2)
        if not os.path.exists(stop_file):           # the trial runs are deleted: run the best set again for the table
            cf._set_state(processes, key, "Running the best set again for the results table ...", 99.0, history=False)
            _verify_best(processes, key, model_dir, user, settings, dict(study.best_params), "TPE", log_path, stop_file)
        cf._set_state(processes, key, f"Optimisation finished: best {objective} = {study.best_value:.3f}.", 100.0,
            "stopped" if os.path.exists(stop_file) else "finished")
    except Exception as e:
        fc(log_path, f"[ERROR] {e}")
        cf._set_state(processes, key, f"Optimisation failed: {e}", status="failed")

def _verify_best(processes: dict, key: str, model_dir: str, user: str, settings: dict, params: dict, source: str,
    log_path: str, stop_file: str | None = None) -> tuple[dict, int]:
    """Runs Wflow once with the best set of an optimisation (warm state, calibration period) and adds it to
    results_all.csv (id 10000, 10001, ..., column 'source'): it then appears in 'Load Results' with its hydrograph,
    and as 'Best of last optimization' (best_optimization.json) for validation and comparison."""
    directory = cal_dir(model_dir)
    state = os.path.join(directory, "warmup", "outstates.nc")
    if not os.path.isfile(state): raise FileNotFoundError("No warm state: run the calibration batch first.")
    obs, _ = qc_discharge(load_observations(settings["observed"]), exclude=settings.get("exclude"))
    res_path = os.path.join(directory, RESULTS_FILE)
    df = pd.read_csv(res_path) if os.path.isfile(res_path) else pd.DataFrame(columns=["id"])
    run_id = max(10000, int(df["id"].max()) + 1 if len(df) else 10000)
    res = run_and_evaluate(model_dir, os.path.join(directory, "runs", str(run_id)), params, gauge=settings["gauge"],
        obs=obs, start=settings["calib_start"], end=settings["calib_end"], user=user,
        label=f"wflow check of the {source} best set (run {run_id})", state_in=state, freq=settings.get("freq", "D"),
        log_path=log_path, stop_file=stop_file, opts=run_options(model_dir, settings, log_path))
    row = {"id": run_id, **params, **{m: res.get(m) for m in METRICS}, "n": res.get("n"),
        "status": res["status"], "source": source}
    pd.concat([df, pd.DataFrame([row])], ignore_index=True).to_csv(res_path, index=False)
    if res["status"] == "ok":
        best = {"id": run_id, "source": source, "params": params, **{m: res.get(m) for m in METRICS}}
        processes[key]["best"] = best
        with open(os.path.join(directory, "best_optimization.json"), "w", encoding="utf-8") as f:
            json.dump(best, f, indent=2)
        functions.append_log(log_path, f"Wflow check of the {source} best set (run {run_id}): " +
            ", ".join(f"{m}={res[m]:.3f}" for m in METRICS if res.get(m) is not None and np.isfinite(res[m])))
    return res, run_id

def surrogate(processes: dict, key: str, model_dir: str) -> None:
    """GP surrogate on calibration_summary.csv (same code as the HYD calibration)."""
    directory = cal_dir(model_dir)
    df = pd.read_csv(os.path.join(directory, SUMMARY_FILE))
    cf.surrogate_model(processes, key, df, "gaussian-process", directory, os.path.join(directory, "surrogate.log"))

def optimize_surrogate(processes: dict, key: str, model_dir: str, user: str, settings: dict, n_trials: int = 2000) -> None:
    """TPE on the GP surrogate (calibration_functions.run_optuna), then one Wflow run with the best set
    (_verify_best): the surrogate only predicts the score, the real one is in the results table."""
    directory = cal_dir(model_dir); m = os.path.join(directory, "model")
    objective, log_path = settings.get("objective", "KGE"), os.path.join(directory, "surrogate.log")
    cf.run_optuna(processes, key, DIRECTION[objective], n_trials, os.path.join(directory, "parameters.json"),
        os.path.join(directory, "optuna_surrogate.csv"), os.path.join(directory, "importance.json"),
        os.path.join(m, "scaler_X.pkl"), os.path.join(m, "gpr_model.pkl"), log_path)
    info = processes.get(key) or {}
    if info.get("status") != "finished" or not info.get("best_params"): return
    try:
        cf._set_state(processes, key, "Checking the best surrogate set with Wflow ...", 95.0, "running")
        params = {k: float(v) for k, v in info["best_params"].items()}
        res, run_id = _verify_best(processes, key, model_dir, user, settings, params, "GP+TPE", log_path)
        if res["status"] != "ok": raise RuntimeError(f"the Wflow run of the best set ended with '{res['status']}'")
        cf._set_state(processes, key, f"Optimisation finished: {objective} = {res[objective]:.3f} with Wflow "
            f"for the best surrogate set (run {run_id} in the results).", 100.0, "finished")
    except Exception as e:
        functions.append_log(log_path, f"[ERROR] {e}")
        cf._set_state(processes, key, f"Surrogate optimisation done, but the Wflow check failed: {e}", status="failed")

# 9. before / after comparison
def _period_mask(index, start, end):
    m = np.ones(len(index), bool)
    if start: m &= index >= pd.Timestamp(start, tz="UTC")
    if end: m &= index <= pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    return m

def run_comparison(processes: dict, key: str, model_dir: str, user: str, settings: dict, params: dict,
    start: str, end: str, spinup_start: str | None = None, valid: tuple | None = None, source: str = "") -> None:
    """Runs the model before calibration (original TOML) and with `params` over the same period, in parallel,
    and writes calibration/comparison.json: observed, before and after series (settings['freq'] means) with
    KGE, NSE, logNSE, PBIAS for the calibration period, the validation period (`valid` = (start, end)) and
    start..end. A cold start from spinup_start (default: one year before start) is used for both runs."""
    directory = cal_dir(model_dir)
    log_path, stop_file = os.path.join(directory, "comparison.log"), os.path.join(directory, STOP_FILE)
    fc = functions.append_log
    if os.path.exists(stop_file): os.remove(stop_file)
    new_log(log_path, f"Before / after comparison ({source})")
    try:
        cf._set_state(processes, key, "Preparing the comparison ...", 0.0, "running")
        base = original_config(model_dir)
        errors = validate_params(base, params.keys())
        if errors: raise ValueError("; ".join(errors))
        gauge, freq = settings["gauge"], settings.get("freq", "D") or None
        obs, _ = qc_discharge(load_observations(settings["observed"]), exclude=settings.get("exclude"))
        spin = spinup_start or str((pd.Timestamp(start) - pd.DateOffset(years=1)).date())
        opts = run_options(model_dir, {**settings, "timestep": ""}, log_path)   # always at the model step
        runs = {"before": {}, "after": params}
        run_dirs = {k: os.path.join(directory, "comparison", k) for k in runs}

        def one(label):
            shutil.rmtree(run_dirs[label], ignore_errors=True); os.makedirs(run_dirs[label])
            toml = os.path.join(run_dirs[label], TOML_NAME)
            write_config(trial_config(base, model_dir, run_dirs[label], runs[label], gauge, spin, end, **opts), toml)
            return label, run_logged(toml, user, f"wflow comparison {label}", log_path, stop_file)

        done = 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            for fut in as_completed([pool.submit(one, k) for k in runs]):
                label, code = fut.result(); done += 1
                fc(log_path, f"Run '{label}' finished with exit code {code}.")
                if code == -1: cf._set_state(processes, key, "Comparison stopped.", status="stopped"); return
                if code != 0: raise RuntimeError(f"The '{label}' run failed (exit code {code}). See comparison.log.")
                cf._set_state(processes, key, f"{done} of 2 runs finished.", 50.0 * done, history=False)
        sims = {k: read_simulated(run_dirs[k]) for k in runs}
        freq = compare_freq(sims["after"], freq)
        periods = {"Calibration": (settings.get("calib_start"), settings.get("calib_end")),
            "Validation": tuple(valid) if valid and all(valid) else (None, None), "Whole period": (start, end)}
        metrics = {}
        for name, (p0, p1) in periods.items():
            if not p0 or not p1: continue
            metrics[name] = {"start": p0, "end": p1, **{k: evaluate(sims[k], obs, p0, p1, freq) for k in runs}}
        # series for plotting: start..end, compared at the same step as the metrics
        series = {"obs": obs, **sims}
        if freq: series = {k: v.resample(freq).mean() for k, v in series.items()}
        df = pd.concat({k: v for k, v in series.items()}, axis=1)
        df = df[_period_mask(df.index, start, end)]
        out = {"created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source,
            "params": params, "start": start, "end": end, "spinup_start": spin, "freq": freq or "",
            "periods": {k: v for k, v in periods.items() if v[0] and v[1]},
            "time": df.index.strftime("%Y-%m-%dT%H:%M:%SZ").tolist(),
            "obs": df["obs"].tolist(), "before": df["before"].tolist(), "after": df["after"].tolist(),
            "metrics": metrics}
        with open(os.path.join(directory, "comparison.json"), "w", encoding="utf-8") as f:
            f.write(pd.Series([out]).to_json(orient="values")[1:-1])            # pandas writes NaN as null
        whole = metrics.get("Whole period", {})
        msg = (f"Comparison finished: KGE {whole['before']['KGE']:.3f} -> {whole['after']['KGE']:.3f} (whole period)."
            if whole and np.isfinite(whole["before"]["KGE"]) and np.isfinite(whole["after"]["KGE"]) else "Comparison finished.")
        cf._set_state(processes, key, msg, 100.0, "finished")
    except Exception as e:
        fc(log_path, f"[ERROR] {e}")
        cf._set_state(processes, key, f"Comparison failed: {e}", status="failed")


# 10. save
def save_calibrated(model_dir: str, params: dict, metrics: dict | None = None, note: str = "") -> str:
    """Writes the calibrated values into wflow_sbm.toml (only the parameters: periods and outputs unchanged).
    The first call keeps the original as wflow_sbm.uncalibrated.toml; later calls start again from it,
    so factors are never applied twice."""
    toml = os.path.join(model_dir, TOML_NAME)
    original = os.path.join(model_dir, "wflow_sbm.uncalibrated.toml")
    if not os.path.isfile(original): shutil.copy2(toml, original)
    cfg = read_config(model_dir, os.path.basename(original))
    errors = validate_params(cfg, params.keys())
    if errors: raise ValueError("; ".join(errors))
    for name, v in params.items(): apply_param(cfg, name, v)
    write_config(cfg, toml)
    with open(os.path.join(cal_dir(model_dir), "calibrated.json"), "w", encoding="utf-8") as f:
        json.dump({"saved": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "params": params,
            "metrics": metrics or {}, "note": note}, f, indent=2)
    return toml

def run_model(processes: dict, key: str, model_dir: str, project_name: str, flow_name: str, user: str) -> None:
    """Step 9: runs the Wflow model itself with wflow_sbm.toml (no HydroMT rebuild), so the model results
    (run_default/, maps, dashboard) use the saved calibrated parameters. Log: calibration/model_run.log."""
    log_path = os.path.join(cal_dir(model_dir), "model_run.log")
    new_log(log_path, "Wflow model run with the saved calibrated parameters")
    try:
        cf._set_state(processes, key, "Running the Wflow model with the saved parameters ...", 10.0, "running")
        from services import flow_functions          # local import: avoids loading HydroMT with this module
        flow_functions.run_hydromt(project_name, flow_name, os.path.basename(model_dir), log_path, user=user)
        cf._set_state(processes, key, "Wflow model run finished: the model results use the calibrated parameters.",
            100.0, "finished")
    except Exception as e:
        cf._set_state(processes, key, f"Wflow model run failed: {e}", None, "failed")