import os, dotenv, base64, requests, math, rasterio, pyflwdir, time
import traceback, sys, shutil, json, asyncio
from rasterio.warp import calculate_default_transform, reproject, transform_bounds
from rasterio.shutil import copy as rio_copy
from shapely.geometry import Point, shape
from rasterio.enums import Resampling
from rasterio.features import shapes
from rasterio.crs import CRS
import pandas as pd, xarray as xr, numpy as np, geopandas as gpd
from config import PROJECT_ROOT
from services import functions, flow_functions, era5_function, weather_functions, constants
from services.flow_functions import StreamToLogger
from datetime import datetime, timezone
import dask.array as da
from pyflwdir import dem
from typing import Any, cast



class RegnbygeError(Exception):
    """Regnbyge.no could not deliver the data (timeout, HTTP error, ...) - not the same as 'no data'."""

class Regnbyge():
    def __init__(self, name, secret, username, password) -> None:
        dotenv.load_dotenv()
        url, token_url = os.getenv('FLOW_URL'),  os.getenv('FLOW_URL_TOKEN')
        if not url or not token_url:
            raise RuntimeError("FLOW_URL and FLOW_URL_TOKEN must be set in environment.")
        self.url: str = url
        self.token_url: str = token_url
        self.client, self.client_secret = name, secret
        self.username, self.password = username, password
        self.token = self.get_Token()
        if self.token is None:
            raise RuntimeError(f"Cannot get access token. Check credentials for client '{name}'.")

    def get_Token(self):
        # Encode client_id:client_secret to Base64
        auth_string = f"{self.client}:{self.client_secret}"
        auth_bytes = auth_string.encode('utf-8')
        auth_base64 = base64.b64encode(auth_bytes).decode('utf-8')
        # Define the headers
        headers = {'Authorization': f'Basic {auth_base64}', 'Accept': 'application/json',
            'Content-Type': 'application/x-www-form-urlencoded'}
        # Define the body parameters (in x-www-form-urlencoded format)
        body = {'username': self.username, 'password': self.password,
            'scope': 'openid regnbyge', 'grant_type': 'password'}
        response = requests.request("POST", self.token_url, headers=headers, data=body, timeout=30)
        if response.status_code == 200: return response.json().get('access_token')
        else: return None

    def get_Station(self, variable):
        headers = {'Accept': 'application/json', 'Authorization': f'Bearer {self.token}'}
        url_objects = f'{self.url}/{variable}'
        response = requests.request("GET", url_objects, headers=headers, timeout=30)
        ids, rows = response.json(), []
        if not ids: return pd.DataFrame()
        for station_id in ids:
            url = f'{url_objects}/{station_id}'
            try:
                res = requests.get(url, headers=headers, timeout=30)
                if res.status_code == 200: rows.append(res.json())
                else: print(f"Station {station_id}: HTTP {res.status_code}")
            except requests.RequestException as e: print(f"Station {station_id}: {e}")
        if not rows: return pd.DataFrame()
        df = pd.DataFrame(rows)
        # Delete columns with all NaN values
        df.dropna(axis=1, how='all', inplace=True)
        # Delete rows with all NaN values
        df.dropna(axis=0, how='all', inplace=True)
        df.reset_index(inplace=True, drop=True)
        df = df.astype(object).where(pd.notnull(df), None)
        return df
    
    # Long periods are fetched in windows: one request for months of Raw data often runs past the timeout,
    # which used to be reported as "no data". Window length per aggregation (days).
    CHUNK_DAYS = {'Raw': 14, 'Minute': 14, 'FiveMinute': 31, 'Hour': 92, 'Day': 366}
    TIMEOUT = (10, 120)          # (connect, read) seconds per window
    RETRIES = 2                  # extra attempts per window on timeout / connection error / 429 / 5xx
    MAX_FAILED_IN_ROW = 2        # stop after this many windows in a row fail (server down) instead of trying every window
    COLUMNS = {'flow': {'l': 'level (m)', 'v': 'velocity (m/s)', 'q': 'discharge (m³/s)'},
        'level': {'l': 'level (m)'}, 'rain': {'r': 'rainfall (m)'}}

    def _post_values(self, url, payload):
        """POST one time window. Returns the JSON list; raises RegnbygeError with the real reason."""
        last = None
        for attempt in range(self.RETRIES + 1):
            if attempt: time.sleep(2 * attempt)
            try:
                headers = {'accept': 'application/json', 'Authorization': f'Bearer {self.token}'}
                res = requests.post(url, headers=headers, json=payload, timeout=self.TIMEOUT)
            except requests.Timeout:
                last = "the server did not respond in time (timeout)"; continue
            except requests.ConnectionError:
                last = "could not connect to Regnbyge.no"; continue
            if res.status_code == 401 and attempt == 0:      # token expired during a long download -> renew once
                self.token = self.get_Token() or self.token; last = "access token was rejected (HTTP 401)"; continue
            if res.status_code == 429 or res.status_code >= 500:
                last = f"server error (HTTP {res.status_code})"; continue
            if res.status_code != 200:
                raise RegnbygeError(f"Regnbyge.no rejected the request (HTTP {res.status_code}): {res.text[:200]}")
            try: return res.json() or []
            except ValueError: raise RegnbygeError("Regnbyge.no returned an invalid response (not JSON).")
        raise RegnbygeError(f"Regnbyge.no: {last}")

    def get_Values(self, variable:str, ids:list, from_date, end_date, agg:str='Raw'):
        '''
        agg: Raw, Minute, FiveMinute, Hour, Day
        fromDate, toDate: time in UTC
        Returns (data, failed): failed = [(window_start, window_end, reason)] for windows that could not be
        downloaded. data is empty with failed == [] only when the station really has no data in the period.
        '''
        if not self.token: raise RuntimeError("No access token available. Call get_Token() first.")
        if not ids: return pd.DataFrame(), []
        cols = self.COLUMNS.get(variable)
        if cols is None: raise RegnbygeError(f"Variable '{variable}' is not supported.")
        start = pd.Timestamp(from_date); end = pd.Timestamp(end_date)
        start = start.tz_localize('UTC') if start.tzinfo is None else start.tz_convert('UTC')
        end = end.tz_localize('UTC') if end.tzinfo is None else end.tz_convert('UTC')
        step, url = pd.Timedelta(days=self.CHUNK_DAYS.get(agg, 31)), f'{self.url}/{variable}/values'
        frames, failed, t0, in_row = [], [], start, 0
        while t0 < end:
            t1 = min(t0 + step, end)
            payload = {"ids": ids, "from": t0.isoformat(), "to": t1.isoformat(), "aggregation": agg}
            try: items = self._post_values(url, payload); in_row = 0
            except RegnbygeError as e:
                print(f"Regnbyge {variable} {ids} {t0} -> {t1}: {e}")
                in_row += 1
                if in_row >= self.MAX_FAILED_IN_ROW:      # give up: the rest of the period is reported as not downloaded
                    failed.append((t0, end, str(e))); break
                failed.append((t0, t1, str(e))); t0 = t1; continue
            for item in items if isinstance(items, list) else []:
                m = item.get('measurements') or []
                if not isinstance(m, list) or not m: continue
                df_value = pd.DataFrame(m)
                if 't' not in df_value: continue
                df = pd.DataFrame({'timestamp': pd.to_datetime(df_value['t'].values, utc=True)})
                for k, name in cols.items(): df[name] = df_value[k].values if k in df_value else None
                if df.drop(columns=['timestamp']).isna().all().all(): continue
                df['id'] = item.get('id'); frames.append(df)
            t0 = t1
        if not frames: return pd.DataFrame(), failed
        data = pd.concat(frames, ignore_index=True)
        # window edges may be returned twice ('from'/'to' inclusive)
        data = data.drop_duplicates(subset=['id', 'timestamp']).sort_values(['id', 'timestamp']).reset_index(drop=True)
        data = data.astype(object).where(pd.notnull(data), None)
        return data, failed

