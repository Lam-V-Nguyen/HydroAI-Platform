import os, re, asyncio, shutil, tempfile, json
from fastapi import APIRouter, Request, Depends, UploadFile, File
from fastapi.responses import JSONResponse
from services import functions, constants
from config import PROJECT_ROOT, SOURCE_BACKEND
import numpy as np, xarray as xr
from datetime import datetime, timezone, timedelta

router = APIRouter()

# Get parameters for an existing scenario
@router.post("/get_scenario")
def get_scenario(body: dict = Depends(functions.json_body), user=Depends(functions.basic_auth)):
    try:
        name, time_zone = body.get('projectName'), body.get('timeZone')
        project_name, _ = functions.project_definer(name, user)
        project_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name))
        in_dir = os.path.normpath(os.path.join(project_dir, "input"))
        mdu_path = os.path.normpath(os.path.join(in_dir, "FlowFM.mdu"))
        default_data = {"avgLat": "", "avgLon": "", "gridPath": "", "nLayers": "10", "startDate": "", "stopDate": "",
            "obsPointTable": [], "crossSectionTable": [], "crossSectionName": "", "boundaryTable": [], "weatherPath": [],
            "userTimestepDate": "0", "userTimestepTime": "00:10:00", "nodalTimestepDate": "0", 
            "nodalTimestepTime": "00:10:00", "wqIntervalDate": "0", "wqIntervalTime": "06:00:00",
            "wqStart": "", "wqStop": "", "hisIntervalDate": "0", "hisIntervalTime": "06:00:00", 
            "hisStart": "", "hisStop": "", "mapIntervalDate": "0", "mapIntervalTime": "06:00:00", 
            "mapStart": "", "mapStop": "", "statisticDate": "1", "statisticTime": "00:00:00", 
            "timingDate": "1", "timingTime": "00:00:00", "initWaterLevel": "0.0", "initSalinity": "0.02", 
            "initTemperature": "3.0", "weatherName": "", "meteoName": "", "weatherType": "", "meteoPath": [],
            "processSalinity": "1", "processTemperature": "5"}
        if os.path.exists(mdu_path):
            ref_date: datetime | None = None
            start_sim: datetime | None = None
            end_sim: datetime | None = None
            data = default_data.copy()
            with open(mdu_path, 'r', encoding=functions.encoding_detect(mdu_path)) as f:
                for raw_line in f:
                    line = raw_line.split("#")[0].strip()
                    if line.startswith('AngLat'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["avgLat"] = parts[1].strip()
                    elif line.startswith('AngLon'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["avgLon"] = parts[1].strip()
                    elif line.startswith('NetFile'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data['gridPath'] = parts[1].strip()
                        else: data['gridPath'] = ''
                    elif line.startswith('Kmx'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["nLayers"] = parts[1].strip()
                    elif line.startswith('RefDate'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            ref_date = datetime.strptime(parts[1].strip(), "%Y%m%d").replace(tzinfo=timezone.utc)
                        else: return JSONResponse({"status": 'error', "message": "No reference date detected. Please check the scenario again."})
                    elif line.startswith('TStart'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            if ref_date is None: raise ValueError("ref_date not set")
                            start_sim = ref_date + timedelta(seconds=float(parts[1].strip()))
                            data["startDate"] = functions.utc_to_local(start_sim, time_zone)
                        else: return JSONResponse({"status": 'error', "message": "No start time detected. Please check the scenario again."})
                    elif line.startswith('TStop'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            if ref_date is None: raise ValueError("ref_date not set")
                            end_sim = ref_date + timedelta(seconds=float(parts[1].strip()))
                            data["stopDate"] = functions.utc_to_local(end_sim, time_zone)
                        else: return JSONResponse({"status": 'error', "message": "No end time detected. Please check the scenario again."})
                    elif line.startswith('ObsFile'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        obs_path = os.path.normpath(os.path.join(in_dir, parts[1])) if len(parts) == 2 else ''
                        if obs_path and os.path.exists(obs_path):
                            with open(obs_path, 'r', encoding=functions.encoding_detect(obs_path)) as f:
                                lines = f.readlines()
                            data["obsPointTable"] = [[z.replace("'", ""), y, x] 
                                for x, y, z in [line.split() for line in lines if len(line.split()) == 3]]
                    elif line.startswith('CrsFile'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        crs_path = os.path.normpath(os.path.join(in_dir, parts[1])) if len(parts) == 2 else ''
                        if crs_path and os.path.exists(crs_path):
                            with open(crs_path, 'r', encoding=functions.encoding_detect(crs_path)) as f:
                                lines = f.readlines()
                            data["crossSectionTable"] = [[z, y, x] 
                                for x, y, z in [line.split() for line in lines if len(line.split()) == 3]]
                            # Name of the cross-section set: 1st line of the .pli (else the file name without _crs.pli).
                            # Without it the page could not save the cross-sections again (CrsFile became empty).
                            first = lines[0].strip() if lines else ''
                            data["crossSectionName"] = first if first and len(first.split()) == 1 else \
                                re.sub(r'_crs\.pli$', '', parts[1], flags=re.I)
                    elif line.startswith('ExtForceFileNew'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            boundary_path = os.path.normpath(os.path.join(in_dir, parts[1].strip()))
                            boundary, boundary_names, forcing = [], [], []
                            with open(boundary_path, 'r', encoding=functions.encoding_detect(boundary_path)) as f:
                                for line1 in f:
                                    if line1.strip().startswith('locationFile'):
                                        loc = line1.split("=", 1)[1].strip() if "=" in line1 else ''
                                        if loc and loc not in boundary_names:
                                            file_path = os.path.normpath(os.path.join(in_dir, loc))
                                            with open(file_path, 'r', encoding=functions.encoding_detect(file_path)) as f:
                                                line_files = f.readlines()
                                            boundary.append([[z, y, x] for x, y, z in [line.split() for line in line_files if len(line.split()) == 3]])
                                            boundary_names.append(loc)
                                    elif line1.strip().startswith('forcingFile'):
                                        parts = line1.split("=")
                                        if len(parts) >= 2 and parts[1] not in forcing: forcing.append(parts[1])
                            data["boundaryTable"] = [row for rows in boundary for row in rows]
                    elif line.startswith('DtUser'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            values = functions.seconds_datetime(int(functions.parse_float(parts[1])))
                            data["userTimestepDate"], data["userTimestepTime"] = values[0], values[1]
                    elif line.startswith('DtNodal'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            values = functions.seconds_datetime(int(functions.parse_float(parts[1])))
                            data["nodalTimestepDate"], data["nodalTimestepTime"] = values[0], values[1]
                    elif line.startswith('WaqInterval'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            interval_str = parts[1].strip()
                            temp_parts = interval_str.split(" ")
                            seconds = functions.parse_float(temp_parts[0])
                            values = functions.seconds_datetime(int(round(seconds)))
                            data["wqIntervalDate"], data["wqIntervalTime"] = values[0], values[1]
                            if start_sim is not None:
                                data["wqStart"] = functions.utc_to_local(start_sim, time_zone)
                            if end_sim is not None:
                                data["wqStop"] = functions.utc_to_local(end_sim, time_zone)
                            if len(temp_parts) >= 2 and ref_date is not None:
                                temp_start = float(temp_parts[1].strip())
                                start = ref_date + timedelta(seconds=temp_start)
                                data["wqStart"] = functions.utc_to_local(start, time_zone)
                                if len(temp_parts) == 3:
                                    temp_stop = float(temp_parts[2].strip())
                                    end = ref_date + timedelta(seconds=temp_stop)
                                    data["wqStop"] = functions.utc_to_local(end, time_zone)
                    elif line.startswith('HisInterval'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            interval_str = parts[1].strip()
                            temp_parts = interval_str.split(" ")
                            seconds = functions.parse_float(temp_parts[0])
                            values = functions.seconds_datetime(int(round(seconds)))
                            data["hisIntervalDate"], data["hisIntervalTime"] = values[0], values[1]
                            if start_sim is not None:
                                data["hisStart"] = functions.utc_to_local(start_sim, time_zone)
                            if end_sim is not None:
                                data["hisStop"] = functions.utc_to_local(end_sim, time_zone)
                            if len(temp_parts) >= 2 and ref_date is not None:
                                temp_start = float(temp_parts[1].strip())
                                start = ref_date + timedelta(seconds=temp_start)
                                data["hisStart"] = functions.utc_to_local(start, time_zone)
                                if len(temp_parts) == 3:
                                    temp_stop = float(temp_parts[2].strip())
                                    end = ref_date + timedelta(seconds=temp_stop)
                                    data["hisStop"] = functions.utc_to_local(end, time_zone)
                    elif line.startswith('MapInterval'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            interval_str = parts[1].strip()
                            temp_parts = interval_str.split(" ")
                            seconds = functions.parse_float(temp_parts[0])
                            values = functions.seconds_datetime(int(round(seconds)))
                            data["mapIntervalDate"], data["mapIntervalTime"] = values[0], values[1]
                            if start_sim is not None:
                                data["mapStart"] = functions.utc_to_local(start_sim, time_zone)
                            if end_sim is not None:  
                                data["mapStop"] = functions.utc_to_local(end_sim, time_zone)
                            if len(temp_parts) >= 2 and ref_date is not None:
                                temp_start = float(temp_parts[1].strip())
                                start = ref_date + timedelta(seconds=temp_start)
                                data["mapStart"] = functions.utc_to_local(start, time_zone)
                                if len(temp_parts) == 3:
                                    temp_stop = float(temp_parts[2].strip())
                                    end = ref_date + timedelta(seconds=temp_stop)
                                    data["mapStop"] = functions.utc_to_local(end, time_zone)
                    elif line.startswith('StatsInterval'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            interval_str = parts[1].strip()
                            temp_parts = interval_str.split(" ")
                            seconds = functions.parse_float(temp_parts[0])
                            values = functions.seconds_datetime(int(round(seconds)))
                            data["statisticDate"], data["statisticTime"] = values[0], values[1]
                            if start_sim is not None:
                                data["statisticStart"] = functions.utc_to_local(start_sim, time_zone)
                            if end_sim is not None:    
                                data["statisticStop"] = functions.utc_to_local(end_sim, time_zone)
                            if len(temp_parts) >= 2 and ref_date is not None:
                                temp_start = float(temp_parts[1].strip())
                                start = ref_date + timedelta(seconds=temp_start)
                                data["statisticStart"] = functions.utc_to_local(start, time_zone)
                                if len(temp_parts) == 3:
                                    temp_stop = float(temp_parts[2].strip())
                                    end = ref_date + timedelta(seconds=temp_stop)
                                    data["statisticStop"] = functions.utc_to_local(end, time_zone)
                    elif line.startswith('TimingsInterval'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2:
                            values = functions.seconds_datetime(int(functions.parse_float(parts[1])))
                            data["timingDate"], data["timingTime"] = values[0], values[1]
                    elif line.startswith('WaterLevIni'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["initWaterLevel"] = parts[1].strip()
                    elif line.startswith('InitialSalinity'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["initSalinity"] = parts[1].strip()
                    elif line.startswith('InitialTemperature'):
                        parts = [p.strip() for p in line.split("=") if p.strip()]
                        if len(parts) == 2: data["initTemperature"] = parts[1].strip()
                    elif re.match(r'^(Salinity|Temperature)\s*=', line):     # process switches (not initial values)
                        key, value = [p.strip() for p in line.split("=", 1)]
                        data["processSalinity" if key == 'Salinity' else "processTemperature"] = value
                # Scenarios saved while the cross-section name was not restored have 'CrsFile =' empty in the MDU, but the
                # *_crs.pli file is still in the input folder -> show it again (saving the scenario writes CrsFile back)
                if not data["crossSectionTable"]:
                    crs_files = sorted(p for p in os.listdir(in_dir) if p.lower().endswith('_crs.pli'))
                    if crs_files:
                        with open(os.path.join(in_dir, crs_files[0]), 'r', encoding=functions.encoding_detect(os.path.join(in_dir, crs_files[0]))) as f:
                            lines = f.readlines()
                        data["crossSectionTable"] = [[z, y, x] for x, y, z in [ln.split() for ln in lines if len(ln.split()) == 3]]
                        first = lines[0].strip() if lines else ''
                        data["crossSectionName"] = first if first and len(first.split()) == 1 else crs_files[0][:-len('_crs.pli')]
            # Get weather files
            weather_path = os.path.normpath(os.path.join(in_dir, "FlowFM.ext"))
            if not os.path.exists(weather_path): 
                return JSONResponse({"status": 'error', "message": "No weather data detected. Please check the scenario again."})
            with open(weather_path, 'r', encoding=functions.encoding_detect(weather_path)) as f:
                content = f.read()
            blocks, variables = re.split(r'\n\s*\n', content.strip()), ''
            for block in blocks:
                params = {}
                for line in block.splitlines():
                    if '=' not in line: continue
                    key, value = line.split('=', 1)
                    params[key.strip()] = value.strip()
                if (params.get('FILETYPE') == '2' and params.get('OPERAND') == '+'):
                    data["weatherName"] = params.get('FILENAME', '')
                if (params.get('FILENAME') == 'FlowFM_meteo.tim'):
                    data["meteoName"] = params.get('FILENAME', '')
                    variables = params.get('QUANTITY', '')
            if data["meteoName"] == '': 
                return JSONResponse({"status": 'error', "message": "No meteorological parameter detected.\nPlease check the scenario again."})
            if variables == 'humidity_airtemperature_cloudiness':
                headers = ['Humidity (%)', 'Air Temperature (°C)', 'Cloud Coverage (%)']
            else: headers = [x.strip() for x in variables.split('_')]
            data["meteoPath"], meteos = [], []
            meteo_path = os.path.normpath(os.path.join(in_dir, data["meteoName"]))
            if os.path.exists(meteo_path):
                with open(meteo_path, 'r', encoding=functions.encoding_detect(meteo_path)) as f:
                    lines = f.readlines()
                for line in lines:
                    temp = line.strip().split()
                    if not temp: continue                     # empty line (e.g. at the end of the file)
                    if ref_date is None: raise ValueError("ref_date is not set")
                    val = ref_date + timedelta(seconds=float(temp[0].strip())*60.0)
                    temp[0] = functions.utc_to_local(val, time_zone)
                    meteos.append(temp)
                data["meteoPath"] = meteos
            headers.insert(0, 'Time')
            data["meteoPath"].insert(0, headers)
            if data["weatherName"] == '': 
                return JSONResponse({"status": 'error', "message": "No weather parameter detected. Please check the scenario again."})
            data["weatherPath"], weathers, data["weatherType"] = '', [], ''
            weather_path = os.path.normpath(os.path.join(in_dir, data["weatherName"]))
            if os.path.exists(weather_path):
                with open(weather_path, 'r', encoding=functions.encoding_detect(weather_path)) as f:
                    lines = f.readlines()
                temp: list[str] = []
                for line in lines:
                    line = line.replace("\n", "")
                    if not line.strip(): continue
                    temp = line.strip().split()
                    if ref_date is None: raise ValueError("ref_date is not set")
                    val = ref_date + timedelta(seconds=float(temp[0].strip())*60.0)
                    temp[0] = functions.utc_to_local(val, time_zone)
                    weathers.append(temp)
                if len(temp) == 3: data["weatherType"] = "wind-magnitude-direction"
                data["weatherPath"] = weathers
            return JSONResponse({"status": 'ok', "content": data})
        else: return JSONResponse({"status": 'new', "content": default_data})
    except Exception as e: functions.error('/get_scenario', f"{str(e)}\nConsider running the scenario again.")

# Get list of source from .ext file
@router.post("/init_source")
def init_source(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    path, key = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input", "FlowFM.ext")), body.get('key')
    if os.path.exists(path):
        with open(path, 'r', encoding=functions.encoding_detect(path)) as f:
            content = f.read()
        parts = re.split(r'\n\s*\n', content)
        parts = [p.strip() for p in parts if p.strip()]
        if len(parts) == 0: 
            os.remove(path)
            return JSONResponse({"status": 'error', "content": [], "type": []})
        lts = []
        for p in parts:
            if m := re.search(r'FILENAME=(.+?)\.pli', p): lts.append(m.group(1))
        if len(lts) == 0: return JSONResponse({"status": 'error', "content": [], "type": []})        
        if not key == '':
            check = [i[0] for i in key]
            item_remove = [p for p in lts if p not in check]
            if len(item_remove) > 0:
                item_remove = item_remove[0]
                temp_path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
                for part in list(parts):                      # copy: parts is changed inside the loop
                    if f'FILENAME={item_remove}.pli' in part:   # exact name: 'river1' must not match 'river10'
                        parts.remove(part)
                        pli_path = os.path.normpath(os.path.join(temp_path, f"{item_remove}.pli"))
                        tim_path = os.path.normpath(os.path.join(temp_path, f"{item_remove}.tim"))
                        src_path = os.path.normpath(os.path.join(temp_path, f"{item_remove}.src"))
                        for fp in (pli_path, tim_path, src_path):
                            if os.path.exists(fp): os.remove(fp)
            with open(path, 'w', encoding=functions.encoding_detect(path)) as file:
                joined_parts = '\n\n'.join(parts)
                file.write(f"\n{joined_parts}\n")
        status, data, type, points, in_dir = 'ok', [], [], [], os.path.dirname(path)
        for part in parts:
            if 'QUANTITY=discharge_salinity_temperature_sorsin' in part:
                match = re.search(r'FILENAME=(.+?)\.pli', part)
                if match:
                    data.append(match.group(1))
                    type.append('discharge_salinity_temperature_sorsin')
                    lat_lon = _pli_point(os.path.join(in_dir, f"{match.group(1)}.pli"))
                    if lat_lon: points.append([match.group(1), *lat_lon])
    else: status, data, type, points = 'error', [], [], []
    return JSONResponse({"status": status, "content": data, "type": type, "points": points})

def _pli_point(pli_path: str) -> list | None:
    """Coordinates [lat, lon] of the first point in the .pli file (line 3: 'lon  lat')."""
    if not os.path.exists(pli_path): return None
    try:
        with open(pli_path, 'r', encoding=functions.encoding_detect(pli_path)) as f:
            lines = [ln.split() for ln in f if ln.strip()]
        lon, lat = float(lines[2][0]), float(lines[2][1])
        return [lat, lon]
    except (IndexError, ValueError): return None

# Update boundary conditions
@router.post("/update_boundary")
def update_boundary(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        subBoundaryName, time_zone = body.get('subBoundaryName'), body.get('timeZone')
        boundary_name, data_boundary = body.get('boundaryName'), body.get('boundaryData')
        boundary_type, data_sub = body.get('boundaryType'), body.get('subBoundaryData')
        if boundary_type == 'Contaminant': unit = '-'; quantity = 'tracerbndContaminant'
        else: unit = 'm'; quantity = 'waterlevelbnd'
        # Parse date
        config = {'sub_boundary': subBoundaryName, 'boundary_type': quantity, 
            'unit': unit, 'ref_date': '1970-01-01 00:00:00'}
        temp_file = os.path.normpath(os.path.join(SOURCE_BACKEND, 'templates', 'hyd', 'BC.bc'))
        temp, bc = [], [boundary_name]
        for row in data_sub:
            time = functions.local_to_utc(row[0], time_zone)
            row[0] = float(time.timestamp()); temp.append(row)
        lines = [f"{float(x)}  {y}" for x, y in temp]
        config['data'] = '\n'.join(lines)
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        # Write new format boundary file (*_bnd.ext)
        ext_path = os.path.normpath(os.path.join(path, "FlowFM_bnd.ext"))
        file_content = '[boundary]\n' + f'quantity={quantity}\n' + \
            f'locationFile={boundary_name}.pli\n' + f'forcingFile={boundary_type}.bc'
        if os.path.exists(ext_path):
            with open(ext_path, encoding=functions.encoding_detect(ext_path)) as f:
                content = f.read()
            parts = re.split(r'(?=\[boundary\])', content)
            parts = [p.strip() for p in parts if p.strip()]
            if (any(boundary_type in part for part in parts)): 
                index = parts.index([part for part in parts if boundary_type in part][0])
                parts[index] = file_content
            else: parts.append(file_content)
            with open(ext_path, 'w', encoding=functions.encoding_detect(ext_path)) as file:
                joined_parts = '\n\n'.join(parts)
                file.write(f"\n{joined_parts}\n"); file.flush(); os.fsync(file.fileno())
        else:   
            with open(ext_path, 'w', encoding=functions.encoding_detect(ext_path)) as file:
                file.write(f"\n{file_content}\n"); file.flush(); os.fsync(file.fileno())
        # Write boundary file (*.pli)
        boundary_file = os.path.normpath(os.path.join(path, f"{boundary_name}.pli"))
        bc.append(f'    {len(data_boundary)}    2')
        for row in data_boundary:
            temp = f'{row[2]}    {row[1]}    {row[0]}'
            bc.append(temp)
        with open(boundary_file, 'w', encoding=functions.encoding_detect(boundary_file)) as file:
            file.write('\n'.join(bc)); file.flush(); os.fsync(file.fileno())
        # Write boundary conditions file
        file_path = os.path.normpath(os.path.join(path, f"{boundary_type}.bc"))
        update_content = functions.fileWriter(temp_file, config)
        if os.path.exists(file_path):
            with open(file_path, encoding=functions.encoding_detect(file_path)) as f:
                content = f.read()
            parts = re.split(r'(?=\[forcing\])', content)  # Split the file content
            parts = [p.strip() for p in parts if p.strip()]  # Remove empty parts
            name_re = re.compile(rf'^\s*Name\s*=\s*{re.escape(subBoundaryName)}\s*$', re.M)
            found = [i for i, part in enumerate(parts) if name_re.search(part)]
            if found: parts[found[0]] = update_content
            else: parts.append(update_content)
            with open(file_path, 'w', encoding=functions.encoding_detect(file_path)) as file:
                joined_parts = '\n\n'.join(parts); file.write(joined_parts)
                file.flush(); os.fsync(file.fileno())
        else:
            file_content = functions.fileWriter(temp_file, config)
            with open(file_path, 'w', encoding=functions.encoding_detect(file_path)) as file:
                file.write(file_content + '\n'); file.flush(); os.fsync(file.fileno())
        return JSONResponse({"status": 'ok', "message": f"Saved successfully: 'Sub-boundary: {subBoundaryName} - Type: {boundary_type}'."})
    except Exception as e: functions.error('/update_boundary', e)

# Time unit of a .bc forcing block: 'Unit = <seconds|minutes|hours|days> since <yyyy-mm-dd>[ hh:mm[:ss]]'
_BC_TIME_UNIT = re.compile(r'^(seconds|minutes|hours|days)\s+since\s+(\d{4}-\d{1,2}-\d{1,2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?))?', re.I)
_UNIT_SECONDS = {'seconds': 1, 'minutes': 60, 'hours': 3600, 'days': 86400}

def _read_bc_forcing(path: str, name: str, default_ref: datetime | None = None) -> list[tuple[datetime, str]]:
    """[(UTC time, value)] of the [forcing] block 'Name = <name>' (exact name: 'B_1' does not match 'B_10').
    Times use the block's own 'Unit = ... since ...'; default_ref (MDU RefDate, seconds) only if it has none."""
    rows, inside, origin, scale = [], False, None, 1
    with open(path, 'r', encoding=functions.encoding_detect(path)) as f:
        for raw in f:
            line = raw.split('#', 1)[0].strip()
            if not line: continue
            if line.startswith('['):                       # next block: the one asked for is complete
                if inside: break
                continue
            if '=' in line:
                key, value = [p.strip() for p in line.split('=', 1)]
                key = key.lower()
                if key == 'name': inside = (value == name)
                elif inside and key == 'unit' and (m := _BC_TIME_UNIT.match(value)):
                    scale = _UNIT_SECONDS[m.group(1).lower()]
                    origin = datetime.fromisoformat(f"{m.group(2)} {m.group(3) or '00:00:00'}").replace(tzinfo=timezone.utc)
                continue
            if not inside: continue
            parts = line.split()
            if len(parts) < 2: continue
            try: t = float(parts[0]); float(parts[1])
            except ValueError: continue
            base = origin or default_ref
            if base is None: raise ValueError(f"No time unit ('Unit = ... since ...') for '{name}' in {os.path.basename(path)}")
            rows.append((base + timedelta(seconds=t * scale), parts[1]))
    return rows

# Get boundary properties
@router.post("/get_boundary_params")
def get_boundary_params(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        boundary_name, boundary_type = body.get('boundaryName'), body.get('boundaryType')
        time_zone = body.get('timeZone')
        if boundary_type not in ('WaterLevel', 'Contaminant'): return JSONResponse({"status": 'new'})
        input_dir = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        type_path = os.path.normpath(os.path.join(input_dir, f"{boundary_type}.bc"))
        if not os.path.exists(type_path): return JSONResponse({"status": 'new'})
        # MDU RefDate: only a fallback for old .bc files without 'Unit = ... since ...'
        ref_date, mdu_path = None, os.path.join(input_dir, "FlowFM.mdu")
        if os.path.exists(mdu_path):
            with open(mdu_path, 'r', encoding=functions.encoding_detect(mdu_path)) as f:
                for raw_line in f:
                    m = re.match(r'^\s*RefDate\s*=\s*(\d{8})', raw_line)
                    if m: ref_date = datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=timezone.utc); break
        rows = _read_bc_forcing(type_path, boundary_name, ref_date)
        if not rows: return JSONResponse({"status": 'new'})
        content = [[functions.utc_to_local(t, time_zone), v] for t, v in rows]
        return JSONResponse({"status": 'ok', "content": content})
    except Exception as e: functions.error('/get_boundary_params', e)

# Check boundary conditions
@router.post("/check_condition")
def check_condition(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    project_name, _ = functions.project_definer(body.get('projectName'), user)
    path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
    status, ext_path = 'error', os.path.normpath(os.path.join(path, body.get('forceName')))
    if os.path.exists(ext_path): status = 'ok'
    return JSONResponse({"status": status})
   
# View boundary conditions
@router.post("/view_boundary")
def view_boundary(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        # Read file
        path = os.path.normpath(os.path.join(path, f"{body.get('boundaryType')}.bc"))
        with open(path, 'r', encoding=functions.encoding_detect(path)) as f:
            data = ''.join(f.readlines())
        return JSONResponse({"status": 'ok', "content": data})
    except FileNotFoundError:
        return JSONResponse({"status": 'error', "message": '- No boundary condition found.\n- Boundary is not created yet.'})
    except Exception as e: functions.error('/view_boundary', e)

# Delete boundary conditions
@router.post("/delete_boundary")
def delete_boundary(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        message = "Deleted boundary conditions.\n"
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        water_lelvel_path = os.path.normpath(os.path.join(path, "WaterLevel.bc"))
        contaminant_path = os.path.normpath(os.path.join(path, "Contaminant.bc"))
        ext_path = os.path.normpath(os.path.join(path, "FlowFM_bnd.ext"))
        # Delete file
        for boundary in body.get('boundaryName'):
            boundary_path = os.path.normpath(os.path.join(path, f"{boundary}.pli"))
            if os.path.exists(boundary_path):
                os.remove(boundary_path)
                message += f"- Deleted successfully: {boundary}.pli.\n"
        if os.path.exists(ext_path):
            os.remove(ext_path)
            message += "- Deleted successfully: FlowFM_bnd.ext.\n"
        if os.path.exists(water_lelvel_path):
            os.remove(water_lelvel_path)
            message += "- Deleted successfully: WaterLevel.bc.\n"
        if os.path.exists(contaminant_path):
            os.remove(contaminant_path)
            message += "- Deleted successfully: Contaminant.bc."
        return JSONResponse({"status": 'ok', "message": message})
    except Exception as e: functions.error('/delete_boundary', e)

# Save source to CSV file
@router.post("/save_source")
async def save_source(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        lat, lon, BCCheck = body.get('lat'), body.get('lon'), body.get('BC')
        data, source_name = body.get('data'), body.get('nameSource')
        redis, time_zone = request.app.state.redis, body.get('timeZone')
        lock = redis.lock(f"{project_name}:save_source:{source_name}", timeout=10)
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))        
        async with lock:
            os.makedirs(path, exist_ok=True)
            # Safety net: a source outside the grid is silently dropped by D-Flow FM -> move it into the grid
            lon, lat, note = functions.source_in_grid(path, lon, lat, body.get('minDepth'))
            update_content = 'QUANTITY=discharge_salinity_temperature_sorsin\n' + \
                f'FILENAME={source_name}.pli\n' + 'FILETYPE=9\n' + 'METHOD=1\n' + 'OPERAND=O'
            # Write old format boundary file (*.ext)
            ext_path = os.path.normpath(os.path.join(path, "FlowFM.ext"))
            if os.path.exists(ext_path):
                with open(ext_path, 'r', encoding=functions.encoding_detect(ext_path)) as f:
                    content = f.read()
                blocks = re.split(r'\n\s*\n', content)
                blocks = [p.strip() for p in blocks if p.strip()]
                updated = False
                for i, block in enumerate(blocks):
                    if f'FILENAME={source_name}.pli' in block:
                        blocks[i] = update_content; updated = True; break
                if not updated: blocks.append(update_content)
                new_content = '\n\n'.join(blocks)
            else: new_content = f"\n{update_content}\n"
            with open(ext_path, 'w', encoding=functions.encoding_detect(ext_path)) as f:
                f.write(new_content.strip() + "\n")
            # Write .pli file
            pli_path = os.path.normpath(os.path.join(path, f"{source_name}.pli"))
            with open(pli_path, 'w', encoding=functions.encoding_detect(pli_path)) as f:
                f.write(f'{source_name}\n')
                f.write('    1    2\n')
                f.write(f"{lon}  {lat}\n")
            # Write <source>.src (all columns: minutes, Q, salinity, temperature) and <source>.tim (the columns
            # D-Flow FM reads with the processes switched on in the MDU)
            src_path = os.path.normpath(os.path.join(path, f"{source_name}.src"))
            with open(src_path, 'w', encoding='utf-8') as f:
                for row in data:
                    time = functions.local_to_utc(row[0], time_zone)
                    t = float(time.timestamp()/60.0)
                    if int(BCCheck)==1: values = [str(t)] + [str(r) for r in row[1:]]
                    else: values = [str(t)] + [str(r) for r in row[1:-1]]
                    f.write('  '.join(values) + '\n')
            _write_source_tim(path, source_name)
            return JSONResponse({"status": 'ok', "message": f"Source '{source_name}' saved successfully." + note, "lat": lat, "lon": lon})
    except Exception as e: functions.error('/save_source', e)

def _mdu_processes(input_dir: str, salinity=None, temperature=None) -> tuple[bool, bool]:
    """(salinity on, temperature on) from the arguments or, when not given, from FlowFM.mdu (default: both on)."""
    if salinity is None or temperature is None:
        mdu, found = os.path.join(input_dir, 'FlowFM.mdu'), {}
        if os.path.exists(mdu):
            with open(mdu, 'r', encoding=functions.encoding_detect(mdu)) as f:
                for line in f:
                    m = re.match(r'^\s*(Salinity|Temperature)\s*=\s*([-\d.]+)', line)
                    if m: found[m.group(1)] = m.group(2)
        if salinity is None: salinity = found.get('Salinity', 1)
        if temperature is None: temperature = found.get('Temperature', 1)
    to_int = lambda v: int(float(v)) if str(v).strip() not in ('', 'None') else 0
    return to_int(salinity) == 1, to_int(temperature) != 0

def _write_source_tim(input_dir: str, source_name: str, salinity=None, temperature=None) -> None:
    """<source>.tim for QUANTITY=discharge_salinity_temperature_sorsin. D-Flow FM reads the columns
    time, discharge (m3/s), salinity (ppt) ONLY when Salinity = 1, temperature (degC) ONLY when Temperature > 0.
    Writing all three with salinity off made D-Flow FM read the salinity (e.g. 0.02) as the water temperature."""
    src_path = os.path.join(input_dir, f"{source_name}.src")
    tim_path = os.path.join(input_dir, f"{source_name}.tim")
    if not os.path.exists(src_path):                     # scenario saved before .src existed: its .tim has all columns
        if not os.path.exists(tim_path): return
        with open(tim_path, 'r', encoding=functions.encoding_detect(tim_path)) as f: lines = f.read().splitlines()
        if not lines or len(lines[0].split()) != 4: return    # not the full table -> leave it as it is
        shutil.copyfile(tim_path, src_path)
    sal_on, temp_on = _mdu_processes(input_dir, salinity, temperature)
    keep = [0, 1] + ([2] if sal_on else []) + ([3] if temp_on else [])
    with open(src_path, 'r', encoding='utf-8') as f: rows = [ln.split() for ln in f if ln.strip()]
    with open(tim_path, 'w', encoding='utf-8') as f:
        for row in rows: f.write('  '.join(row[i] for i in keep if i < len(row)) + '\n')

def sync_source_tims(input_dir: str, salinity=None, temperature=None) -> int:
    """Rewrite the .tim of every source in FlowFM.ext for the current salinity / temperature switches."""
    ext = os.path.join(input_dir, 'FlowFM.ext')
    if not os.path.exists(ext): return 0
    with open(ext, 'r', encoding=functions.encoding_detect(ext)) as f: content = f.read()
    names = re.findall(r'QUANTITY=discharge_salinity_temperature_sorsin\s*\n\s*FILENAME=(.+?)\.pli', content)
    for name in names: _write_source_tim(input_dir, name.strip(), salinity, temperature)
    return len(names)

# Save observations data to project
@router.post("/save_obs")
async def save_obs(request: Request, user=Depends(functions.basic_auth)):
    try:
        body = await request.json()
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        data, key, file_name = body.get('data'), body.get('key'), body.get('fileName')
        path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, "input"))
        redis = request.app.state.redis
        lock = redis.lock(f"{project_name}:save_obs:{file_name}", timeout=10)
        def write_file(path, file_name, data, key):
            file_path = os.path.normpath(os.path.join(path, file_name))
            with open(file_path, 'w', encoding=functions.encoding_detect(file_path)) as f:
                if key == 'obs':
                    for line in data:
                        f.write(f"{line[2]}  {line[1]}  '{line[0]}'\n")
                elif key == 'crs':
                    name = file_name.replace('_crs.pli', '')
                    data = np.array(data)
                    f.write(f"{name}\n")
                    f.write(f"    {data.shape[0]}    2\n")
                    for line in data:
                        f.write(f"{line[2]}  {line[1]}  {line[0]}\n")
        async with lock:
            await asyncio.to_thread(write_file, path, file_name, data, key)
            return JSONResponse({"status": 'ok', "message": 'Observations saved successfully.'})
    except Exception as e: functions.error('/save_obs', e)

# Save meteo data to project
@router.post("/save_meteo")
def save_meteo(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        content = 'QUANTITY=humidity_airtemperature_cloudiness\n' + \
            'FILENAME=FlowFM_meteo.tim\n' + 'FILETYPE=1\n' + 'METHOD=1\n' + 'OPERAND=O'
        # Time difference in minutes
        time_zone, data = body.get('timeZone'), body.get('data')
        status, message = functions.contentWriter(project_name, "FlowFM_meteo.tim", data, time_zone, content)
        return JSONResponse({"status": status, "message": message})
    except Exception as e: functions.error('/save_meteo', e)

# Save meteo data to project
@router.post("/save_weather")
def save_weather(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        project_name, _ = functions.project_definer(body.get('projectName'), user)
        content = 'QUANTITY=windxy\n' + 'FILENAME=windxy.tim\n' + 'FILETYPE=2\n' + 'METHOD=1\n' + 'OPERAND=+'
        # Time difference in minutes
        time_zone, data = body.get('timeZone'), body.get('data')
        status, message = functions.contentWriter(project_name, "windxy.tim", data, time_zone, content)
        return JSONResponse({"status": status, "message": message})
    except Exception as e: functions.error('/save_weather', e)

# Create MDU file
def _datum_check(input_dir: str, net_file: str, init_wl) -> str:
    """Bed level, initial water level and water-level boundary must use the SAME vertical datum.
    Shoreline bed level = highest node level; the water level should be close to it."""
    net_path = os.path.normpath(os.path.join(input_dir, net_file)) if net_file else ''
    if not net_path or not os.path.exists(net_path): return ''
    try:
        with xr.open_dataset(net_path) as ds:
            if 'mesh2d_node_z' not in ds: return ''
            z = np.asarray(ds['mesh2d_node_z'].values, dtype=float)
    except Exception: return ''
    z = z[np.isfinite(z) & (z > -998)]
    if z.size == 0: return ''
    z_shore, z_bed, notes = float(z.max()), float(z.min()), []
    if np.median(z) > 0:
        notes.append(f"- Bed levels in the grid are mostly POSITIVE (median {np.median(z):.2f} m). D-Flow FM expects bed "
            "levels (z up): a 100 m deep point must be -100 m. Re-save the grid.")
    levels = {}
    try: levels['Initial water level (WaterLevIni)'] = [float(init_wl)]
    except (TypeError, ValueError): pass
    bc_path = os.path.join(input_dir, 'WaterLevel.bc')
    if os.path.exists(bc_path):
        with open(bc_path, 'r', encoding=functions.encoding_detect(bc_path)) as f:
            vals = [ln.split() for ln in f if ln.strip()[:1].isdigit()]
        vals = [float(v[1]) for v in vals if len(v) >= 2]
        if vals: levels['Water-level boundary (WaterLevel.bc)'] = vals
    for name, vals in levels.items():
        lo, hi = min(vals), max(vals)
        if hi < z_bed: notes.append(f"- {name} = {hi:g} m is below the deepest bed level ({z_bed:g} m): the lake is dry.")
        elif lo > z_shore + constants.DATUM_TOLERANCE or hi < z_shore - constants.DATUM_TOLERANCE:
            rng = f"{lo:g}" if lo == hi else f"{lo:g}…{hi:g}"
            notes.append(f"- {name} = {rng} m, but the shoreline bed level is {z_shore:g} m "
                f"(difference {((lo + hi) / 2) - z_shore:+.2f} m). Check that both use the same datum "
                "(e.g. lake surface = 0 m, or NN2000).")
    return '\n'.join(notes)

@router.post("/generate_mdu")
def generate_mdu(user=Depends(functions.basic_auth), body: dict = Depends(functions.json_body)):
    try:
        params = dict(body.get('params'))
        project_name, _ = functions.project_definer(params['project_name'], user)
        # Create MDU file
        project_path = os.path.normpath(os.path.join(PROJECT_ROOT, project_name, 'input'))
        mdu_path = os.path.normpath(os.path.join(SOURCE_BACKEND, 'templates', 'hyd', 'MDUFile.mdu'))
        file_content = functions.fileWriter(mdu_path, params)
        # Write file
        path = os.path.normpath(os.path.join(project_path, 'FlowFM.mdu'))
        with open(path, 'w', encoding=functions.encoding_detect(path)) as file:
            file.write(file_content)
        # Source .tim columns must match the processes switched on in this MDU
        sync_source_tims(project_path, params.get('processes_salinity'), params.get('processes_temperature'))
        # Remove the *_crs.pli files no longer used (cross-sections deleted or renamed); otherwise get_scenario
        # would find them and show them again
        crs_keep = str(params.get('crs_file') or '').strip().lower()
        for fn in os.listdir(project_path):
            if fn.lower().endswith('_crs.pli') and fn.lower() != crs_keep:
                functions.safe_remove(os.path.join(project_path, fn))
        message = f"Scenario '{project_name}' is created/modified successfully!"
        warning = _datum_check(project_path, params.get('netNC_file', ''), params.get('initial_waterlevel', ''))
        if warning: message += f"\n\nWARNING:\n{warning}"
        return JSONResponse({"status": 'ok', "message": message})
    except Exception as e: functions.error('/generate_mdu', e)

@router.post("/grid_from_nc")
def grid_from_nc(file: UploadFile = File(...)):
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.nc', delete=False) as tmp:
            shutil.copyfileobj(file.file, tmp, 1024 * 1024); tmp_path = tmp.name
        with xr.open_dataset(tmp_path) as ds:
            ds = ds.load()
            gdf = functions.unstructuredGridCreator(ds)
            info = functions.grid_faces_info(ds)
        if gdf.empty:
            return JSONResponse({"status": "error", "message": "The NetCDF file does not contain an unstructured grid."})
        if gdf.crs is None: gdf = gdf.set_crs("EPSG:4326")    # no CRS: assume WGS84
        elif gdf.crs.to_epsg() != 4326: gdf = gdf.to_crs("EPSG:4326")
        z_shore = None
        if info is not None and len(info["bed"]) == len(gdf):   # bed level per cell (used to snap sources)
            gdf["bed"] = [None if not np.isfinite(b) else round(float(b), 3) for b in info["bed"]]
            z_shore = None if not np.isfinite(info["z_shore"]) else float(info["z_shore"])
        return JSONResponse({"status": "ok", "content": json.loads(gdf.to_json()), "zShore": z_shore})
    except Exception as e: functions.error('/grid_from_nc', e)
    finally:
        if tmp_path and os.path.exists(tmp_path): functions.safe_remove(tmp_path)
