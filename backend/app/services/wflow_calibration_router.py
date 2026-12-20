"""HTTP routes of the Wflow calibration (services/wflow_calibration.py). Register in main.py (protected_routers)."""
import os, json, threading
import pandas as pd
from fastapi import APIRouter, Request, Depends, UploadFile, File, Form
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from services import functions, cpu_slots, sim_state, flow_connection, wflow_calibration as wc

router, processes = APIRouter(), {}
sim_state.mirror(processes, "wflow_calibration")          # status visible to every uvicorn worker
SETTINGS = "settings.json"


def _model_dir(request: Request, body: dict, user: str, write: bool = True):
    project_name, _ = functions.project_definer(body.get("projectName"), user)
    if write and not functions.can_edit_project(request, body.get("projectName"), user):
        return None, project_name, JSONResponse({"status": "error", "message": "Read-only project: calibration is not allowed."})
    model_dir = flow_connection.wflow_dir(project_name, body.get("flowName"))
    if not os.path.isfile(os.path.join(model_dir, wc.TOML_NAME)):
        return None, project_name, JSONResponse({"status": "error", "message": "Wflow model not found. Run 'Run Flow Model' first."})
    os.makedirs(wc.cal_dir(model_dir), exist_ok=True)
    return model_dir, project_name, None

def _clean(obj):
    """JSON-safe (NaN -> None)."""
    return json.loads(pd.Series([obj]).to_json(orient="values"))[0]

def _start(name, target, *args, job):
    def run():
        with cpu_slots.job(*job): target(*args)
    threading.Thread(target=run, daemon=True, name=name).start()

def _busy(key: str):
    info = sim_state.lookup(processes, "wflow_calibration", key)
    return info if info and info.get("status") == "running" else None

def _read_settings(model_dir: str) -> dict:
    """calibration/settings.json, or {} (missing or unreadable). Never writes."""
    path = os.path.join(wc.cal_dir(model_dir), SETTINGS)
    if not os.path.isfile(path): return {}
    try:
        with open(path, encoding="utf-8") as f: return json.load(f)
    except (OSError, ValueError): return {}

def _settings(model_dir: str, body: dict) -> dict:
    """Settings sent by the client, saved next to the results (reused by optimisation / validation)."""
    path = os.path.join(wc.cal_dir(model_dir), SETTINGS)
    saved = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    s = {**saved, **(body.get("settings") or {})}
    s["observed"] = os.path.join(wc.cal_dir(model_dir), "observed.csv")
    with open(path, "w", encoding="utf-8") as f: json.dump(s, f, indent=2)
    return s