def regnbyge_result(df, failed, label, start, end):
    """Common message logic for plot/download: tells 'no data' apart from 'download failed'."""
    period = f"between '{start}' and '{end}'"
    if failed:
        reason = failed[0][2]
        span = ", ".join(f"{a:%Y-%m-%d} → {b:%Y-%m-%d}" for a, b, _ in failed[:3]) + (" ..." if len(failed) > 3 else "")
        if df.empty:
            return None, (f"Could not download data for {label} {period}. {reason}. "
                "Try a shorter period or a coarser interval (e.g. Hour), or try again later.")
        return (f"Part of the data could not be downloaded ({span}): {reason}. "
            "The result is incomplete - try again or use a shorter period."), None
    if df.empty: return None, f"No data available for {label} {period}."
    return None, None

def era5_downloader(key:str, api_key:str, dir:str, processes:dict, key_process:str, vars:list, rh:bool, lat:float, 
    lon:float, start:str, end:str, time_zone:str, log_file:str, elevation: float | None = None, 
    auto_elevation: bool = True, elevation_correction: bool = True, max_wait_hours: float = 2):
    # Prepare forcing data from the global model ARE5
    # Source: https://cds.climate.copernicus.eu/datasets/reanalysis-era5-single-levels?tab=download
    # Remove old log
    log_dir = os.path.join(dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, os.path.basename(log_file))
    try:
        if os.path.exists(log_path): os.remove(log_path)
    except OSError: pass
    logger = flow_functions.setup_logger(f"era5.{key_process}", log_path)
    download_dir = os.path.join(dir, f"download_{key}")
    csv_path = os.path.normpath(os.path.join(dir, f"{key}.csv"))
    tmp_csv, max_wait_s = csv_path + ".part", max_wait_hours * 3600
    try:
        era5_function.set_status(processes, key_process, "running", "ERA5 time-series downloader started.")
        era5_function.check_cancel(processes, key_process)
        if not api_key or not str(api_key).strip(): raise era5_function.ERA5Error("ERA5 API key is missing or empty.")
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 360):
            raise era5_function.ERA5Error(f"Invalid location: lat={lat}, lon={lon}")
        start_time = era5_function.to_naive_utc(functions.local_to_utc(start, time_zone))
        end_time = era5_function.to_naive_utc(functions.local_to_utc(end, time_zone))
        if start_time >= end_time: raise era5_function.ERA5Error("Start time must be before end time.")
        latest = pd.Timestamp(datetime.now(timezone.utc)).tz_localize(None) - pd.Timedelta(days=constants.ERA5_LATENCY_DAYS)
        if end_time > latest:
            raise era5_function.ERA5Error(f"ERA5 is only available until about {latest:%Y-%m-%d} (≈{constants.ERA5_LATENCY_DAYS} days delay).")
        hours = pd.date_range(start_time.ceil("h"), end_time.floor("h"), freq="h")
        if len(hours) == 0: raise era5_function.ERA5Error("No full hour in the requested time range.")
        det = era5_function.var_detector(vars, logger) 
        cds_vars = dict(det[2]); wants_wind = bool(det[1]) or any(v in constants.DERIVED for v in (vars or []))
        if not cds_vars and not wants_wind and not rh:
            raise era5_function.ERA5Error("Please select at least one ERA5 variable.")
        if wants_wind:
            cds_vars.update({k: s for k, s in constants.WIND_COMPONENTS.items() if k not in cds_vars})
        if rh:
            cds_vars.setdefault("2m_temperature", "t2m")
            cds_vars.setdefault("2m_dewpoint_temperature", "d2m")
        compute_tisr = constants.TOA_CDS_NAME in cds_vars
        ts_vars = {c: s for c, s in cds_vars.items() if c != constants.TOA_CDS_NAME}
        out_cols = [constants.VARIABLES[v] for v in vars if v in constants.VARIABLES]
        if wants_wind:
            out_cols = [c for c in out_cols if c not in ("u10", "v10")] + ["wind_speed", "wind_direction"]
        if rh: out_cols = ["rh"] + [c for c in out_cols if c != "rh"]
        out_cols = list(dict.fromkeys(out_cols))
        glat, glon = era5_function.snap_to_era5_grid(lat, lon)
        h_site = None
        if elevation_correction:
            h_site = era5_function.elevation_detector(list(ts_vars.values()), lat, lon, elevation, auto_elevation, logger)
        logger.info(f"Dataset: {constants.DATASET_POINT} (one request for the whole period)")
        logger.info(f"Location: lat={lat}, lon={lon} -> nearest ERA5 grid point ({glat}, {glon})")
        logger.info(f"Local: {start} -> {end} ({time_zone}) | UTC: {hours[0]} -> {hours[-1]} ({len(hours)} hours)")
        logger.info(f"Variables from CDS: {', '.join(ts_vars) or '-'}"
            + (" | TOA incident solar radiation: computed (not in the time-series dataset)" if compute_tisr else ""))
        logger.info("=" * 70)
        shutil.rmtree(download_dir, ignore_errors=True)
        os.makedirs(download_dir, exist_ok=True)
        all_units, h_era_values = {}, []
        common = dict(api_key=api_key, lat=lat, lon=lon, method="nearest", processes=processes,
            key_process=key_process, download_dir=download_dir, all_units=all_units,
            h_era_values=h_era_values, max_wait_s=max_wait_s, logger=logger)
        def _fetch_locked(**kw):
            lock = era5_function.account_lock(api_key)
            while not lock.acquire(timeout=1):
                era5_function.check_cancel(processes, key_process)
                era5_function.set_status(processes, key_process, "running", "Waiting for another ERA5 download with the same CDS account...")
            try: return era5_function.fetch(**kw, **common)
            finally: lock.release()
        df = pd.DataFrame(index=hours)
        if ts_vars:
            request = {"variable": list(ts_vars), "location": {"latitude": glat, "longitude": glon},
                "date": [f"{hours[0]:%Y-%m-%d}/{hours[-1]:%Y-%m-%d}"], "data_format": "netcdf"}
            df = _fetch_locked(dataset=constants.DATASET_POINT, tag="timeseries", request=request,
                names=list(dict.fromkeys(ts_vars.values())))
        do_elev = h_site is not None
        if do_elev:
            try:
                area, _, _ = era5_function.single_point_area(lat, lon)
                _fetch_locked(dataset=constants.DATASET_GRID, tag="orography",
                    request=era5_function.orography_request(hours[0].to_pydatetime(), area), names=["z"])
            except era5_function.DownloadCancelled: raise
            except Exception as e:
                logger.warning(f"ERA5 orography not available ({e}) -> no elevation correction.")
                h_era_values.clear()
        era5_function.check_cancel(processes, key_process)
        era5_function.set_status(processes, key_process, "running", "Processing data...")
        df = df[~df.index.duplicated(keep="first")].sort_index().reindex(hours)
        if ts_vars:
            n_missing = int(df.isna().any(axis=1).sum())
            if n_missing == len(hours): raise era5_function.ERA5Error("No data in the requested time range.")
            if n_missing:
                logger.warning(f"{n_missing}/{len(hours)} hour(s) missing in the ERA5 response -> filled by time interpolation.")
                df = df.interpolate(limit_direction="both")
        if compute_tisr:
            df["tisr"] = weather_functions.toa_hourly(hours, np.array([[lat]]), np.array([[lon]]))[:, 0, 0]
            all_units["tisr"] = "J m**-2"
        for c in constants.ACCUMULATED_J:
            if c in df and not all_units.get(c): all_units[c] = "J m**-2"
        if do_elev:
            if h_era_values: df = era5_function.apply_elevation_correction(df, float(np.mean(h_era_values)), h_site, logger)
            else: logger.warning("ERA5 orography not available -> no elevation correction.")
        if rh:
            es = lambda t_c: 6.112 * np.exp(17.67 * t_c / (t_c + 243.5))
            t_c = df["t2m"] - 273.15
            td_c = np.minimum(df["d2m"], df["t2m"]) - 273.15
            df["rh"] = (100.0 * es(td_c) / es(t_c)).clip(0.0, 100.0)
        df = era5_function.convert_units(df, all_units)
        if wants_wind: df = era5_function.add_wind(df)
        missing_cols = [c for c in out_cols if c not in df.columns]
        if missing_cols: raise era5_function.ERA5Error(f"Variables missing in the result: {missing_cols}")
        df = df[out_cols].round(4)
        df.index = functions.utc_to_local(df.index.tz_localize("UTC"), time_zone)
        df.index.name = "Time"; era5_function.check_cancel(processes, key_process)
        out = df.reset_index()
        if "rh" in out.columns:
            out = out[["Time", "rh"] + [c for c in out.columns if c not in ("Time", "rh")]]
        out.to_csv(tmp_csv, index=False)
        os.replace(tmp_csv, csv_path)
        logger.info(f"Final table: {df.shape[0]} rows x {df.shape[1]} columns")
        logger.info(f"Saved CSV to: {csv_path}")
        logger.info("=" * 70)
        logger.info("Weather download completed successfully.")
        era5_function.set_status(processes, key_process, "finished", "Weather download completed successfully.\n\n")
    except era5_function.DownloadCancelled:
        logger.info("=" * 70); logger.info("Download cancelled by user. No data was saved.")
        era5_function.set_status(processes, key_process, "failed", "Download cancelled by user.", cancelled=True)
    except era5_function.ERA5Error as e:
        logger.error(f"FAILED: {e}")
        era5_function.set_status(processes, key_process, "failed", str(e))
    except Exception as e:
        logger.error("ERA5 download failed:\n" + traceback.format_exc())
        era5_function.set_status(processes, key_process, "failed", str(e))
    finally:
        shutil.rmtree(download_dir, ignore_errors=True)
        if os.path.exists(tmp_csv):
            try: os.remove(tmp_csv)
            except OSError: pass
        for h in logger.handlers[:]:
            try: h.flush(); h.close()
            except Exception: pass
            logger.removeHandler(h)

