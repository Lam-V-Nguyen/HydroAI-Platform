import os, re, subprocess, threading, asyncio, traceback, json, shutil, glob, time
from fastapi import APIRouter, Request, Depends, Query
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from config import PROJECT_ROOT, DELFT_PATH, HYD_THREADS, WAQ_THREADS
from services import functions, wq_functions, calibration_functions, constants, grid_functions, cpu_slots, sim_state
import xarray as xr
from datetime import datetime, timezone, timedelta

router, processes = APIRouter(), {}
sim_state.mirror(processes, "sim")          # status visible to every uvicorn worker

# ---------------------------------------------------------------------------
# D-Flow FM diagnostics (.dia). D-Flow FM writes every message to <mdu>.dia, but stdout through a pipe is
# block-buffered, so an error may never reach stdout while the run is alive -> the frontend saw nothing.
# ---------------------------------------------------------------------------
def find_dia(input_dir: str, since: float):
    """Newest .dia file written by this run (input folder or its DFM_OUTPUT* folder)."""
    files = glob.glob(os.path.join(input_dir, "*.dia")) + glob.glob(os.path.join(input_dir, "DFM_OUTPUT*", "*.dia"))
    files = [f for f in files if os.path.isfile(f) and os.path.getmtime(f) >= since - 2]
    return max(files, key=os.path.getmtime) if files else None

def read_dia(path):
    """{'errors': [...], 'warnings': [...]} of the current run (lines after 'Until here copy of previous ...')."""
    out = {"errors": [], "warnings": []}
    if not path: return out
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f: lines = f.read().splitlines()
    except OSError: return out
    for i, line in enumerate(lines):
        if "Until here copy of previous diagnostic file" in line: lines = lines[i + 1:]; break
    for line in lines:
        m = constants.DIA_LINE_RE.match(line.strip())
        if m: out["errors" if m.group(1).upper() == "ERROR" else "warnings"].append(" ".join(m.group(2).split()))
    return out

def is_waq_error(line: str) -> bool:
    """True for a real DELWAQ error line (not an informational line that contains the word 'error')."""
    return bool(constants.WAQ_ERROR_RE.search(line)) and not constants.WAQ_NOT_ERROR_RE.search(line)

def read_waq_reports(output_folder: str, stem: str, since: float, limit: int = 15):
    """ERROR lines from the DELWAQ report files (.lsp = delwaq1 input check, .lst/.mon = delwaq2 run)."""
    errors = []
    for ext in (".lsp", ".lst", ".mon"):
        p = os.path.join(output_folder, stem + ext)
        if not os.path.isfile(p) or os.path.getmtime(p) < since - 2: continue
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    t = " ".join(line.split())
                    # skip counters ("Number of ERRORS during input : 0") and notes ("Closure error correction enabled")
                    if t and is_waq_error(t):
                        errors.append(f"{os.path.basename(p)}: {t}")
        except OSError: continue
    return list(dict.fromkeys(errors))[:limit]

def waq_failure_message(errors, returncode, tail, reason=""):
    msg = "WAQ simulation failed." + (f" {reason}" if reason else "")
    if errors: msg += "\nDELWAQ error(s):\n" + "\n".join(f"- {e}" for e in errors)
    hints = list(dict.fromkeys(h for e in errors for k, h in constants.WAQ_ERROR_HINTS.items() if k in e.lower()))
    if hints: msg += "\n\nHow to fix:\n" + "\n".join(f"- {h}" for h in hints)
    if not errors:
        msg += f"\nDELWAQ stopped (exit code {returncode}) without an error message."
        if tail: msg += "\nLast output:\n" + "\n".join(tail)
    return msg

def failure_message(errors, returncode, tail):
    if errors:
        msg = "HYD simulation failed. D-Flow FM error(s):\n" + "\n".join(f"- {e}" for e in errors)
        hints = list(dict.fromkeys(h for e in errors for k, h in constants.ERROR_HINTS.items() if k in e.lower()))
        if hints: msg += "\n\nHow to fix:\n" + "\n".join(f"- {h}" for h in hints)
        return msg
    msg = f"HYD simulation failed: D-Flow FM stopped (exit code {returncode}) without an error message."
    if tail: msg += "\nLast output:\n" + "\n".join(tail)
    return msg

@router.post("/check_folder")
async def check_folder(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    folder, key = body.get('folder'), body.get('key')
    if key == "hyd": path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, folder))
    elif key == "waq":
        waq_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "output", "WAQ"))
        if not os.path.exists(waq_dir): return JSONResponse({"status": 'error'})
        files = [f for f in os.listdir(waq_dir) if f.split('.')[0] == folder]
        if len(files) == 0: return JSONResponse({"status": 'error'})
        path = os.path.normpath(os.path.join(waq_dir, files[0]))
    else: path = None
    if path is None: return JSONResponse({"status": 'error'})
    status = 'ok' if os.path.exists(path) else 'error'
    return JSONResponse({"status": status})