@router.post("/wflow_calib_parameters")
def wflow_calib_parameters(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Parameters available in [input.static|forcing|cyclic] of wflow_sbm.toml (for the parameter picker)."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        return JSONResponse({"content": wc.list_parameters(wc.original_config(model_dir))})
    except Exception as e: functions.error("/wflow_calib_parameters", e)

@router.post("/wflow_calib_obs_upload")
async def wflow_calib_obs_upload(request: Request, projectName: str = Form(...), flowName: str = Form(...),
    timeCol: str = Form("Time"), valueCol: str = Form(""), exclude: str = Form("[]"), file: UploadFile = File(...),
    user=Depends(functions.basic_auth)):
    """Observed discharge (CSV: time, discharge in m3/s). Stored as calibration/observed.csv (UTC).
    Returns the overview of wc.observation_summary (statistics + values not used, as periods)."""
    try:
        model_dir, _, err = _model_dir(request, {"projectName": projectName, "flowName": flowName}, user)
        if err: return err
        raw = await file.read()
        def _save():
            import io
            s = wc.load_observations(pd.read_csv(io.BytesIO(raw)), timeCol, valueCol or None)
            s.rename("Q_obs").rename_axis("Time").to_csv(os.path.join(wc.cal_dir(model_dir), "observed.csv"))
            return wc.observation_summary(model_dir, json.loads(exclude or "[]"))
        return JSONResponse({"status": "ok", "content": _clean(await run_in_threadpool(_save))})
    except Exception as e: functions.error("/wflow_calib_obs_upload", e)

@router.post("/wflow_calib_obs_info")
def wflow_calib_obs_info(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Overview of the observations already uploaded (shown again when the scenario is opened)."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        info = wc.observation_summary(model_dir, body.get("exclude") or None)
        return JSONResponse({"status": "ok", "content": _clean(info)} if info else {"status": "empty"})
    except Exception as e: functions.error("/wflow_calib_obs_info", e)

LOGS = {"batch": "calibration.log", "direct": "optimization.log", "surrogate": "surrogate.log",
    "compare": "comparison.log", "validation": "validation.log", "model": "model_run.log"}

@router.post("/wflow_calib_log")
def wflow_calib_log(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """New lines of the log of a calibration job since `offset` (bytes). offset < 0: only the last -offset bytes."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        name = LOGS.get(body.get("kind"), "calibration.log")
        path = os.path.join(wc.cal_dir(model_dir), name)
        if not os.path.isfile(path): return JSONResponse({"lines": [], "offset": 0, "file": name})
        size, offset = os.path.getsize(path), int(body.get("offset") or 0)
        tail = offset < 0
        offset = max(0, size + offset) if tail else (0 if offset > size else offset)   # smaller file = new job log
        with open(path, "rb") as f:
            f.seek(offset); data = f.read(); new_offset = f.tell()
        if tail and offset > 0 and b"\n" in data: data = data[data.index(b"\n") + 1:]
        return JSONResponse({"lines": data.decode("utf-8", errors="replace").splitlines(), "offset": new_offset, "file": name})
    except Exception as e: functions.error("/wflow_calib_log", e)

@router.post("/wflow_calib_gauge")
def wflow_calib_gauge(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Snaps the gauge (lat, lon, optional catchment area km2) to a river cell of the model.
    pickLat / pickLon: a river cell clicked on the map, taken instead of the automatic choice."""
    try:
        model_dir, _, err = _model_dir(request, body, user)
        if err: return err
        s = _settings(model_dir, {})
        g = wc.snap_gauge(model_dir, float(body["lat"]), float(body["lon"]),
            float(body["areaKm2"]) if body.get("areaKm2") else None, int(body.get("radius", 3)),
            obs_mean=wc.observed_mean(s), pick=(float(body["pickLat"]), float(body["pickLon"])) if body.get("pickLat") is not None else None)
        notes = []
        if g["area_error_pct"] is not None and abs(g["area_error_pct"]) > 10:
            notes.append(f"Model upstream area differs by {g['area_error_pct']} % from the gauge catchment: "
                "check the gauge position or the river network before calibrating.")
        if not g["observed_area_km2"] and g["several_rivers"]:
            notes.append("River cells with very different upstream areas lie near the gauge (e.g. a confluence). "
                "The nearest one was taken: check on the map that it is the gauged river, or enter the catchment area.")
        _settings(model_dir, {"settings": {"gauge": g}})
        return JSONResponse({"status": "ok", "content": g, "message": "\n\n".join(notes)})
    except Exception as e: functions.error("/wflow_calib_gauge", e)

@router.post("/wflow_calib_river_map")
def wflow_calib_river_map(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """River cells (lat, lon, upstream area) and extent of the model, plus the saved gauge, for the gauge map.
    Read only: settings.json is read, never written (also for read-only projects)."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        net = wc.river_network(model_dir, int(body.get("maxCells", 15000)))
        net["gauge"] = _read_settings(model_dir).get("gauge")
        return JSONResponse({"status": "ok", "content": _clean(net)})
    except Exception as e: functions.error("/wflow_calib_river_map", e)

@router.post("/wflow_calib_settings")
def wflow_calib_settings(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Saved calibration settings (calibration/settings.json) to fill the form again when the scenario is opened."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        s = _read_settings(model_dir); s.pop("observed", None)          # server path: not for the client
        return JSONResponse({"status": "ok", "content": _clean(s)} if s else {"status": "empty"})
    except Exception as e: functions.error("/wflow_calib_settings", e)

@router.post("/wflow_calib_start", dependencies=[Depends(functions.require_sim_slot)])
def wflow_calib_start(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Latin hypercube batch. body.settings: params, n_samples, parallel, warmup_start, calib_start, calib_end,
    objective, freq, exclude (gauge and observations from the previous steps)."""
    try:
        model_dir, project_name, err = _model_dir(request, body, user)
        if err: return err
        key = f"{project_name}:{body.get('flowName')}"
        if _busy(key): return JSONResponse({"status": "running", "message": "A Wflow calibration is already running."})
        s = _settings(model_dir, body)
        if "gauge" not in s: return JSONResponse({"status": "error", "message": "Set the gauge first."})
        if not os.path.isfile(s["observed"]): return JSONResponse({"status": "error", "message": "Upload observations first."})
        errors = wc.validate_params(wc.original_config(model_dir), [p[0] for p in s.get("params", [])])
        if errors: return JSONResponse({"status": "error", "message": "; ".join(errors)})
        processes[key] = {"status": "running", "progress": 0.0, "message": "Starting ...", "kind": "batch"}
        _start(f"wflow-cal-{key}", wc.run_calibration, processes, key, model_dir, user, s,
            job=(user, "wflow-calibration", key))
        return JSONResponse({"status": "running", "message": "Calibration started."})
    except Exception as e: functions.error("/wflow_calib_start", e)

@router.post("/wflow_calib_optimize", dependencies=[Depends(functions.require_sim_slot)])
def wflow_calib_optimize(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """mode 'direct': TPE on Wflow (nTrials runs); mode 'surrogate': GP on the batch, then TPE on the GP."""
    try:
        model_dir, project_name, err = _model_dir(request, body, user)
        if err: return err
        key = f"{project_name}:{body.get('flowName')}"
        if _busy(key): return JSONResponse({"status": "running", "message": "A Wflow calibration is already running."})
        s = _settings(model_dir, body)
        processes[key] = {"status": "running", "progress": 0.0, "message": "Starting ...", "kind": body.get("mode", "direct")}
        if body.get("mode") == "surrogate":
            def chain():
                wc.surrogate(processes, key, model_dir)
                if processes[key]["status"] == "finished":
                    processes[key]["status"] = "running"
                    wc.optimize_surrogate(processes, key, model_dir, user, s, int(body.get("nTrials", 2000)))
            _start(f"wflow-sur-{key}", chain, job=(user, "wflow-calibration", key))
        else:
            _start(f"wflow-opt-{key}", wc.optimize_direct, processes, key, model_dir, user, s,
                int(body.get("nTrials", 100)), int(body.get("warmStart", 5)), job=(user, "wflow-calibration", key))
        return JSONResponse({"status": "running", "message": "Optimisation started."})
    except Exception as e: functions.error("/wflow_calib_optimize", e)

@router.post("/wflow_calib_status")
def wflow_calib_status(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        project_name, _ = functions.project_definer(body.get("projectName"), user)
        info = sim_state.lookup(processes, "wflow_calibration", f"{project_name}:{body.get('flowName')}")
        return JSONResponse(_clean(info or {"status": "idle"}))
    except Exception as e: functions.error("/wflow_calib_status", e)

@router.post("/wflow_calib_stop")
def wflow_calib_stop(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Stops the running batch / optimisation: running Wflow processes are terminated, finished runs are kept."""
    try:
        model_dir, _, err = _model_dir(request, body, user)
        if err: return err
        open(os.path.join(wc.cal_dir(model_dir), wc.STOP_FILE), "w").close()
        return JSONResponse({"status": "ok", "message": "Stop requested."})
    except Exception as e: functions.error("/wflow_calib_stop", e)

@router.post("/wflow_calib_results")
def wflow_calib_results(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """All runs (parameters + KGE, NSE, logNSE, PBIAS) and, with 'run', the observed and simulated hydrograph."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        d = wc.cal_dir(model_dir); path = os.path.join(d, wc.RESULTS_FILE)
        out = {"runs": pd.read_csv(path).to_dict("records") if os.path.isfile(path) else []}
        run = body.get("run")
        if run is not None:
            sim = wc.read_simulated(os.path.join(d, "runs", str(int(run))))
            obs = wc.load_observations(os.path.join(d, "observed.csv"))
            freq = (body.get("freq") or "D") or None
            if freq: sim, obs = sim.resample(freq).mean(), obs.resample(freq).mean()
            df = pd.concat([sim, obs], axis=1, join="outer").loc[sim.index.min():sim.index.max()]
            out["hydrograph"] = {"time": df.index.strftime("%Y-%m-%dT%H:%M:%SZ").tolist(),
                "sim": df["Q_sim"].tolist(), "obs": df["Q_obs"].tolist()}
        return JSONResponse(_clean(out))
    except Exception as e: functions.error("/wflow_calib_results", e)

@router.post("/wflow_calib_validate", dependencies=[Depends(functions.require_sim_slot)])
async def wflow_calib_validate(request: Request, user=Depends(functions.basic_auth)):
    """Cold start from spinupStart, metrics on validStart..validEnd for body.params (default: best of the batch)."""
    try:
        body = await request.json()
        model_dir, project_name, err = _model_dir(request, body, user)
        if err: return err
        s = _settings(model_dir, {})
        params = body.get("params") or (processes.get(f"{project_name}:{body.get('flowName')}", {}).get("best") or {}).get("params")
        if not params: return JSONResponse({"status": "error", "message": "No parameter set to validate."})
        obs, _ = wc.qc_discharge(wc.load_observations(s["observed"]), exclude=s.get("exclude"))
        def run():
            with cpu_slots.job(user, "wflow-validation", project_name):
                log = os.path.join(wc.cal_dir(model_dir), "validation.log")
                return wc.run_and_evaluate(model_dir, os.path.join(wc.cal_dir(model_dir), "validation"), params, s["gauge"], obs,
                    body["validStart"], body["validEnd"], user, "wflow validation", spinup_start=body.get("spinupStart"),
                    freq=s.get("freq", "D"), log_path=log, opts=wc.run_options(model_dir, s, log))
        return JSONResponse(_clean(await run_in_threadpool(run)))
    except Exception as e: functions.error("/wflow_calib_validate", e)

@router.post("/wflow_calib_save")
def wflow_calib_save(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Writes the chosen parameter set into wflow_sbm.toml (original kept as wflow_sbm.uncalibrated.toml)."""
    try:
        model_dir, _, err = _model_dir(request, body, user)
        if err: return err
        params = {k: float(v) for k, v in (body.get("params") or {}).items()}
        if not params: return JSONResponse({"status": "error", "message": "No parameters to save."})
        wc.save_calibrated(model_dir, params, body.get("metrics"), body.get("note", ""))
        return JSONResponse({"status": "ok", "message": "Calibrated parameters saved in wflow_sbm.toml.\n"
            "Use 'Run Calibrated Model' to update the model results ('Run Wflow Model' in 'Model Execution' "
            "rebuilds the model with HydroMT and starts again from uncalibrated parameters)."})
    except Exception as e: functions.error("/wflow_calib_save", e)

@router.post("/wflow_calib_run_model", dependencies=[Depends(functions.require_sim_slot)])
def wflow_calib_run_model(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Step 9: runs the Wflow model with the saved calibrated parameters (background, no rebuild).
    After a rebuild (no wflow_sbm.uncalibrated.toml yet) the saved set (calibrated.json) is written again first."""
    try:
        model_dir, project_name, err = _model_dir(request, body, user)
        if err: return err
        key = f"{project_name}:{body.get('flowName')}"
        if _busy(key): return JSONResponse({"status": "running", "message": "A Wflow calibration is already running."})
        saved = os.path.join(wc.cal_dir(model_dir), "calibrated.json")
        if not os.path.isfile(os.path.join(model_dir, wc.ORIGINAL_NAME)):
            if not os.path.isfile(saved):
                return JSONResponse({"status": "error", "message": "No calibrated parameters saved yet. "
                    "Select a run and use 'Save Calibrated Parameters' first."})
            s = json.load(open(saved, encoding="utf-8"))
            wc.save_calibrated(model_dir, s.get("params") or {}, s.get("metrics"),
                (s.get("note") or "") + " (written again after the model was rebuilt)")
        best = (processes.get(key) or {}).get("best")
        processes[key] = {"status": "running", "progress": 0.0, "message": "Starting ...", "kind": "model"}
        if best: processes[key]["best"] = best
        _start(f"wflow-model-{key}", wc.run_model, processes, key, model_dir, project_name, body.get("flowName"), user,
            job=(user, "wflow", key))
        return JSONResponse({"status": "running", "message": "Wflow model run started."})
    except Exception as e: functions.error("/wflow_calib_run_model", e)

def _param_set(model_dir: str, key: str, body: dict) -> tuple[dict | None, str]:
    """Parameter set to compare: body.params (a selected run), or source 'saved' (calibrated.json),
    or source 'optimization' (best of the last optimisation)."""
    d, source = wc.cal_dir(model_dir), body.get("source", "selected")
    if source == "saved":
        path = os.path.join(d, "calibrated.json")
        return ((json.load(open(path, encoding="utf-8")).get("params") if os.path.isfile(path) else None), "saved calibration")
    if source == "optimization":
        best = (processes.get(key) or {}).get("best") or {}
        path = os.path.join(d, "best_optimization.json")
        if not best.get("params") and os.path.isfile(path): best = json.load(open(path, encoding="utf-8"))
        return best.get("params"), "best of the last optimization"
    params = body.get("params")
    return ({k: float(v) for k, v in params.items()} if params else None), body.get("label") or "selected run"

@router.post("/wflow_calib_compare", dependencies=[Depends(functions.require_sim_slot)])
def wflow_calib_compare(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Runs the model before calibration and with the chosen set over start..end (two Wflow runs, background);
    the result is read with /wflow_calib_compare_load when the status is 'finished'."""
    try:
        model_dir, project_name, err = _model_dir(request, body, user)
        if err: return err
        key = f"{project_name}:{body.get('flowName')}"
        if _busy(key): return JSONResponse({"status": "running", "message": "A Wflow calibration is already running."})
        s = _settings(model_dir, {})
        if "gauge" not in s or not os.path.isfile(s["observed"]):
            return JSONResponse({"status": "error", "message": "Set the observations and the gauge first."})
        params, source = _param_set(model_dir, key, body)
        if not params: return JSONResponse({"status": "error", "message": "No parameter set found for this choice."})
        if not body.get("start") or not body.get("end"):
            return JSONResponse({"status": "error", "message": "Set the comparison period."})
        valid = (body.get("validStart"), body.get("validEnd"))
        best = (processes.get(key) or {}).get("best")
        processes[key] = {"status": "running", "progress": 0.0, "message": "Starting ...", "kind": "compare"}
        if best: processes[key]["best"] = best                  # keep the best set of an earlier optimisation
        _start(f"wflow-cmp-{key}", wc.run_comparison, processes, key, model_dir, user, s, params,
            body["start"], body["end"], body.get("spinupStart"), valid, source, job=(user, "wflow-comparison", key))
        return JSONResponse({"status": "running", "message": "Comparison started."})
    except Exception as e: functions.error("/wflow_calib_compare", e)

@router.post("/wflow_calib_compare_load")
def wflow_calib_compare_load(request: Request, body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    """Last comparison (calibration/comparison.json)."""
    try:
        model_dir, _, err = _model_dir(request, body, user, write=False)
        if err: return err
        path = os.path.join(wc.cal_dir(model_dir), "comparison.json")
        if not os.path.isfile(path): return JSONResponse({"status": "error", "message": "No comparison yet."})
        with open(path, encoding="utf-8") as f: return JSONResponse({"status": "ok", "content": json.load(f)})
    except Exception as e: functions.error("/wflow_calib_compare_load", e)