def toa_incident_solar_radiation(times_utc, lat, lon):
    t = pd.DatetimeIndex(times_utc)
    t = t.tz_convert("UTC").tz_localize(None) if t.tz is not None else t
    mid = t - pd.Timedelta(minutes=30)
    J = mid.dayofyear.values.astype(float)
    hour = mid.hour.values + mid.minute.values / 60.0
    phi = np.radians(lat)
    dr = 1 + 0.033 * np.cos(2 * np.pi / 365 * J)
    delta = 0.409 * np.sin(2 * np.pi / 365 * J - 1.39)
    b = 2 * np.pi * (J - 81) / 364
    Sc = 0.1645 * np.sin(2 * b) - 0.1255 * np.cos(b) - 0.025 * np.sin(b)
    omega = np.pi / 12 * ((hour + lon / 15.0 + Sc) - 12)
    ws = np.arccos(np.clip(-np.tan(phi) * np.tan(delta), -1, 1))
    w1 = np.clip(omega - np.pi / 24, -ws, ws)
    w2 = np.clip(omega + np.pi / 24, -ws, ws)
    Ra = 12 * 60 / np.pi * 0.0820 * dr * ((w2 - w1) * np.sin(phi) * np.sin(delta)
        + np.cos(phi) * np.cos(delta) * (np.sin(w2) - np.sin(w1)))
    return np.round(np.maximum(Ra, 0) * 1e6 / 3600.0, 4)

def cloud_cover_to_percent(series):
    """Convert total cloud cover from MET code (0-8) to percentage.
    0  -> 0%, 8  -> 100%, -3 -> NaN, 9  -> NaN"""
    values = pd.to_numeric(series, errors="coerce")
    # Invalid/special codes
    values = values.replace([-3, 9], np.nan)
    # Keep only valid values from 0 to 8
    values = values.where(values.between(0, 8), np.nan)
    # Convert 0-8 -> 0-100%
    return values / 8 * 100

def met_downloader(key:str, api_key:str, url:str, dir:str, processes:dict, key_process:str, 
    ids:list, columns:list, vars:list, start:str, end:str, time_zone:str, log_file:str):
    log_path = os.path.join(dir, "logs", log_file)
    if os.path.exists(log_path): os.remove(log_path)
    logger = flow_functions.setup_logger("met", log_path)
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = StreamToLogger(logger), StreamToLogger(logger)
    start_local = pd.Timestamp(start).tz_localize(time_zone)
    end_local = pd.Timestamp(end).tz_localize(time_zone) + pd.Timedelta(days=1)
    start_time, end_time = start_local.tz_convert('UTC'), end_local.tz_convert('UTC')
    if (start_time >= end_time): 
        logger.info("Start time must be before end time.")
        processes[key_process] = {"status": "failed", "message": "Start time must be before end time."}
        return
    start_date, end_date = start_time.strftime('%Y-%m-%d'), end_time.strftime('%Y-%m-%d')
    compute_toa = "compute_toa_MET" in vars
    met_vars = [(element, column) for element, column in zip(vars, columns) if element != "compute_toa_MET"]
    try:
        logger.info("MET downloader started.")
        logger.info(f"Starting time: {start}   -->   Ending time: {end}")
        logger.info("="*60)
        all_observations = []
        for station in ids:
            station_id = station[0]
            logger.info(f"Downloading data for station: {station_id}")
            for element, column in met_vars:
                logger.info(f"Station: {station_id}, Element: {element}")
                params = {"sources": station_id, "elements": element, "referencetime": f"{start_date}/{end_date}"}
                try:
                    response = requests.get(url, params=params, auth=(api_key, ''), timeout=60)
                    if response.status_code != 200:
                        logger.info(f"Request failed for {station_id} | {element}: {response.status_code}")
                        continue
                    response.raise_for_status()
                    data = response.json(); records = data.get('data', [])
                    if not records: 
                        logger.info(f"  {element}: empty -> NaN"); continue
                    stations = pd.DataFrame(records)
                    stations = stations.explode('observations', ignore_index=True)
                    obs = pd.json_normalize(stations['observations'])
                    if obs.empty: 
                        logger.info(f"  {element}: empty -> NaN"); continue
                    result = pd.concat([stations[['sourceId', 'referenceTime']].reset_index(drop=True),
                        obs.reset_index(drop=True)], axis=1)
                    result['Time'] = pd.to_datetime(stations['referenceTime'], utc=True)
                    result['stationId'], result['elementId'] = station_id, column
                    result = result[result["timeResolution"] == "PT1H"].copy()
                    all_observations.append(result)
                except requests.exceptions.RequestException as e:
                    logger.exception(f"Request failed for {station_id} | {element}: {e}")
            logger.info("*"*40)
        df = pd.concat(all_observations, ignore_index=True) if all_observations else pd.DataFrame()
        if df.empty:
            logger.error("No data downloaded")
            processes[key_process] = {"status": "failed", "message": "No data downloaded."}
            return
        df = df[['Time', 'stationId', 'elementId', 'value']]
        df = df.pivot_table(index=["Time", "stationId"], columns="elementId", values="value", aggfunc="first").reset_index()
        df.columns.name = None
        df["Time"] = pd.to_datetime(df["Time"], utc=True)
        df = df[(df["Time"] >= start_time) & (df["Time"] < end_time)].copy()
        if compute_toa:
            station_coords = {str(station[0]): (float(station[1]), float(station[2])) for station in ids}
            df["TOA Radiation (W/m²)"] = np.nan
            for station_id, (lat, lon) in station_coords.items():
                mask = df["stationId"].astype(str) == station_id
                if not mask.any(): continue
                df.loc[mask, "TOA Radiation (W/m²)"] = toa_incident_solar_radiation(df.loc[mask, "Time"], lat, lon)
        if "Hourly Mean Surface Air Pressure (at 2m) (Pa)" in df.columns: 
            df["Hourly Mean Surface Air Pressure (at 2m) (Pa)"] *= 100
        if "Total Cloud Cover (%)" in df.columns: 
            df["Total Cloud Cover (%)"] = cloud_cover_to_percent(df["Total Cloud Cover (%)"])
        df['Time'] = functions.utc_to_local(df['Time'], time_zone)
        csv_path = os.path.normpath(os.path.join(dir, f'{key}.csv'))
        df.to_csv(csv_path, index=False); logger.info(f"Saved CSV to: {csv_path}")
        logger.info(f"Saved weather file successfully."); logger.handlers[0].flush()
        processes[key_process] = {"status": "finished", "message": "Weather download completed successfully.\n\n"}
    except Exception as e: 
        logger.exception("Weather download failed.")
        processes[key_process] = {"status": "failed", "message": str(e)}
        functions.log_error('/met_downloader', e)
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        for h in logger.handlers[:]:
            h.close(); logger.removeHandler(h)