# Check if simulation is running
@router.post("/check_sim_status_hyd")
async def check_sim_status_hyd(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    process_key = f"{project_name}:sim_hyd"
    info = sim_state.lookup(processes, "sim", process_key)
    if not info: 
        return JSONResponse({"status": "not_started", "progress": 0, "message": 'No simulation running'})
    status = info.get("status")
    if status in ("finished", "failed", "error", "stopped"):sim_state.consume(processes, "sim", process_key, info)
    if status == "stopped":
        return JSONResponse({"status": "stopped", "progress": info.get("progress", 0),
            "message": info.get("message") or 'Simulation stopped by the user.'})
    if info.get("stop_requested"):               # killing D-Flow FM, final status follows
        return JSONResponse({"status": "running", "progress": info.get("progress", 0), "message": 'Stopping the simulation...'})
    if status == "finished":
        return JSONResponse({"status": "finished", "progress": 100,
            "message": info.get("message") or 'Simulation completed'})
    if status in ("failed", "error"):           # "error" used to fall through and show "completed: 0%"
        return JSONResponse({"status": "failed", "progress": info.get("progress", 0),
            "message": info.get("message") or 'Simulation failed', "errors": info.get("errors", []), "error_code": info.get("error_code")})
    if status == "reorganizing":
        return JSONResponse({"status": "reorganizing", "progress": 100, "message": 'Reorganizing outputs. Please wait...'})
    if info.get("errors"):                       # error found, D-Flow FM is being stopped
        return JSONResponse({"status": "running", "progress": info.get("progress", 0), "message": info["message"]})
    if not info.get("started_progress"):         # no progress line yet: still initialising
        return JSONResponse({"status": "running", "progress": 0, "message": info.get("message") or 'Preparing data for simulation...'})
    complete = f'HYD simulation completed: {info["progress"]}% [Time used: {info["time_used"]} → Time left: {info["time_left"]}]'
    return JSONResponse({"status": status, "progress": info["progress"], "message": complete})

def check_grid_depth(input_dir: str, mdu_path: str) -> str | None:
    """Error message when the grid (NetFile in the MDU) is missing or its nodes have no interpolated depth; None if OK."""
    with open(mdu_path, 'r', encoding='utf-8', errors='ignore') as f:
        net_file = calibration_functions.get_values_from_mdu(f.readlines(), 'NetFile')
    net_file = (net_file or '').split('#', 1)[0].strip()
    net_path = os.path.normpath(os.path.join(input_dir, net_file)) if net_file else ''
    if not net_file or not os.path.isfile(net_path):
        return f"Grid file '{net_file}' (NetFile in the MDU) not found. Please upload a grid for this scenario."
    try: depth = grid_functions.check_node_depth(net_path)
    except grid_functions.GridError as e: return f"Invalid grid file '{net_file}': {e}"
    if depth["has_depth"]: return None
    return f"The grid '{net_file}' has no interpolated depth.\n{depth['message']}\n\n{constants.DEPTH_MISSING_HINT}"

# Time coverage of the input files: D-Flow FM stops (often near the end of a run) when a time series does not
# cover the whole period TStart -> TStop, so this is checked before the run starts
_BC_UNIT = re.compile(r'^\s*(seconds|minutes|hours|days)\s+since\s+(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?))?', re.I)
_UNIT_SEC = {'seconds': 1, 'minutes': 60, 'hours': 3600, 'days': 86400}

def _tim_period(path: str, ref: datetime) -> tuple[datetime, datetime] | None:
    """First / last time of a .tim file (first column = minutes since RefDate)."""
    times = []
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            parts = line.split('#', 1)[0].split()
            if not parts: continue
            try: times.append(float(parts[0]))
            except ValueError: continue
    if not times: return None
    return ref + timedelta(minutes=min(times)), ref + timedelta(minutes=max(times))

def _bc_periods(path: str) -> dict:
    """{forcing name: (first, last)} of a .bc file; times use the 'Unit = <unit> since <date>' of each block."""
    out, name, origin, scale, times = {}, None, None, 1, []
    def close():
        if name is not None and origin is not None and times:
            out[name] = (origin + timedelta(seconds=min(times) * scale), origin + timedelta(seconds=max(times) * scale))
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for raw in f:
            line = raw.split('#', 1)[0].strip()
            if not line: continue
            if line.lower().startswith('[forcing]'):
                close(); name, origin, scale, times = None, None, 1, []
            elif '=' in line:
                key, value = [p.strip() for p in line.split('=', 1)]
                if key.lower() == 'name': name = value
                elif key.lower() == 'unit' and (m := _BC_UNIT.match(value)):
                    scale = _UNIT_SEC[m.group(1).lower()]
                    origin = datetime.fromisoformat(f"{m.group(2)} {m.group(3) or '00:00:00'}").replace(tzinfo=timezone.utc)
            else:
                try: times.append(float(line.split()[0]))
                except ValueError: pass
    close()
    return out

def check_input_periods(input_dir: str, mdu_path: str, time_zone: str | None = None) -> str | None:
    """Error message when a source, meteo, wind or boundary time series does not cover TStart -> TStop; None if OK."""
    with open(mdu_path, 'r', encoding='utf-8', errors='ignore') as f: mdu = f.readlines()
    t = calibration_functions.mdu_time_info(mdu)
    start, stop, ref = t['start'], t['stop'], t['ref']
    def fmt(d: datetime) -> str:
        if time_zone:
            try: return functions.utc_to_local(d, time_zone)
            except Exception: pass
        return f"{d:%Y-%m-%d %H:%M:%S} UTC"
    series = []                    # (label, file, period or None)
    ext_old = (calibration_functions.get_values_from_mdu(mdu, 'ExtForceFile') or '').split('#', 1)[0].strip()
    ext_path = os.path.join(input_dir, ext_old) if ext_old else ''
    if ext_path and os.path.isfile(ext_path):
        with open(ext_path, 'r', encoding='utf-8', errors='ignore') as f: blocks = re.split(r'\n\s*\n', f.read())
        for block in blocks:
            q = re.search(r'QUANTITY\s*=\s*(\S+)', block, re.I); fn = re.search(r'FILENAME\s*=\s*(\S+)', block, re.I)
            if not q or not fn: continue
            quantity, file_name = q.group(1), fn.group(1)
            if quantity.lower().endswith('_sorsin'):
                label, tim = f"Source '{os.path.splitext(file_name)[0]}'", os.path.splitext(file_name)[0] + '.tim'
            elif file_name.lower().endswith('.tim'):
                label = {'windxy': 'Wind', 'humidity_airtemperature_cloudiness': 'Meteo'}.get(quantity, quantity)
                tim = file_name
            else: continue
            tim_path = os.path.join(input_dir, tim)
            series.append((label, tim, _tim_period(tim_path, ref) if os.path.isfile(tim_path) else 'missing'))
    ext_new = (calibration_functions.get_values_from_mdu(mdu, 'ExtForceFileNew') or '').split('#', 1)[0].strip()
    ext_new_path = os.path.join(input_dir, ext_new) if ext_new else ''
    if ext_new_path and os.path.isfile(ext_new_path):
        with open(ext_new_path, 'r', encoding='utf-8', errors='ignore') as f: content = f.read()
        for bc in dict.fromkeys(m.strip() for m in re.findall(r'forcingFile\s*=\s*(\S+)', content, re.I)):
            bc_path = os.path.join(input_dir, bc)
            if not os.path.isfile(bc_path): series.append((f"Boundary '{bc}'", bc, 'missing')); continue
            for name, period in _bc_periods(bc_path).items():
                series.append((f"Boundary '{name}'", bc, period))
    problems = []
    for label, file_name, period in series:
        if period == 'missing': problems.append(f"- {label}: file '{file_name}' not found."); continue
        if period is None: problems.append(f"- {label} ({file_name}): no data."); continue
        first, last = period
        gaps = []
        if first > start: gaps.append(f"starts {fmt(first)}, after the simulation start")
        if last < stop: gaps.append(f"ends {fmt(last)}, before the simulation end")
        if gaps: problems.append(f"- {label} ({file_name}): " + " and ".join(gaps) + f" (data: {fmt(first)} -> {fmt(last)}).")
    if not problems: return None
    return (f"The input data do not cover the simulation period {fmt(start)} -> {fmt(stop)}:\n" + "\n".join(problems) +
        "\n\nExtend the data or shorten the simulation period (Start/Stop date), then save the scenario again.")

# Start a hydrodynamic simulation
@router.post("/start_sim_hyd", dependencies=[Depends(functions.require_sim_slot)])
async def start_sim_hyd(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    redis, process_key = request.app.state.redis, f"{project_name}:sim_hyd"
    lock = redis.lock(process_key, timeout=1000, blocking_timeout=10)
    async with lock:
        # Check if simulation already running
        info = sim_state.lookup(processes, "sim", process_key)
        if info and info.get("status") == "running":
            complete = f'HYD simulation completed: {info["progress"]}% [Time used: {info["time_used"]} → Time left: {info["time_left"]}]'
            return JSONResponse({"status": "running", "progress": info["progress"], "message": complete})
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        mdu_path = os.path.normpath(os.path.join(path, "FlowFM.mdu"))
        # dflowfm-cli.exe called directly with HYD_THREADS OpenMP threads (run_dflowfm.bat needs 'wmic', which is
        # missing on recent Windows, and then uses all cores / OMP_NUM_THREADS=-2)
        threads = max(1, min(HYD_THREADS, cpu_slots.budget()))
        command, env = calibration_functions._solver_command(mdu_path, threads)
        # Check if file exists
        if not os.path.exists(mdu_path): 
            return JSONResponse({"status": "error", "progress": 0.0, "message": "MDU file not found."})
        if command is None: 
            return JSONResponse({"status": "error", "progress": 0.0, "message": "Executable file not found."})
        # Check that the grid nodes have interpolated depths
        depth_error = await run_in_threadpool(check_grid_depth, path, mdu_path)
        if not depth_error is None: return JSONResponse({"status": "error", "error_code": "depth", "progress": 0.0, "message": depth_error})
        # Check that sources, meteo, wind and boundaries cover the whole simulation period
        period_error = await run_in_threadpool(check_input_periods, path, mdu_path, body.get('timeZone'))
        if period_error: return JSONResponse({"status": "error", "error_code": "time_range", "progress": 0.0, "message": period_error})
        # Remove old log
        log_dir = os.path.join(PROJECT_ROOT, project_name, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.normpath(os.path.join(log_dir, "log_hyd.txt"))
        if os.path.exists(log_path): os.remove(log_path)
        percent_re = re.compile(r'(?P<percent>\d{1,3}(?:\.\d+)?)\s*%')
        time_re = re.compile(r'(?P<tt>\d+d\s+\d{1,2}:\d{2}:\d{2})')
        # Modify output structure
        with open(mdu_path, 'r', encoding='utf-8', errors='ignore') as f:
            mdu_base = f.readlines()
        max_length = min(len(line.split('=', 1)[1].split('#', 1)[0]) for line in mdu_base if '=' in line)
        mdu_base = calibration_functions.modify_mdu_key(mdu_base, 'OutputDir', 'DFM_OUTPUT', max_length)
        value = calibration_functions.get_values_from_mdu(mdu_base, 'WaqOutputDir')
        if value is None or value == '': value = 'DFM_DELWAQ'
        mdu_base =calibration_functions.modify_mdu_key(mdu_base, 'WaqOutputDir', value, max_length)
        with open(mdu_path, 'w', encoding='utf-8') as f:
            f.writelines(mdu_base)
        # Run the process: queued until the server-wide core pool (cpu_slots) has `threads` free cores
        processes[process_key] = {"process": None, "progress": 0.0, "status": "running",
            "message": 'Waiting for free CPU cores...', "time_used": "N/A", "time_left": "N/A",
            "errors": [], "started_progress": False}
        def launch():           # one job of the user while waiting + running
            with cpu_slots.job(user, "hyd", project_name): _launch()
        def _launch():
            def on_wait(msg):
                info = processes.get(process_key)
                if info is not None: info["message"] = msg
            try:
                lease = cpu_slots.acquire(user, threads, "hyd", project_name,
                    cancelled=lambda: process_key not in processes, on_wait=on_wait)
            except Exception as e:
                info = processes.get(process_key)
                if info is not None: info.update(status="error", message=f"Cannot reserve CPU cores: {e}")
                return
            if lease is None: return
            started = time.time()
            try:
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    encoding="utf-8", errors="replace", bufsize=1, cwd=path, env=env, **cpu_slots.popen_kwargs())
            except OSError as e:
                lease.release()
                info = processes.get(process_key)
                if info is not None: info.update(status="error", message=f"Cannot start D-Flow FM: {e}")
                return
            cpu_slots.solver_priority(process.pid); lease.attach(process.pid)
            info = processes.get(process_key)
            if info is None:
                functions.kill_process(process); lease.release(); return
            info.update(process=process, message='Preparing data for simulation...')
            functions.append_log(log_path, f"[INFO] D-Flow FM started with {threads} threads (OMP_NUM_THREADS).")
            tail = []
            def add_error(text):
                info = processes.get(process_key)
                if not info or not text or text in info["errors"]: return
                info["errors"].append(text)
                info["message"] = f"D-Flow FM error: {text} - stopping the simulation ..."
                functions.append_log(log_path, f"[ERROR] {text}")
            # Watch the .dia file: errors appear there even when stdout is still buffered
            def watch_dia():
                error_seen_at = None
                while process.poll() is None:
                    time.sleep(2)
                    info = processes.get(process_key)
                    if not info: return
                    for e in read_dia(find_dia(path, started))["errors"]: add_error(e)
                    if info["errors"] and error_seen_at is None: error_seen_at = time.time()
                    if error_seen_at and time.time() - error_seen_at > constants.ERROR_GRACE_SECONDS and process.poll() is None:
                        res = functions.kill_process(process)            # D-Flow FM did not stop by itself
                        functions.append_log(log_path, res["message"])
                        return
            # Stream logs
            def stream_logs():
                try:
                    stdout = process.stdout
                    if stdout is None: raise RuntimeError("stdout is not available; did you pass stdout=PIPE?")
                    for line in stdout:
                        proc_info = processes.get(process_key)
                        if not proc_info: return
                        line = line.strip()
                        if not line: continue
                        functions.append_log(log_path, line)
                        tail.append(line); del tail[:-15]
                        # Catch error messages ("** ERROR : ..." or Fortran runtime errors). Do not kill here:
                        # D-Flow FM normally stops by itself and may print more errors; watch_dia() kills it if not.
                        m = constants.STDOUT_ERROR_RE.search(line)
                        if m:
                            add_error(" ".join((m.group(1) or m.group(2)).split())); continue
                        # Check for progress
                        match_pct = percent_re.search(line)
                        if match_pct:
                            processes[process_key]["progress"] = float(match_pct.group("percent"))
                            processes[process_key]["started_progress"] = True
                        # Extract run time
                        times = time_re.findall(line)
                        if len(times) >= 4:
                            processes[process_key]["time_used"] = times[2]
                            processes[process_key]["time_left"] = times[3]
                        elif len(times) == 3:
                            processes[process_key]["time_used"] = times[1]
                            processes[process_key]["time_left"] = times[2]
                except Exception as e:
                    proc_info = processes.get(process_key)
                    if proc_info:
                        processes[process_key]["status"] = "failed"
                        processes[process_key]["message"] = f"Internal error: {e}"
                    functions.append_log(log_path, f"[INTERNAL ERROR] {e}")
                finally:
                    returncode = process.wait(); lease.release()
                    proc_info = processes.get(process_key)
                    if not proc_info: return
                    # Final check of the .dia file (also catches errors that never reached stdout)
                    dia = read_dia(find_dia(path, started))
                    for e in dia["errors"]: add_error(e)
                    for w in dia["warnings"]: functions.append_log(log_path, f"[WARNING] {w}")
                    if proc_info.get("stop_requested"):          # stopped by the user: no post-processing
                        proc_info["message"] = f"Simulation stopped by the user at {proc_info.get('progress', 0):g}%."
                        functions.append_log(log_path, f"[STOPPED] {proc_info['message']}")
                        proc_info["status"] = "stopped"
                        return
                    errors = proc_info["errors"]
                    no_progress = not proc_info.get("started_progress")
                    if errors or proc_info["status"] in ("failed", "error") or (returncode != 0 and no_progress):
                        if errors or proc_info["status"] not in ("failed", "error"):
                            proc_info["message"] = failure_message(errors, returncode, tail)
                        if any("small flow links" in e.lower() for e in errors):
                            proc_info["error_code"] = "small_flow_links"   # frontend offers to repair the grid
                        functions.append_log(log_path, proc_info["message"])
                        proc_info["status"] = "failed"
                        return
                    processes[process_key]["status"] = "reorganizing"
                    processes[process_key]["message"] = "Reorganizing outputs. Please wait..."
                    processes[process_key]["progress"] = 100.0
                    try:
                        post_result = functions.postProcess(path)
                        if post_result["status"] != "ok":
                            processes[process_key]["status"] = "error"
                            processes[process_key]["message"] = post_result["message"]
                        else:
                            processes[process_key]["status"] = "finished"
                            processes[process_key]["message"] = "Simulation completed."
                        functions.append_log(log_path, processes[process_key]["message"])
                    except Exception as e:
                        processes[process_key]["status"] = "failed"
                        processes[process_key]["message"] = f"Simulation failed: {e}."
                        functions.append_log(log_path, processes[process_key]["message"])
            threading.Thread(target=watch_dia, daemon=True).start()
            stream_logs()                     # in the launch thread: the job ends when the solver has finished
        threading.Thread(target=launch, daemon=True).start()
    return JSONResponse({"status": "ok", "message": f"Simulation {project_name} started."})

# Stop a running hydrodynamic simulation (requested by the user)
@router.post("/stop_sim_hyd")
async def stop_sim_hyd(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    process_key = f"{project_name}:sim_hyd"
    info = processes.get(process_key)
    if not info or info.get("status") != "running":
        remote = sim_state.lookup(processes, "sim", process_key)
        if remote and remote.get("_remote") and remote.get("status") == "running":
            return JSONResponse({"status": "error", "message": "The simulation runs in another server worker and cannot be stopped from here."})
        if info and info.get("status") == "reorganizing":
            return JSONResponse({"status": "error", "message": "The simulation has finished; outputs are being reorganized and cannot be stopped."})
        return JSONResponse({"status": "error", "message": "No HYD simulation is running for this scenario."})
    process = info.get("process")
    if process is None:                     # still waiting for free CPU cores: cancel the queued run
        processes.pop(process_key, None)
        return JSONResponse({"status": "stopped", "message": "Queued simulation cancelled."})
    info["stop_requested"] = True; info["message"] = "Stopping the simulation..."
    res = await run_in_threadpool(functions.kill_process, process)   # stream_logs() then sets status 'stopped'
    if res.get("status") == "error":
        info["stop_requested"] = False
        return JSONResponse({"status": "error", "message": f"Could not stop D-Flow FM: {res.get('message')}"})
    return JSONResponse({"status": "stopping", "message": "Stop requested - D-Flow FM is being stopped."})

# Repair the grid of a scenario after "small flow links discarded"
@router.post("/fix_hyd_grid")
async def fix_hyd_grid(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        info = sim_state.lookup(processes, "sim", f"{project_name}:sim_hyd")
        if info and info.get("status") in ("running", "reorganizing"):
            return JSONResponse({"status": "error", "message": "The HYD simulation is still running."})
        input_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        mdu_path = os.path.join(input_dir, "FlowFM.mdu")
        if not os.path.exists(mdu_path): return JSONResponse({"status": "error", "message": "MDU file not found."})
        with open(mdu_path, 'r', encoding='utf-8', errors='ignore') as f:
            net_file = calibration_functions.get_values_from_mdu(f.readlines(), 'NetFile')
        net_file = (net_file or '').split('#', 1)[0].strip()
        net_path = os.path.normpath(os.path.join(input_dir, net_file)) if net_file else ''
        if not net_file or not os.path.isfile(net_path):
            return JSONResponse({"status": "error", "message": f"Grid file '{net_file}' (NetFile in the MDU) not found."})
        result = await run_in_threadpool(grid_functions.fix_net_file_small_flow_links, net_path)
        log_path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "logs", "log_hyd.txt"))
        functions.append_log(log_path, f"[GRID] {result['message']}")
        if not result["changed"]:
            return JSONResponse({"status": "error", "message": "No small flow links were found in the grid file, "
                "so it was not changed. Please create a new grid in the Grid tab."})
        return JSONResponse({"status": "ok", "message": result["message"], "content": result})
    except grid_functions.GridError as e: return JSONResponse({"status": "error", "message": str(e)})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse({"status": "error", "message": f"Repairing the grid failed: {e}"})

@router.get("/sim_log_tail/{project_name}")
async def sim_log_tail(project_name: str, offset: int = Query(0), 
    log_file: str = Query(""), user=Depends(functions.basic_auth)):
    project_name, _ = functions.project_definer(project_name, user)
    log_dir = os.path.join(PROJECT_ROOT, project_name, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.normpath(os.path.join(log_dir, os.path.basename(log_file)))
    if not os.path.exists(log_path): return {"lines": [], "offset": offset}
    return await run_in_threadpool(functions.log_delta, log_path, offset)   # at most 512 kB, off the event loop

# Check if simulation is running
@router.post("/check_sim_status_waq")
async def check_sim_status_waq(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    process_key = f"{project_name}:{body.get('waqName')}"
    info = sim_state.lookup(processes, "sim", process_key)
    if not info:
        return JSONResponse({"status": "not_started", "progress": 0, "message": 'Simulation not started yet.'})
    status = info.get("status")
    if status in ("finished", "failed", "error"): sim_state.consume(processes, "sim", process_key, info)
    if status == "finished":
        return JSONResponse({"status": "finished", "progress": 100,
            "message": info.get("message") or 'Simulation completed.'})
    if status in ("failed", "error"):
        return JSONResponse({"status": "failed", "progress": info.get("progress", 0),
            "message": info.get("message") or 'Simulation failed.', "errors": info.get("errors", [])})
    if status == "reorganizing":
        return JSONResponse({"status": "reorganizing", "progress": 100, "message": 'Reorganizing outputs. Please wait...'})
    if status in ("preparing", "not_started"):
        return JSONResponse({"status": "preparing", "progress": 0,
            "message": info.get("message") or 'Preparing data for the WAQ simulation...'})
    if info.get("errors"):
        return JSONResponse({"status": "running", "progress": info.get("progress", 0), "message": info["message"]})
    if not info.get("progress"):
        return JSONResponse({"status": status, "progress": 0, "message": info.get("message") or 'Checking inputs for WAQ simulation...'})
    return JSONResponse({"status": status, "progress": info["progress"],
        "message": f"WAQ simulation completed: {info['progress']}%"})

# Start a waq simulation
@router.post("/start_sim_waq", dependencies=[Depends(functions.require_sim_slot)])
async def start_sim_waq(request: Request, user=Depends(functions.basic_auth)):
    body = await request.json()
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    waq_name, log_file = body.get('waqName'), body.get('logFile')
    redis, process_key = request.app.state.redis, f"{project_name}:{waq_name}"
    lock = redis.lock(process_key, timeout=1000, blocking_timeout=10)
    async with lock:
        info = sim_state.lookup(processes, "sim", process_key)
        if info and info["status"] in ("preparing", "running", "reorganizing"):
            return JSONResponse({"status": "running", "message": "WAQ simulation is already running."})
        processes[process_key] = {"status": "preparing", "progress": 0, "message": "Preparing data for the WAQ simulation...", "process": None}
        asyncio.create_task(run_waq_simulation(project_name, waq_name, log_file, user))
    return JSONResponse({"status": "ok", "message": "Simulation started."})

async def run_waq_simulation(project_name, waq_name, log_file, user=''):
    """One job of the user from preparation until DELWAQ has finished (per-user job limit)."""
    job = cpu_slots.job(user, "waq", f"{project_name}/{waq_name}")
    await asyncio.to_thread(job.__enter__)
    try:
        solver = await _run_waq_simulation(project_name, waq_name, log_file, user)
        while solver is not None and solver.is_alive(): await asyncio.sleep(2)
    finally: await asyncio.to_thread(job.__exit__, None, None, None)

async def _run_waq_simulation(project_name, waq_name, log_file, user=''):
    process_key = f"{project_name}:{waq_name}"
    info = processes.setdefault(process_key, {})
    info.update({"status": "preparing", "progress": 0, "process": None, "errors": [],
        "message": "Preparing data for the WAQ simulation..."})
    log_dir = os.path.join(PROJECT_ROOT, project_name, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.normpath(os.path.join(log_dir, log_file))
    if os.path.exists(log_path): os.remove(log_path)
    log_file = open(log_path, "a", encoding=functions.encoding_detect(log_path), errors="replace")
    log_file.write(f"Project: {project_name}\n")
    log_file.write(f"Simulation started at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}\n")
    log_file.write("===============================================\n\n")
    # Check if configuration exists
    config_path = os.path.join(PROJECT_ROOT, project_name, "output", "scenarios")
    config_file = os.path.normpath(os.path.join(config_path, f"{waq_name}.json"))
    if not os.path.exists(config_file):
        log_file.write("Configuration file not found.\n")
        processes[process_key]["status"] = "error"
        processes[process_key]["message"] = f"WAQ simulation failed: configuration file '{waq_name}.json' not found."
        log_file.flush(); log_file.close()
        return
    log_file.write("Configuration file found. Reading configuration ...\n")
    with open(config_file, "r", encoding=functions.encoding_detect(config_file), errors="replace") as f:
        body = json.load(f)
    # Start simulation
    try:
        key, file_name, time_data, usefors = body['key'], body['folderName'], body['timeTable'], body['usefors']
        t_start = datetime.fromtimestamp(int(body['startTime']/1000.0), tz=timezone.utc)
        t_stop = datetime.fromtimestamp(int(body['stopTime']/1000.0), tz=timezone.utc)
        hyd_folder = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "DFM_DELWAQ"))
        wq_folder = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "WAQ_run"))
        path_keys = {"hyd_path": "hydName", "sal_path": "salPath", "attr_path": "attrPath",
            "vol_path": "volPath", "ptr_path": "ptrPath", "area_path": "areaPath",
            "flow_path": "flowPath", "length_path": "lengthPath", "srf_path": "srfPath",
            "vdf_path": "vdfPath", "tem_path": "temPath",}
        paths = {name: os.path.normpath(os.path.join(hyd_folder, body[key]))
            for name, key in path_keys.items()}
        hyd_path, sal_path, attr_path = paths["hyd_path"], paths["sal_path"], paths["attr_path"]
        vol_path, ptr_path, area_path = paths["vol_path"], paths["ptr_path"], paths["area_path"]
        flow_path, length_path, srf_path = paths["flow_path"], paths["length_path"], paths["srf_path"]
        vdf_path, tem_path = paths["vdf_path"], paths["tem_path"]
        os.makedirs(wq_folder, exist_ok=True)
        # Clear data if exists
        output_folder = os.path.normpath(os.path.join(wq_folder, file_name))
        if os.path.exists(output_folder):                 # old results can be large: delete in a worker thread
            await asyncio.to_thread(shutil.rmtree, output_folder, onerror=functions.remove_readonly)
        os.makedirs(output_folder, exist_ok=True)
        parameters = {'hyd_path': hyd_path, "t_start": t_start, "t_stop": t_stop, 'sal_path': sal_path,
            "maxiter": body['maxiter'], "tolerance": body['tolerance'], "scheme": body['scheme'], 'srf_path': srf_path, 
            "t_calc": body.get('calcTimeStep'), "t_output": body['timeStep2'], "obs_data": body['obsPoints'],
            'n_segments': body['nSegments'], 'attr_path': attr_path, 'vol_path': vol_path, 'exchange_x': body['exchangeX'],
            'exchange_y': body['exchangeY'], 'exchange_z': body['exchangeZ'], 'folder_name': file_name,
            'ptr_path': ptr_path, 'area_path': area_path, 'flow_path': flow_path, 'length_path': length_path,
            'n_layers': body['nLayers'], 'sources': body['sources'], 'loads_data': body['loadsData'],
            'vdf_path': vdf_path, 'tem_path': tem_path, 'initial_list': body['useforsFrom'], 'initial_set': body['initial'].split('\n')}
        includes_folder = os.path.normpath(os.path.join(output_folder, "includes_deltashell"))
        os.makedirs(includes_folder, exist_ok=True)
        table_folder = os.path.normpath(os.path.join(includes_folder, "load_data_tables"))
        os.makedirs(table_folder, exist_ok=True)
        # Write *.tbl file
        tbl_path = os.path.normpath(os.path.join(table_folder, f"{file_name}.tbl"))
        with open(tbl_path, 'w', encoding=functions.encoding_detect(tbl_path), newline='\n') as f:
            f.write(time_data)
        # Write *.usefors file
        usefor_path = os.path.normpath(os.path.join(table_folder, f"{file_name}.usefors"))
        with open(usefor_path, 'w', encoding=functions.encoding_detect(usefor_path), newline='\n') as f:
            f.write(usefors)
        # Prepare external inputs
        waq_model = wq_functions.wqPreparation(parameters, key, output_folder, includes_folder)
        inp_file, message = waq_model[0], waq_model[1]
        if inp_file is None:
            log_file.write(f"Error: {message}.\n")
            processes[process_key]['status'], processes[process_key]['message'] = "error", f"WAQ simulation failed while preparing inputs: {message}"
            log_file.flush(); log_file.close()
            return
        if message: log_file.write(f"{message}\n\n")
        # Check if all paths are valid to run the simulation
        bat_path = os.path.normpath(os.path.join(DELFT_PATH, "x64/dwaq/scripts/run_delwaq.bat"))
        bloom_path = os.path.normpath(os.path.join(DELFT_PATH, 'x64/dwaq/default/bloom.spe'))
        proc_path = os.path.normpath(os.path.join(DELFT_PATH, 'x64/dwaq/default/proc_def.def'))
        paths_to_check = [bat_path, proc_path, bloom_path]
        for path in paths_to_check:
            if not os.access(path, os.R_OK):
                log_file.write(f"No read permission: {path}\n")
                processes[process_key]["status"] = "error"
                processes[process_key]["message"] = f"WAQ simulation failed: no read permission or file missing: {path}"
                log_file.flush(); log_file.close()
                return
        # Run Simulation and get output
        inp_name = os.path.basename(inp_file)
        inp_stem = os.path.splitext(inp_name)[0]
        progress_regex = re.compile(r"(\d+(?:\.\d+)?)% Completed")
        command = [bat_path, inp_name, "-p", proc_path.replace(".def", ""), "-eco", bloom_path]
        # Lease WAQ_THREADS cores from the server-wide pool (waits while other runs / users use them)
        threads = max(1, min(WAQ_THREADS, cpu_slots.budget()))
        env = os.environ.copy(); env["OMP_NUM_THREADS"] = str(threads)
        def on_wait(msg):
            info = processes.get(process_key)
            if info is not None: info["message"] = msg
        on_wait("Waiting for free CPU cores...")
        lease = await cpu_slots.acquire_async(user, threads, "waq", f"{project_name}/{waq_name}",
            cancelled=lambda: process_key not in processes, on_wait=on_wait)   # waits without holding a thread
        if lease is None: log_file.write("Simulation removed while waiting for CPU cores.\n"); log_file.close(); return
        started = time.time()
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace", bufsize=1, cwd=output_folder, env=env, **cpu_slots.popen_kwargs())
        except Exception: lease.release(); raise
        cpu_slots.solver_priority(process.pid); lease.attach(process.pid)
        processes[process_key] = {"process": process, "progress": 0.0, "errors": [],
            "status": "running", "message": 'Checking inputs for WAQ simulation...'}
        tail = []
        log_file.write("Checking inputs for WAQ simulation...\n\n")
        log_file.write("=== Starting simulation ===\n\n")
        # Stream logs
        def stream_logs():
            try:
                stdout = process.stdout
                if stdout is None: raise RuntimeError("stdout is not available; did you pass stdout=PIPE?")
                for line in stdout:
                    if not line: continue
                    log_file.write(line); log_file.flush(); clean_line = line.strip()
                    if not clean_line: continue
                    tail.append(clean_line); del tail[:-15]
                    if "ERROR in GMRES" in line:
                        log_file.write("\nGMRES solver failed.\nConsider increasing the maximum number of iterations.\n")
                        log_file.flush()
                        processes[process_key]["errors"].append(clean_line)
                        processes[process_key]["status"] = "error"
                        processes[process_key]["message"] = waq_failure_message([clean_line], None, [])
                        res = functions.kill_process(process)
                        log_file.write(f'{res["message"]}\n')
                        log_file.write("\n\nGMRES solver failed.\nConsider increasing the maximum number of iterations.\n")
                        log_file.flush()
                        break
                    # Other errors: record them (DELWAQ stops by itself; the final check below reports them)
                    if is_waq_error(clean_line):
                        info = processes[process_key]
                        if clean_line not in info["errors"]: info["errors"].append(clean_line)
                        info["message"] = f"DELWAQ error: {clean_line}"
                        continue
                    # Check for progress
                    match_pct = progress_regex.search(line)
                    if match_pct: processes[process_key]["progress"] = float(match_pct.group(1))
            except Exception as e:
                proc_info = processes.get(process_key)
                if proc_info:
                    processes[process_key]["status"] = "failed"
                    processes[process_key]["message"] = f"Internal error: {e}"
                log_file.write(f"Internal error: {e}\n")
            finally:
                returncode = process.wait(); lease.release()
                proc_info = processes.get(process_key)
                if not proc_info:
                    log_file.close(); return
                # Final check: errors on stdout, errors in the report files, missing output files
                errors = list(dict.fromkeys(proc_info.get("errors", []) + read_waq_reports(output_folder, inp_stem, started)))
                outputs = [os.path.join(output_folder, f"{file_name}{s}") for s in ("_his.nc", "_map.nc")]
                no_output = not any(os.path.exists(p) for p in outputs)
                if proc_info["status"] in ("error", "failed") or errors or no_output:
                    if proc_info["status"] == "failed" and not errors:
                        msg = proc_info.get("message") or "WAQ simulation failed."      # internal error, keep it
                    else:
                        reason = "No output file (_his.nc/_map.nc) was produced." if no_output else ""
                        msg = waq_failure_message(errors, returncode, tail, reason)
                    log_file.write(f"\n{msg}\n"); log_file.flush(); log_file.close()
                    proc_info["errors"], proc_info["message"] = errors, msg
                    proc_info["status"] = "failed"          # set LAST: the log is complete when the frontend sees it
                    return
                try:
                    processes[process_key]["progress"] = 100.0
                    processes[process_key]["status"] = "reorganizing"
                    processes[process_key]["message"] = "Reorganizing outputs. Please wait..."
                    output_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "output"))
                    if not os.path.exists(output_dir): os.makedirs(output_dir)
                    output_WAQ_dir = os.path.normpath(os.path.join(output_dir, 'WAQ'))
                    if not os.path.exists(output_WAQ_dir): os.makedirs(output_WAQ_dir)
                    for suffix in ["_his.nc", "_map.nc", ".json"]:
                        new_name = f"{file_name}{suffix}"
                        src = os.path.normpath(os.path.join(output_folder, new_name))
                        if os.path.exists(src):
                            # # Using .nc format
                            # dst = os.path.normpath(os.path.join(output_WAQ_dir, new_name))
                            # shutil.copy2(src, dst)
                            # Using .zarr format
                            zarr_path = os.path.normpath(os.path.join(output_WAQ_dir, new_name.replace('.nc', '.zarr')))
                            if suffix != ".json":
                                functions.safe_remove(zarr_path + "_tmp")
                                functions.safe_remove(zarr_path)
                                with xr.open_dataset(src, chunks='auto') as ds:
                                    ds.to_zarr(zarr_path, mode='w', consolidated=True, compute=True)
                            else: shutil.copy2(src, zarr_path)
                            functions.safe_remove(src)
                    processes[process_key]["status"] = "finished"
                    processes[process_key]["message"] = f""
                    log_file.write(f"\n=== Simulation {project_name} completed ===\n")
                    log_file.flush(); log_file.close()
                    if os.path.exists(wq_folder): functions.safe_remove(wq_folder)
                except Exception as e:
                    processes[process_key]["status"], processes[process_key]["message"] = "failed", f"Simulation failed: {e}."
                    log_file.write(f"Simulation failed: {e}.\n{traceback.format_exc()}\n")
                    log_file.flush(); log_file.close()
        solver = threading.Thread(target=stream_logs, daemon=True); solver.start()
        return solver
    except Exception as e:
        processes[process_key]["status"], processes[process_key]["message"] = "error", f"WAQ simulation failed: {e}"
        print('/run_waq_simulation:\n==============')
        traceback.print_exc()
        log_file.write(f"Error running simulation: {str(e)}.\n")
        log_file.flush(); log_file.close()
        return

@router.get("/sim_log_full/{project_name}")
async def sim_log_full(project_name: str, log_file: str = Query(""), user=Depends(functions.basic_auth)):
    project_name, _ = functions.project_definer(project_name, user)
    log_dir = os.path.join(PROJECT_ROOT, project_name, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.normpath(os.path.join(log_dir, os.path.basename(log_file)))
    if not os.path.exists(log_path): return {"content": "", "offset": 0}
    offset = os.path.getsize(log_path)                                   # live tail continues from here
    content = await run_in_threadpool(functions.read_log_tail, log_path, None)
    return {"content": content, "offset": offset}