def _nve_series_info(base_url, headers, station_id, logger):
    r = _nve_get(f"{base_url}/Series", headers, {"StationId": station_id}, logger)
    r.raise_for_status(); out = {}
    for s in r.json().get("data", []) or []:
        res = {}
        for item in s.get("resolutionList") or []:
            rt = item.get("resTime", item.get("resolutionTime"))
            if rt is None: continue
            t0 = pd.to_datetime(item.get("dataFromTime"), utc=True, errors="coerce")
            t1 = pd.to_datetime(item.get("dataToTime"), utc=True, errors="coerce")
            res[int(rt)] = (t0, t1)
        out.setdefault(int(s["parameter"]), {}).update(res)
    return out

def _nve_get(url, headers, params, logger, retries=4):
    r = None
    for k in range(retries):
        r = requests.get(url, params=params, headers=headers, timeout=120)
        if r.status_code != 429: return r
        try: wait = min(60, int(r.headers.get("Retry-After", "")))
        except ValueError: wait = 5 * (k + 1)
        logger.warning(f"  HydAPI throttling (HTTP 429) -> wait {wait} s and try again...")
        time.sleep(wait)
    return r

def _nve_station_name(base_url, headers, station_id, logger):
    try:
        r = _nve_get(f"{base_url}/Stations", headers, {"StationId": station_id}, logger)
        if r.status_code != 200: return ""
        data = r.json().get("data") or []
        return (data[0].get("stationName") or "").strip() if data else ""
    except Exception as e:
        logger.warning(f"  Cannot read station name for {station_id}: {e}")
        return ""

def _nve_station_coords(base_url, headers, station_id, logger):
    try:
        r = _nve_get(f"{base_url}/Stations", headers, {"StationId": station_id}, logger)
        if r.status_code != 200: return None
        data = (r.json().get("data") or [{}])[0]
        lat, lon = data.get("latitude"), data.get("longitude")
        return (float(lat), float(lon)) if lat is not None and lon is not None else None
    except Exception as e:
        logger.warning(f"  Cannot read coordinates for {station_id}: {e}")
        return None

def _air_to_water_temperature(air: pd.Series) -> pd.Series:
    """Simple estimate of stream temperature from air temperature (hourly, UTC index):
    centred 5-day running mean of the air temperature, never below 0 °C (liquid water)."""
    air = air.astype(float).sort_index()
    return air.rolling(f"{constants.WATER_TEMP_WINDOW_DAYS}D", center=True, min_periods=1).mean().clip(lower=constants.WATER_TEMP_MIN)

def _fill_water_temperature(df, base_url, headers, logger):
    """Adds/completes WATER_TEMP_COL for each station: NVE water temperature (1003) where measured,
    otherwise estimated from air temperature: NVE station (17) or, if missing, Open-Meteo at the station."""
    wt, at = constants.WATER_TEMP_COL, constants.AIR_TEMP_COL
    out = []
    for sid, g in df.groupby("stationId", sort=False):
        g = g.set_index("Time").sort_index()
        water = g[wt] if wt in g else pd.Series(np.nan, index=g.index)
        measured = int(water.notna().sum())
        water = water.interpolate(method="time", limit=constants.WATER_TEMP_MAX_GAP_H, limit_area="inside")
        if water.isna().any():
            air = g[at] if at in g and g[at].notna().any() else None
            src = f"NVE air temperature (17) at station {sid}"
            if air is None:
                coords = _nve_station_coords(base_url, headers, sid, logger)
                if coords is None: logger.warning(f"  {sid}: no coordinates -> water temperature cannot be estimated.")
                else:
                    pad = pd.Timedelta(days=constants.WATER_TEMP_WINDOW_DAYS)
                    t0, t1 = g.index.min() - pad, g.index.max() + pad
                    hours = pd.date_range(t0.tz_convert(None).floor("h"), t1.tz_convert(None).ceil("h"), freq="h")
                    try:
                        om, _, _ = weather_functions.open_meteo_point(coords[0], coords[1], hours, logger)
                        air = pd.Series((om["t_k"] - 273.15).values, index=hours.tz_localize("UTC"))
                        src = f"Open-Meteo air temperature at ({coords[0]:.4f}, {coords[1]:.4f})"
                    except Exception as e: logger.warning(f"  {sid}: Open-Meteo air temperature failed ({e}).")
            if air is not None:
                est = _air_to_water_temperature(air.dropna())
                est = est.reindex(est.index.union(g.index)).interpolate(method="time").reindex(g.index)
                n_est = int(water.isna().sum())
                water = water.fillna(est)
                logger.info(f"  {sid}: water temperature measured (1003) {measured} values, "
                    f"estimated from {src} {n_est} values ({constants.WATER_TEMP_WINDOW_DAYS}-day mean, >= 0 °C).")
        else: logger.info(f"  {sid}: water temperature measured (1003) for the whole period.")
        if water.isna().any(): logger.warning(f"  {sid}: {int(water.isna().sum())} values without water temperature.")
        g[wt] = water.round(2)
        out.append(g.reset_index())
    return pd.concat(out, ignore_index=True)

def nve_downloader(key:str, api_key:str, url:str, dir:str, processes:dict, key_process:str, ids:list, columns:list, 
    vars:list, interval:int, start:str, end:str, time_zone:str, log_file:str, water_temp:bool=False):
    log_path = os.path.join(dir, "logs", log_file)
    if os.path.exists(log_path): os.remove(log_path)
    logger = flow_functions.setup_logger(key, log_path)
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = StreamToLogger(logger), StreamToLogger(logger)
    try:
        start_time = pd.Timestamp(start).tz_localize(time_zone).tz_convert("UTC")
        end_time = (pd.Timestamp(end).tz_localize(time_zone) + pd.Timedelta(days=1)).tz_convert("UTC")
        if start_time >= end_time:
            logger.error("Start time must be before end time.")
            era5_function.set_status(processes, key_process, "failed", "Start time must be before end time.")
            return
        interval = int(interval)
        if interval not in constants.NVE_CHUNK_DAYS:
            raise ValueError(f"ResolutionTime {interval} is invalid. HydAPI only support 0 (inst), 60 (hourly), 1440 (daily).")
        headers = {"X-API-Key": api_key, "Accept": "application/json"}
        base_url = url.rsplit("/", 1)[0]
        vars, columns = list(vars), list(columns)
        if water_temp:   # water temperature (1003) + air temperature (17) for the estimate where 1003 is missing
            for p, c in ((constants.NVE_WATER_TEMP, constants.WATER_TEMP_COL), (constants.NVE_AIR_TEMP, constants.AIR_TEMP_COL)):
                if p not in vars: vars.append(p); columns.append(c)
        logger.info("NVE downloader started.")
        logger.info(f"Local: {start} -> {end} ({time_zone}) | UTC: {start_time} -> {end_time} | ResolutionTime={interval}")
        logger.info("=" * 60); frames, n_series, names = [], 0, {}
        for station in ids:
            sid = str(station[0]).strip()
            logger.info(f"Station: {sid}")
            try: series = _nve_series_info(base_url, headers, sid, logger)
            except Exception as e:
                logger.warning(f"  Cannot read /Series ({e}) -> download directly without checking."); series = None
            for element, column in zip(vars, columns):
                era5_function.check_cancel(processes, key_process)
                p = int(element)
                if series is not None:
                    avail = series.get(p)
                    if not avail: logger.info(f"  {column}: This station doesn't have this data -> Ignore"); continue
                    if interval not in avail:
                        logger.info(f"  {column}: doesn't has the solution {interval}; only {sorted(avail)} -> Ignore"); continue
                    t0, t1 = avail[interval]
                    if (pd.notna(t1) and t1 < start_time) or (pd.notna(t0) and t0 > end_time):
                        logger.info(f"  {column}: only has data between {t0:%Y-%m-%d} -> {t1:%Y-%m-%d}, outside required period -> Ignore"); continue
                chunk = pd.Timedelta(days=constants.NVE_CHUNK_DAYS[interval]); c0, got = start_time, 0
                while c0 < end_time:
                    c1 = min(c0 + chunk, end_time)
                    params = {"StationId": sid, "Parameter": p, "ResolutionTime": interval,
                        "ReferenceTime": f"{c0:%Y-%m-%dT%H:%M:%S}/{c1:%Y-%m-%dT%H:%M:%S}"}
                    r = _nve_get(url, headers, params, logger)
                    if r.status_code in (401, 403):
                        logger.error(f"HydAPI rejects API key (HTTP {r.status_code}). Recheck NVE API key.")
                        era5_function.set_status(processes, key_process, "failed", f"HydAPI rejects API key (HTTP {r.status_code}). Recheck NVE API key.")
                    if r.status_code != 200:
                        logger.warning(f"  {column}: HTTP {r.status_code} – {r.text[:300]}")
                    else:
                        for s in r.json().get("data", []) or []:
                            if s.get("stationName"): names.setdefault(sid, s["stationName"].strip())
                            obs = s.get("observations") or []
                            if not obs: continue
                            o = pd.DataFrame(obs)
                            frames.append(pd.DataFrame({"Time": pd.to_datetime(o["time"], utc=True), "stationId": sid,
                                column: pd.to_numeric(o["value"], errors="coerce")}))
                            got += len(o)
                    c0 = c1; era5_function.set_status(processes, key_process, "running", f"NVE: {sid} - {column}")
                logger.info(f"  {column}: {got} value" if got else f"  {column}: empty in this period")
                n_series += bool(got)
            logger.info("*" * 40)
        if not frames:
            logger.error("No data downloaded.")
            era5_function.set_status(processes, key_process, "failed", "No data downloaded.")
            return
        df = pd.concat(frames, ignore_index=True)
        df = df.groupby(["Time", "stationId"], as_index=False, sort=True).first()
        df = df[(df["Time"] >= start_time) & (df["Time"] < end_time)]
        for sid in df["stationId"].unique():
            if not names.get(sid): names[sid] = _nve_station_name(base_url, headers, sid, logger)
        df["stationName"] = df["stationId"].map(names).fillna("")
        if water_temp: df = _fill_water_temperature(df, base_url, headers, logger)
        value_cols = [c for c in dict.fromkeys(columns) if c in df.columns]
        df = df[["Time", "stationId", "stationName"] + value_cols]
        df["Time"] = functions.utc_to_local(df["Time"], time_zone)
        logger.info("Stations: " + ", ".join(f"{k} ({v})" for k, v in names.items()))
        csv_path = os.path.normpath(os.path.join(dir, f"{key}.csv"))
        if 'Discharge (m³/s)' in columns:   # HYD source: Time, Discharge (+ Water Temperature right next to it)
            keep = ["Time", "Discharge (m³/s)"] + ([constants.WATER_TEMP_COL] if constants.WATER_TEMP_COL in df else [])
            df = df[[c for c in keep if c in df.columns]]
        df.to_csv(csv_path, index=False)
        logger.info(f"{n_series} serie(s) | table {df.shape[0]} rows × {df.shape[1]} columns")
        logger.info(f"Saved data to: {csv_path}")
        era5_function.set_status(processes, key_process, "finished", "Data download completed successfully.\n\n")
    except era5_function.DownloadCancelled:
        logger.info("Download cancelled by user.")
        era5_function.set_status(processes, key_process, "failed", "Download cancelled by user.", cancelled=True)
    except Exception as e:
        logger.exception("Data download failed."); era5_function.set_status(processes, key_process, "failed", str(e))
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        for h in logger.handlers[:]:
            try: h.flush(); h.close()
            except Exception: pass
            logger.removeHandler(h)

def dem_downloader(directory:str, key:str, resolution:int, boundary:gpd.GeoDataFrame, target_crs=None):
    try:
        path = os.path.normpath(os.path.join(directory, f'{key}.tif'))
        temp_path, output_temp_path = path + ".source.tif", path + ".tmp.tif"
        url = os.getenv('DEM_URL')
        if not url: return {'status': 'error', 'message': 'DEM URL is not defined.'}
        if os.path.exists(temp_path): return {'status': 'ok', 'message': 'DEM file already exists.'}
        if resolution <= 0: return {'status': 'error', 'message': 'Resolution must be greater than 0.'}
        if boundary.crs != "EPSG:25833": boundary = boundary.to_crs("EPSG:25833")
        [xmin, ymin, xmax, ymax] = boundary.total_bounds
        width = max(1, math.ceil((xmax - xmin) / resolution))
        height = max(1, math.ceil((ymax - ymin) / resolution))
        params = {"SERVICE": "WCS", "VERSION": "1.0.0", "REQUEST": "GetCoverage",
            "COVERAGE": "nhm_dtm_topo_25833", "FORMAT": "GeoTIFF",
            "BBOX": f"{xmin},{ymin},{xmax},{ymax}",
            "WIDTH": str(width), "HEIGHT": str(height), "CRS": "EPSG:25833"}
        response = requests.get(url, params=params, timeout=180)
        if response.ok and response.content[:4] in (b"II*\x00", b"MM\x00*"):
            with open(temp_path, "wb") as f: f.write(response.content)
            with rasterio.open(temp_path) as src:
                if src.crs is None: return {'status': 'error', 'message': 'DEM file has no CRS.'}
                if (target_crs is None or src.crs == CRS.from_user_input(target_crs)):
                    output_path = temp_path
                else:
                    dst_crs = CRS.from_user_input(target_crs)
                    transform, width, height = calculate_default_transform(
                        src.crs, dst_crs, src.width, src.height, *src.bounds, resolution=resolution)
                    profile = src.profile.copy()
                    profile.update({'crs': dst_crs, 'transform': transform, 'width': width,
                        'height': height, 'compress': 'deflate'})
                    with rasterio.open(output_temp_path, 'w', **profile) as dst:
                        for band_idx in range(1, src.count + 1):
                            reproject(source=rasterio.band(src, band_idx),
                                destination=rasterio.band(dst, band_idx),
                                src_transform=src.transform, src_crs=src.crs,
                                dst_transform=transform, dst_crs=dst_crs,
                                dst_nodata=src.nodata, resampling=Resampling.bilinear)
                    output_path = output_temp_path
            os.replace(output_path, path)
            for temp_file in (temp_path, output_temp_path):
                if os.path.exists(temp_file): functions.safe_remove(temp_file)
            return {'status': 'ok', 'message': 'Download DEM and reprojection completed successfully.'}
        else: return {'status': 'error', 'message': 'Download DEM failed. Try again with lower resolution.'}
    except Exception as e:
        for temp_file in (os.path.join(directory, f"{key}.tif.source.tif"), os.path.join(directory, f"{key}.tif.tmp.tif")):
            if os.path.exists(temp_file):
                try: functions.safe_remove(temp_file)
                except OSError: pass
        functions.log_error('/dem_downloader', e)

def _prepare_terrain(project_name:str, dem_path:str):
    # Convert to COG
    dst_crs, base_path = "EPSG:3857", os.path.splitext(dem_path)[0]
    temp_path, cog_path = base_path + "_temp.tif", base_path + "_cog.tif"
    with rasterio.open(dem_path) as src:
        if src.crs is None:
            return {'status': 'error', 'message': "TIF file has no CRS"}
        dem = src.read(1, masked=True)
        if dem.count() == 0:
            return {"status": "error", "message": "DEM contains no valid elevation values"}
        min, max = round(float(dem.min()), 2), round(float(dem.max()), 2)
        transform, width, height = calculate_default_transform(src.crs, dst_crs, src.width, src.height, *src.bounds)
        profile = src.profile.copy()
        profile.update({"driver": "GTiff", "crs": dst_crs, "transform": transform,
            "width": width, "height": height, "compress": "LZW",
            "tiled": True, "blockxsize": 256, "blockysize": 256})
        with rasterio.open(temp_path, "w", **profile) as dst:
            reproject(source=rasterio.band(src, 1), destination=rasterio.band(dst, 1),
                src_transform=src.transform, src_crs=src.crs,
                dst_transform=transform, dst_crs=dst_crs, resampling=Resampling.bilinear)
    try: rio_copy(temp_path, cog_path, driver="COG", compress="LZW", blocksize=256)
    finally:
        if os.path.exists(temp_path): functions.safe_remove(temp_path)
    with rasterio.open(cog_path) as src:
        west, south, east, north = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    bounds = [[south, west], [north, east]]
    project_root = os.path.abspath(os.path.join(PROJECT_ROOT, project_name))
    cog_abs_path = os.path.abspath(cog_path)
    if os.path.commonpath([project_root, cog_abs_path]) != project_root:
        return {"status": "error", "message": "COG file is outside the project directory"}
    relative_path = os.path.relpath(cog_abs_path, project_root).replace(os.sep, "/")
    tile_url = f"/{project_name}/{relative_path}/{{z}}/{{x}}/{{y}}.png?v={int(os.path.getmtime(cog_abs_path))}"
    content = {"tile_url": tile_url, "bounds": bounds, 'min_max': [min, max]}
    return {'status': 'ok', 'content': content}

def prepare_terrain(project_name: str, dem_path: str):
    """One preparation at a time per DEM file (worker threads would overwrite each other's temp / COG files)."""
    with functions.path_lock(dem_path): return _prepare_terrain(project_name, dem_path)

def _stream_detector(project_name:str, folder:str, dem_name:str, threshold:int):
    try:
        directory = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, folder))
        dem_path = os.path.normpath(os.path.join(directory, f"{dem_name}.tif"))
        if not os.path.exists(dem_path):
            return {'status': 'error', 'message': f'Filled DEM file not found. Please upload DEM again.'}
        # Fill depressions
        with rasterio.open(dem_path) as src:
            dem_array, crs, nodata = src.read(1), src.crs, src.nodata
            transform, profile = src.transform, src.profile
        if nodata is None or (isinstance(nodata, (float, np.floating)) and np.isnan(nodata)):
            nodata = -9999.0
        valid_mask, nodata = np.isfinite(dem_array), float(nodata)
        if src_nodata := profile.get("nodata"): valid_mask &= dem_array != src_nodata
        dem_array = dem_array.astype(np.float32, copy=True)
        dem_array[~valid_mask] = nodata
        filled_array, flwdir_array = dem.fill_depressions(elevtn=dem_array, max_depth=-1, nodata=nodata)
        flw = pyflwdir.from_dem(filled_array, transform=transform, latlon=crs.is_geographic, nodata=nodata)
        # Create stream order
        strord_array = flw.stream_order(type='strahler')
        strord_array = np.where((strord_array>=threshold), strord_array, 0).astype(np.int16)
        NODATA_FLWDR, NODATA_BASIN, strord_name = 255, 0, f"{dem_name}_strord.tif"
        files = {f"{dem_name}_filled.tif": [filled_array, nodata, np.float32],
            strord_name: [strord_array, NODATA_BASIN, np.int16],
            f"{dem_name}_flowdir.tif": [flwdir_array, NODATA_FLWDR, np.uint8]}
        profile_writer = profile.copy()
        for file, array in files.items():
            profile_writer.update({'dtype': array[2]})
            file_path = os.path.normpath(os.path.join(directory, file))
            flow_functions.write_geotif(array[0], profile_writer, file_path, array[1])
        with rasterio.open(dem_path) as src:
            west, south, east, north = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
        bounds = [[south, west], [north, east]]
        strord_path = os.path.normpath(os.path.join(directory, strord_name))
        tile_url = f"/{project_name}/{folder}/{strord_name}/{{z}}/{{x}}/{{y}}.png?v={int(os.path.getmtime(strord_path))}"
        contents = {"tile_url": tile_url, "bounds": bounds, 'min_max': [0, 1]}
        return {'status': 'ok', 'content': contents}
    except Exception as e: functions.error('/stream_detector', e)

def stream_detector(project_name: str, folder: str, dem_name: str, threshold: int):
    """One stream extraction at a time per DEM file (writes *_filled / *_strord / *_flowdir.tif)."""
    dem_path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, folder, f"{dem_name}.tif"))
    with functions.path_lock(dem_path): return _stream_detector(project_name, folder, dem_name, threshold)

def catchment_detector(directory:str, dem_name:str, lat:float, lon:float):
    flw_path = os.path.normpath(os.path.join(directory, f"{dem_name}_flowdir.tif"))
    with rasterio.open(flw_path, "r") as src:
        flwdir, transform, crs = src.read(1), src.transform, src.crs
    flw = pyflwdir.from_array(flwdir, ftype="d8", transform=transform, latlon=crs.is_geographic, cache=True)
    point = gpd.GeoDataFrame([{'geometry': Point(lon, lat)}], crs='EPSG:4326').to_crs(crs)
    x, y = point.geometry.x[0], point.geometry.y[0]
    basin_raster = flw.basins(xy=(x, y))
    raster_shapes = shapes(basin_raster.astype("int32"), mask=basin_raster > 0, transform=transform)
    geoms = [shape(geom) for geom, value in raster_shapes if value > 0]
    catchment = gpd.GeoDataFrame(geometry=geoms, crs=crs)
    if catchment.empty: return {'status': 'error', 'message': 'No catchment found.'}
    area = round(catchment["geometry"].area.sum() / 1000000, 6)
    catchment = catchment.to_crs("EPSG:4326")
    return {'status': 'ok', 'content': json.loads(catchment.to_json()), 'area': area}

def raster_vector(raster_path:str, lookup_table:pd.DataFrame, catchment:gpd.GeoDataFrame):
    with xr.open_dataset(raster_path, engine='rasterio') as src:
        var_name = list(src.data_vars)[0]
        land = src[var_name].squeeze(drop=True).load()
        data = np.asarray(land.values)
        transform = land.rio.transform()
        crs, nodata = land.rio.crs, land.rio.nodata
    # Validate raster data
    if data.ndim != 2: raise ValueError(f"Expected a 2D raster, got shape {data.shape}")
    if not np.issubdtype(data.dtype, np.number): raise TypeError(f"Invalid raster dtype: {data.dtype}")
    # Create valid data mask
    mask = np.isfinite(data)
    if nodata is not None and not np.isnan(nodata): mask &= data != nodata
    if not mask.any(): return gpd.GeoDataFrame()
    # Convert raster to polygons
    results = ({'geometry': geom, 'properties': {'value': value}}
        for geom, value in shapes(data, mask=mask, transform=transform))
    gdf = gpd.GeoDataFrame.from_features(list(results))
    if len(gdf) == 0: return gpd.GeoDataFrame()
    gdf = gdf.set_crs(crs) # Set CRS
    gdf['value'] = gdf['value'].astype(int) # Remove nodata and convert values
    # Assign values to landcover
    gdf = gdf.merge(lookup_table, left_on='value', right_on='corine', how='left')
    gdf = gdf.rename(columns={'value': 'id'})
    # Clip to catchment
    gdf = gpd.clip(gdf, catchment)
    if gdf.crs != "EPSG:4326": gdf = gdf.to_crs("EPSG:4326")
    gdf = gdf.explode(index_parts=False)
    gdf = gdf[gdf.geometry.geom_type == 'Polygon']
    return gdf.reset_index(drop=True)

async def renew_redis_lock(lock, ttl=120, interval=30):
    while True:
        await asyncio.sleep(interval)
        try: await lock.extend(ttl, replace_ttl=True)
        except Exception: return False

def _write_forcing_meta(meta_path:str, times_utc, time_zone:str, interval:str) -> dict:
    """weather_forcing.json = period (local time) + interval of weather_forcing.nc; read by /flow_project.
    Same file and format as the download (weather_functions._write_forcing_meta)."""
    t = pd.DatetimeIndex(times_utc)
    t = t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")
    if time_zone: t = t.tz_convert(time_zone)
    t = t.tz_localize(None)
    meta = {"start": f"{t[0]:%Y-%m-%d %H:%M:%S}", "end": f"{t[-1]:%Y-%m-%d %H:%M:%S}", "interval": interval}
    tmp = meta_path + ".part"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(meta, f)
    os.replace(tmp, meta_path)
    return meta

TOA_COL = "TOA Radiation (W/m²)"                  # incoming solar radiation at the top of the atmosphere (ERA5 'tisr')
LEGACY_TOA_COL = "Longwave Radiation (W/m²)"      # old (wrong) name of the same column

def _resample_precip(precip: pd.Series, interval: str) -> pd.Series:
    """Precipitation amounts (mm per record) on the new time step, keeping the total.
    Coarser interval: amounts are summed. Finer interval: each amount is spread evenly over the steps it covers
    (before, a daily 10 mm was copied to every hour -> 240 mm)."""
    precip = precip.astype(float)
    try: step_new = pd.Timedelta(pd.tseries.frequencies.to_offset(interval))
    except (ValueError, TypeError): step_new = None                     # calendar intervals (1ME): only summing
    step_data = precip.index.to_series().diff().median() if len(precip) > 1 else None
    if step_new is None or step_data is None or pd.isna(step_data) or step_new >= step_data:
        return precip.resample(interval).sum(min_count=1)
    n = max(1, int(round(step_data / step_new)))
    index = pd.date_range(precip.index[0].floor(step_new), precip.index[-1] + step_new * (n - 1), freq=step_new)
    return (precip / n).reindex(index).ffill(limit=n - 1)

def write_forcing(directory:str, start:str, end:str, time_zone:str, interval:str, df:pd.DataFrame):
    forcing_dir = os.path.normpath(os.path.join(directory, 'forcing'))
    raw_path = os.path.normpath(os.path.join(directory, 'raw', 'dtm_raw.tif'))
    out_path = os.path.join(forcing_dir, "weather_forcing.nc")
    meta_path = os.path.splitext(out_path)[0] + ".json"
    tmp_path = out_path + ".part"
    try:
        if not os.path.exists(raw_path):
            return {'status': 'error', 'message': "Cannot find terrain data. Please process terrain first."}
        # Keep the folder: weather_forcing.nc / .json are replaced only after the new file has been written,
        # so a failed upload never leaves the scenario without forcing (or with a .json that does not match the .nc)
        os.makedirs(forcing_dir, exist_ok=True)
        df = df.rename(columns={LEGACY_TOA_COL: TOA_COL})    # tables saved before the column was renamed
        df = df.dropna(subset=['Time'])
        df['Time'] = functions.local_to_utc(df['Time'], time_zone)
        df["Time"] = pd.to_datetime(df["Time"], errors="coerce", utc=True)
        invalid_mask = df["Time"].isna()
        invalid_count = int(invalid_mask.sum())
        if invalid_count:
            error_rows = df.loc[invalid_mask].to_csv(index=False, header=False, sep=',', lineterminator='\n')
            return {'status': 'error', 'message': f"{invalid_count} rows have invalid timestamps:\n\n{error_rows}"}
        df = df.loc[df["Time"].notna()].copy()
        if df.empty:
            return {"status": "error", "message": "No valid timestamps remain after datetime conversion."}
        df = df.set_index("Time"); df.index.name = "Time"; df = df.sort_index()
        # Only the period chosen by the user (local time -> UTC, like the data)
        t0 = pd.Timestamp(functions.local_to_utc(pd.Timestamp(start).to_pydatetime(), time_zone))
        t1 = pd.Timestamp(functions.local_to_utc(pd.Timestamp(end).to_pydatetime(), time_zone))
        if t1 < t0: return {"status": "error", "message": "The end time is before the start time."}
        df = df.loc[(df.index >= t0) & (df.index <= t1)]
        if df.empty: return {"status": "error", "message": f"The CSV file has no data between {start} and {end}."}
        required_columns = ["Precipitation (mm)", "Temperature (°C)", "Shortwave Radiation (W/m²)",
            TOA_COL, "Wind Speed (m/s)", "Pressure (hPa)"]
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns: return {"status": "error", "message": f"Missing weather columns: {', '.join(missing_columns)}"}
        # Resampling
        precip_col = "Precipitation (mm)"    
        for col in df.columns: df[col] = pd.to_numeric(df[col], errors="coerce")
        if df.index.has_duplicates: df = df.groupby(level=0).mean(numeric_only=True).sort_index()
        resampled = df.resample(interval).asfreq()
        resampled = resampled.loc[resampled.index.notna()].copy()
        resampled = resampled.sort_index()
        # Interpolate numeric variables.
        numeric_cols = resampled.select_dtypes(include="number").columns
        other_cols = resampled.columns.difference(numeric_cols)
        if len(numeric_cols):
            resampled[numeric_cols] = resampled[numeric_cols].interpolate(method="time", limit_area="inside")
        if len(other_cols): resampled[other_cols] = resampled[other_cols].ffill()
        # Precipitation is an amount per time step (mm), not a state: it is summed, never interpolated or copied
        precip = _resample_precip(df[precip_col], interval)
        if len(precip.index) > len(resampled.index):           # finer interval: the last record covers more steps
            resampled = resampled.reindex(precip.index).ffill(); resampled.index.name = "Time"
        resampled[precip_col] = precip.reindex(resampled.index).fillna(0.0)     # no record = no rain
        df = resampled.ffill().bfill()          # fill the ends that interpolate(limit_area="inside") leaves empty
        df.index.name = "Time"; df = df.reset_index()
        # Create forcing nc file
        time, datasets = pd.to_datetime(df['Time'], utc=True).dt.tz_localize(None).to_numpy(dtype=np.datetime64), {}
        with rasterio.open(raw_path) as src:
            dem_array, crs = src.read(1), src.crs
            transform, nodata = src.transform, src.nodata
        mask_nan = ~np.isfinite(dem_array)
        if nodata is not None: mask_nan |= (dem_array == nodata)
        ny, nx = dem_array.shape[0], dem_array.shape[1]
        chunksizes = (1, min(256, ny), min(256, nx))
        mask_da = da.from_array(mask_nan, chunks=cast(Any, chunksizes[1:]))
        forcing = {'precip': ['Precipitation (mm)', 'mm'], 'temp': ['Temperature (°C)', 'degC'],
            'kin': ['Shortwave Radiation (W/m²)', 'W/m^2'], 'kout': [TOA_COL, 'W/m^2'],     # De Bruin: kout = TOA radiation
            'wind': ['Wind Speed (m/s)', 'm/s'], 'press_msl': ['Pressure (hPa)', 'hPa']}
        for var, (col, unit) in forcing.items():
            values = df[col].to_numpy().astype(np.float32)
            values_da = da.from_array(values, chunks=cast(Any, (24,)))
            data_3d = da.broadcast_to(values_da[:, None, None], shape=(len(values), ny, nx),)
            data_3d = da.where(mask_da[None, :, :], np.float32(0.0), data_3d,)
            datasets[var] = (('time', 'y', 'x'), data_3d, {'units': unit})
        x_coords = transform.c + (np.arange(nx) + 0.5) * transform.a
        y_coords = transform.f + (np.arange(ny) + 0.5) * transform.e
        ds_final = xr.Dataset(data_vars=datasets, coords={"time": time, "y": y_coords, "x": x_coords})
        ds_final = ds_final.rio.set_spatial_dims(x_dim="x", y_dim="y")
        ds_final = ds_final.rio.write_crs(crs, inplace=False)
        for var in datasets:
            ds_final[var].attrs["grid_mapping"] = "spatial_ref"
        # Add CRS metadata explicitly
        crs_attrs = ds_final["spatial_ref"].attrs
        ds_final.attrs["crs"] = crs.to_string()
        ds_final.attrs["spatial_ref"] = crs_attrs.get("spatial_ref", crs.to_wkt())
        ds_final["time"].encoding = {"units": "hours since 1900-01-01 00:00:00",
            "calendar": "proleptic_gregorian", "dtype": "int64",
            "zlib": True, "complevel": 4, "shuffle": True}
        encoding = {var: {"zlib": True, "complevel": 4, "shuffle": True, 
                "chunksizes": chunksizes, "_FillValue": -9999.0, "dtype": "float32"
            } for var in ds_final.data_vars}
        ds_final = ds_final.chunk({"time": 1, "y": chunksizes[1], "x": chunksizes[2]})
        if os.path.exists(tmp_path): os.remove(tmp_path)
        ds_final.to_netcdf(tmp_path, engine='netcdf4', encoding=encoding)
        os.replace(tmp_path, out_path)                     # the new forcing replaces the old one in one step
        meta = _write_forcing_meta(meta_path, df['Time'], time_zone, interval)
        legacy = os.path.join(forcing_dir, 'forcing.json')  # written by older versions, never read
        if os.path.exists(legacy): os.remove(legacy)
        return {"status": "completed", "message": f"Weather forcing data saved successfully "
            f"({meta['start']} -> {meta['end']}, {len(df)} steps of {interval})."}
    except Exception as e: functions.error('/write_forcing', e)
    finally:
        if os.path.exists(tmp_path):
            try: os.remove(tmp_path)
            except OSError: pass

def fill_point_gaps(df):
    df = df.astype("float64")
    if not df.isna().any().any(): return df
    if {"ws", "wd"} <= set(df.columns):
        wd = np.radians(df["wd"]); u, v = -df["ws"] * np.sin(wd), -df["ws"] * np.cos(wd)
        u, v = u.interpolate(limit_direction="both"), v.interpolate(limit_direction="both")
        df["ws"] = np.hypot(u, v)
        df["wd"] = (np.degrees(np.arctan2(-u, -v)) + 360.0) % 360.0
    return df.interpolate(limit_direction="both")

def point_table(df, hours, lat, lon, columns, h_src, h_site, logger):
    df = fill_point_gaps(df)
    t_k = df["t_k"].astype(float)
    rh = df["rh"].clip(1e-3, 1.0).astype(float)
    if h_site is not None and h_src is not None:
        t_c = t_k - 273.15
        a = np.log(rh) + 17.67 * t_c / (t_c + 243.5)
        td_k = 243.5 * a / (17.67 - a) + 273.15
        corr = era5_function.apply_elevation_correction(
            pd.DataFrame({"t2m": t_k, "d2m": td_k}, index=df.index), h_src, h_site, logger)
        t_k = corr["t2m"]
        es = weather_functions._magnus_es
        rh = (es(corr["d2m"] - 273.15) / es(t_k - 273.15)).clip(0, 1)
    out = pd.DataFrame(index=hours)
    makers = {"t2m": lambda: t_k - 273.15, "tp": lambda: df["precip_mm"].clip(lower=0),
        "wind_speed": lambda: df["ws"], "wind_direction": lambda: df["wd"] % 360.0,
        "ssrd": lambda: df["sw_wm2"].clip(lower=0),
        "tisr": lambda: pd.Series(weather_functions.toa_hourly(
            hours, np.array([[lat]]), np.array([[lon]]))[:, 0, 0] / 3600.0, index=hours),
        "msl": lambda: df["msl_pa"] / 100.0,
        "tcc": lambda: (df["cloud"] * 100.0).clip(0, 100), "rh": lambda: rh * 100.0}
    for c in columns: out[c] = makers[c]()
    return out.round(4)

def other_weather_downloader(source:str, key:str, directory:str, processes:dict, key_process:dict,
    vars:dict, rh:bool, lat:float, lon:float, start:str, end:str, time_zone:str, log_file:str, 
    elevation=None, auto_elevation=True, elevation_correction=True, workers=6, om_model=None):
    log_dir = os.path.join(directory, "logs"); os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, os.path.basename(log_file))
    try:
        if os.path.exists(log_path): os.remove(log_path)
    except OSError: pass
    logger = flow_functions.setup_logger(f"point.{key_process}", log_path)
    csv_path = os.path.normpath(os.path.join(directory, f"{key}.csv"))
    tmp_csv, cache_dir, success = csv_path + ".part",  None, False
    try:
        era5_function.set_status(processes, key_process, "running", f"Point download started ({source}).")
        era5_function.check_cancel(processes, key_process)
        if source not in constants.POINT_SOURCES: 
            raise era5_function.ERA5Error(f"Unknown source '{source}'. Use: {', '.join(constants.POINT_SOURCES)}")
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 360): 
            raise era5_function.ERA5Error(f"Invalid location: lat={lat}, lon={lon}")
        start_time = pd.Timestamp(functions.local_to_utc(start, time_zone))
        end_time = pd.Timestamp(functions.local_to_utc(end, time_zone))
        start_time = start_time.tz_convert("UTC").tz_localize(None) if start_time.tzinfo else start_time
        end_time = end_time.tz_convert("UTC").tz_localize(None) if end_time.tzinfo else end_time
        weather_functions.validate_request(source, None, start_time.to_pydatetime(), end_time.to_pydatetime())
        hours = weather_functions.hours_range(start_time, end_time)
        if len(hours) == 0: raise era5_function.ERA5Error("No full hour in the requested time range.")
        selected = [constants.POINT_ALIASES.get(v, v) for v in (vars or [])]
        unknown = [v for v in selected if v not in constants.VARIABLES]
        if unknown: logger.warning(f"Ignoring unknown variables: {unknown}")
        columns = list(dict.fromkeys(constants.VARIABLES[v] for v in selected if v in constants.VARIABLES))
        if not columns: raise era5_function.ERA5Error("Please select at least one variable.")
        label = constants.SOURCES[source]["label"]
        logger.info(f"Source: {label} | location lat={lat}, lon={lon}")
        logger.info(f"Local: {start} -> {end} ({time_zone}) | UTC: {hours[0]} -> {hours[-1]} ({len(hours)} hours)")
        logger.info(f"Variables: {', '.join(columns)}"); h_site = None
        columns = list(dict.fromkeys(constants.VARIABLES[v] for v in selected if v in constants.VARIABLES))
        if rh: columns = ["rh"] + [c for c in columns if c != "rh"]
        if not columns: raise era5_function.ERA5Error("Please select at least one variable.")
        if elevation_correction and {"t2m", "rh"} & set(columns):
            h_site = era5_function.elevation_detector(["t2m"], lat, lon, elevation, auto_elevation, logger)
        logger.info("=" * 100)
        if source == "open-meteo":
            df, h_src, cell = weather_functions.open_meteo_point(lat, lon, hours, logger, processes, key_process, model=om_model)
            logger.info(f"Open-Meteo grid cell ({cell[0]}, {cell[1]}), terrain {h_src} m. Free use is non-commercial only.")
        else:
            cache_dir = os.path.join(directory, f"metpoint_cache_{weather_functions.short_hash([round(lat, 3), round(lon, 3)])}")
            df, h_src, cell = weather_functions.met_nordic_point(lat, lon, hours, logger, processes, key_process, cache_dir, workers)
        era5_function.check_cancel(processes, key_process)
        era5_function.set_status(processes, key_process, "running", "Processing data...")
        if df.isna().all().all(): raise era5_function.ERA5Error("No data in the requested time range.")
        if h_site is not None and h_src is None: logger.warning("Source terrain height unknown -> no elevation correction.")
        out = point_table(df, hours, lat, lon, columns, h_src, h_site, logger)
        out.index = functions.utc_to_local(out.index.tz_localize("UTC"), time_zone)
        out.index.name = "Time"; era5_function.check_cancel(processes, key_process)
        out.reset_index().to_csv(tmp_csv, index=False); os.replace(tmp_csv, csv_path); success = True
        logger.info(f"Final table: {out.shape[0]} rows x {out.shape[1]} columns")
        logger.info(f"Saved CSV to: {csv_path}"); logger.info("=" * 70)
        logger.info("Weather download completed successfully.")
        era5_function.set_status(processes, key_process, "finished", f"Weather download completed successfully ({label}).\n\n")
    except era5_function.DownloadCancelled:
        logger.info("=" * 70); logger.info("Download cancelled by user. No data was saved.")
        era5_function.set_status(processes, key_process, "failed", "Download cancelled by user.", cancelled=True)
    except era5_function.ERA5Error as e:
        logger.error(f"FAILED: {e}")
        era5_function.set_status(processes, key_process, "failed", str(e))
    except Exception as e:
        logger.error("Point download failed:\n" + traceback.format_exc())
        era5_function.set_status(processes, key_process, "failed", str(e))
    finally:
        if os.path.exists(tmp_csv):
            try: os.remove(tmp_csv)
            except OSError: pass
        if success and cache_dir: shutil.rmtree(cache_dir, ignore_errors=True)
        for h in logger.handlers[:]:
            try: h.flush(); h.close()
            except Exception: pass
            logger.removeHandler(h)