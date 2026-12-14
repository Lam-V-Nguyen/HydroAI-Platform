import { setupTabs } from "./tabManager.js";
import { getLastTimeZone } from "./constant.js";
import { getUser, signalSender, updateLog, deleteTable, jsonLoader,
    getDataFromTable, saveCSV, formatDate, addDataToTable, 
    addRowToTable, drawColorbar, displayTerrain, saveFileSmart
} from "./commonFunctions.js";
import { initMap, pointPloter } from "./visualizationMap.js";

const hoverTooltip = L.tooltip({
    permanent: false, direction: 'bottom',
    sticky: true, offset: [0, 10], className: 'custom-tooltip'
});

const $ = (id) => document.getElementById(id);
const obj = {
    sourceRemember: $('nve-remember-btn'), sourceAPIKey: $('nve-client-id'),
    sourceBtn: $('nve-stations-btn'), sourceStart: $('hyd-start'), sourceEnd: $('hyd-end'),
    hydGridBtn: $('hyd-grid-btn'), hydGridText: $('hyd-grid-text'), hydGridFile: $('hyd-grid-file'),
    stationID: $('station-id'), stationName: $('station-name'), basinArea: $('basin-area'), 
    downloadBtn: $('nve-download-btn'), dischargeContainer: $('discharge-container'),
    dischargeLogText: $('discharge-log-text'), dischargeLogContainer: $('discharge-log-container'),
    dischargeTable: $('discharge-table'), sourceLocation: $('hyd-source-picker-btn'), 
    sourceLat: $('hyd-source-lat'), sourceLon: $('hyd-source-lon'), colorBar: $('custom-colorbar'),
    sourceWaterTemp: $('hyd-source-water-temp'), sourceInitSalinity: $('hyd-source-salinity'),
    sourceFixedTemp: $('hyd-source-fixed-temp'), sourceFixedTempContainer: $('hyd-source-fixed-temp-container'),
    sourceMinDepth: $('hyd-source-min-depth'), sourceSnapBtn: $('hyd-source-snap-btn'),
    sourceDrawBtn: $('hyd-source-draw-btn'), sourceTopLeft: $('hyd-source-top-left'), 
    sourceBottomRight: $('hyd-source-bottom-right'), sourceDEM: $('hyd-source-terrain-download-btn'), 
    sourceDEMResolution: $('hyd-source-terrain-resolution'), meteoAPI: $('era5-meteo-id'), 
    sourceThreshold: $('hyd-source-threshold'), sourceFlowBtn: $('hyd-source-flow-btn'),
    sourceArea: $('hyd-source-area'), sourceContainer: $('hyd-source-container'),
    sourceComputeBtn: $('hyd-source-compute-btn'), sourceTable: $('hyd-source-table'), 
    sourceSave: $('hyd-source-save-btn'), meteoLocation: $('meteo-picker-btn'), 
    meteoLat: $('meteo-lat'), meteoLon: $('meteo-lon'), meteoSource: $('hyd-meteo-station'), 
    meteoERA5Container: $('era5-meteo-container'), weatherAPI: $('era5-weather-id'),
    meteoTable: $('meteo-table'), meteoLog: $('meteo-log-text'), meteoDownload: $('meteo-download-btn'), 
    meteoSave: $('meteo-save-btn'), meteoLogContainer: $('meteo-log-container'), meteoCancelBtn: $('meteo-cancel-btn'),
    weatherLocation: $('weather-picker-btn'), weatherLat: $('weather-lat'), weatherLon: $('weather-lon'), 
    weatherSource: $('hyd-weather-station'), weatherDownload: $('weather-download-btn'),
    weatherCancel: $('weather-cancel-btn'),gtsContainer: $('gts-container'), gtsWeatherAPI: $('gts-weather-id'),
    era5Container: $('era5-container'), era5WeatherAPI: $('era5-weather-id'),
    weatherLog: $('weather-text'), weatherTable: $('weather-table'), weatherSave: $('weather-save-btn')
}

let currentProject, nveLayer = null, nveSelected = false, picker = '', mapContainer = null,
    pointCollections = [], drawChecked = false, currentPolygon = null, polygonMarkers = [],
    demLayer = null, streamLayer = null, subbasinLayer = null, pointLayer = null, meteo, request, 
    catchmentLayer = null, meteoFollowing = false, weatherFollowing = false, variables, gridLayer = null;
// Source: catchment outlet (DEM) vs. point where the water enters the model (inside a grid cell)
let gridCells = [], gridZShore = null, outletPoint = null, snapLayer = null;
const METEO_KEY = 'meteo', WEATHER_KEY = 'weather', SOURCE_MAX_SNAP = 200;

setupTabs(document); await getProject();
const mapObj = await initMap('leaflet-map-hyd-preparation');
gridManagement(); nveSourceManagement(); sourceManagement(); meteoManagement(); 
weatherManagement(); mapOptions(mapObj); savePassword();

async function getProject() { 
    const userName = await getUser(); currentProject = userName.split('/').pop();
}

function savePassword() {
    document.querySelectorAll('.toggle-password').forEach(btn => {
        btn.addEventListener('click', function (e) {
            e.preventDefault();
            const input = this.parentElement.querySelector('input');
            if (!input) { return; }
            if (input.type === 'password') {
                input.type = 'text'; this.textContent = '🙈';
            } else {
                input.type = 'password'; this.textContent = '👁️';
            }
        });
    });
    obj.sourceRemember.addEventListener('click', async () => {
        const nameID = obj.sourceAPIKey.value;
        if (nameID === '') {
            alert('Please add NVE API Key and try again.\nInformation is NOT saved.'); return;
        }
        const content = { projectName: currentProject, key: 'nve' };
        const response = await jsonLoader('save_client', content);
        alert(response.message); if (response.status === "error") { return; }
    });
}
async function loadClient(key, target) {
    const content = { projectName: currentProject, key: key };
    const response = await jsonLoader('load_client', content);
    target.value = response.content.client_id;
}

function gridManagement() {
    obj.hydGridBtn.addEventListener('click', () => { obj.hydGridFile.click(); });
    obj.hydGridFile.addEventListener('change', async (e) => { 
        const file = e.target.files[0]; if (!file) return;
        try {
            signalSender('showOverlay', 'Uploading unstructured grid data.\nPlease wait...');
            const formData = new FormData(); formData.append('file', file);
            const response = await fetch('/grid_from_nc', { method: 'POST', body: formData });
            const data = await response.json(); signalSender('hideOverlay');
            if (data.status === 'error') { alert(data.message); return; }
            gridLayer = clearMap(gridLayer, mapObj);
            gridLayer = L.geoJSON(data.content, {
                style: {
                    color: 'black', weight: 0.6, fillColor: 'transparent', fillOpacity: 0.2, opacity: 1
                },
            }).addTo(mapObj);
            obj.hydGridText.value = file.name;
            gridCells = gridCellsFromGeojson(data.content); gridZShore = data.zShore ?? null;
        } catch (error) { alert(`Uploading unstructured grid failed: ${error.message}`);
        } finally { e.target.value = ''; }
    });
}

// Water temperature of the inflow: computed (NVE / air temperature) when checked, otherwise one constant value
function fixedWaterTemp() {
    const v = obj.sourceFixedTemp.value.trim();
    return (v === '' || isNaN(Number(v))) ? null : Number(v);
}
function toggleFixedWaterTemp() {
    obj.sourceFixedTempContainer.style.display = obj.sourceWaterTemp.checked ? 'none' : 'flex';
    const content = ["YYYY-MM-DD HH:MM:SS", "Discharge", "Inflow Water Temperature"];
    deleteTable(obj.dischargeTable); addRowToTable(obj.dischargeTable, content);
}

async function nveSourceManagement(){
    toggleFixedWaterTemp();
    obj.sourceWaterTemp.addEventListener('change', toggleFixedWaterTemp);
    await loadClient('nve', obj.sourceAPIKey);
    const now = new Date(); now.setHours(0, 0, 0, 0);
    const start = new Date(now); start.setDate(start.getDate() - 20);
    const end = new Date(now); end.setDate(end.getDate() - 15);
    obj.sourceStart.value = formatDate(start); obj.sourceEnd.value = formatDate(end);
    // Toggle sub tabs
    document.querySelectorAll('[data-tab]').forEach(tab => {
        tab.addEventListener('click', async () => {
            const tabName = tab.getAttribute('data-tab');
            if (tabName !== 'hyd-tab-2') {
                polygonMarkers.forEach(marker => marker.remove()); polygonMarkers = [];
                if (currentPolygon && currentPolygon !== null) { 
                    currentPolygon.remove(); currentPolygon = null; 
                }
            }
            setTimeout(() => { mapObj.invalidateSize(); }, 10);
            mapObj.closeTooltip(hoverTooltip);
        });
    });
    obj.sourceBtn.addEventListener('click', async () => {
        if (nveLayer !== null) { 
            if (!mapObj.hasLayer(nveLayer)) { nveLayer.addTo(mapObj); }
            picker = ''; mapContainer.style.cursor = ""; return;
        }
        const apiKey = obj.sourceAPIKey.value;
        if (apiKey === '') { alert('Please enter your NVE API key.'); return; }
        signalSender('showOverlay', 'Getting stations from NVE. Please wait...');
        const content = { projectName: currentProject, key: 'nve', clientName: apiKey };
        const data = await jsonLoader('stations_nve', content); signalSender('hideOverlay');
        if (data.status === 'error') { alert(data.message); return; }
        const contents = {
            getSelectedLayer: () => nveLayer, 
            setSelectedLayer: (layer) => { nveLayer = layer; },
            getSelected: () => nveSelected, table: null, label: null, key: 'data-preparation', 
            params: { stationID: obj.stationID, stationName: obj.stationName, basinArea: obj.basinArea },
            fitBounds: () => gridLayer ? gridLayer.getBounds() : null   // zoom to the grid if one is loaded
        }
        nveLayer = clearMap(nveLayer, mapObj);
        nveLayer = await pointPloter('nve', data.content.point, mapObj, contents);
    });
    obj.downloadBtn.addEventListener('click', async () => {
        const apiKey = obj.sourceAPIKey.value, key = 'nve', logFile = 'NVE_HYD_log.txt';
        if (!apiKey || apiKey === '') { alert('Please enter your NVE API key.'); return; }
        const stationID = obj.stationID.value;
        if (stationID === '') { alert('Please select a station from NVE first.'); return; }
        const start = obj.sourceStart.value, end = obj.sourceEnd.value;
        if (start === '' || end === '') { alert('Please select start/end date(s).'); return; }
        if (!obj.sourceWaterTemp.checked && fixedWaterTemp() === null) {
            alert('Please enter the inflow water temperature (°C).'); return;
        }
        obj.dischargeLogContainer.style.display = 'block'; obj.dischargeLogText.value = '';
        obj.dischargeTable.style.display = 'none';
        try {
            const contentChecker = {projectName: currentProject, key: key};
            const statusRes = await jsonLoader('check_download_status', contentChecker);
            if (statusRes.status === "running") { alert("NVE data download is running."); return; }
            const contents = {
                projectName: currentProject, apiKey: apiKey, ids: [[stationID]], 
                interval: 60, startTime: start, endTime: end, timeZone: getLastTimeZone(),
                variables: ['1001'], columns: ['Discharge (m³/s)'], key: key, 
                logFile: logFile, waterTemp: obj.sourceWaterTemp.checked
            };
            const data = await jsonLoader('download_nve', contents);
            if (data.status === 'error') { alert(data.message); return; }
            updateLog(currentProject, obj.dischargeLogText, 2, key, async () => {
                alert('Downloading discharge data completed.');
                const content_csv = { 
                    projectName: currentProject, fileName: `${key}.csv`, ignore_stationName: true
                };
                const csv = await jsonLoader('upload_era5_csv', content_csv);
                if (csv.status === 'error') { 
                    alert(csv.message); deleteTable(obj.dischargeTable); return; 
                }
                let columns = csv.columns, rows = csv.content;
                // Replace the column name to match the table header
                columns = columns.map(c => {    
                    if (c === 'Water Temperature (°C)') return 'Inflow Water Temperature (°C)';
                    return c;
                });
                if (!obj.sourceWaterTemp.checked) {       // not computed: the fixed value for every time step
                    const fixed = fixedWaterTemp().toFixed(2);
                    const wIdx = columns.findIndex(c => String(c).startsWith('Inflow Water Temperature (°C)'));
                    if (wIdx < 0) {
                        columns = [...columns, 'Inflow Water Temperature (°C)'];
                        rows = rows.map(r => [...r, fixed]);
                    } else rows = rows.map(r => r.map((v, i) => i === wIdx ? fixed : v));
                }
                addDataToTable(obj.dischargeTable, columns, rows);
                obj.dischargeLogContainer.style.display = 'none'; 
                obj.dischargeTable.style.display = 'table';
            }, logFile);
        } catch (error) {
            alert(error.message || error); 
            obj.dischargeLogContainer.style.display = 'flex';
            obj.dischargeTable.style.display = 'none'; return;
        }
    });
}

async function sourceManagement() {
    obj.sourceDrawBtn.addEventListener('click', () => { 
        picker = 'source-draw'; pointCollections = [];
        drawChecked = true; demLayer = clearMap(demLayer, mapObj);
        if (currentPolygon && currentPolygon !== null) { 
            currentPolygon.remove(); currentPolygon = null; 
        }
        polygonMarkers.forEach(marker => marker.remove()); polygonMarkers = [];
        pointLayer = clearMap(pointLayer, mapObj); catchmentLayer = clearMap(catchmentLayer, mapObj);
        if (nveLayer && mapObj.hasLayer(nveLayer)) { mapObj.removeLayer(nveLayer); }
    });
    obj.sourceDEM.addEventListener('click', async () => { 
        if (obj.colorBar) { obj.colorBar.style.display = 'none'; }
        const resolution = obj.sourceDEMResolution.value, key = 'dem';
        const topLeft = obj.sourceTopLeft.value, bottomRight = obj.sourceBottomRight.value;
        if (topLeft === '' || bottomRight === '') { alert('Please define the area on map first.'); return; }
        try {
            const content = { projectName: currentProject, resolution: resolution, 
                topLeft: topLeft, bottomRight: bottomRight, key: key, folder: 'dems'
            };
            signalSender('showOverlay', 'Downloading DEM for the selected area. Please wait...');
            const request = await jsonLoader('download_dem', content); signalSender('hideOverlay');
            if (request.status === 'error') { alert(request.message); return; }
            polygonMarkers.forEach(marker => marker.remove()); polygonMarkers = [];
            if (currentPolygon && currentPolygon !== null) { 
                currentPolygon.remove(); currentPolygon = null;
            }
            signalSender('showOverlay', 'Uploading terrain data.\nPlease wait...');
            const formData = new FormData(); formData.append('projectName', currentProject);
            formData.append('folder', `${key}s`); formData.append('fileName', key); 
            const response = await fetch('/upload_terrain', { method: 'POST', body: formData });
            const data = await response.json(); signalSender('hideOverlay');
            if (data.status === 'error') { alert(data.message); return; }
            demLayer = await displayTerrain(mapObj, data.content.tile_url, data.content.bounds);
            await drawColorbar(obj.colorBar, data.content.min_max, 'DEM', 'terrain');
        } catch (error) { `Downloading DEM failed: ${error.message}`; }
    });
    obj.sourceFlowBtn.addEventListener('click', async () => { 
        const threshold = obj.sourceThreshold.value, key = 'dem';
        if (threshold === '') { alert('Please define threshold to detect streams.'); return; }
        try {
            signalSender('showOverlay', 'Detecting streams. Please wait ...');
            const contents = { 
                projectName: currentProject, folder: `${key}s`, fileName: key, threshold: threshold
            };
            const data = await jsonLoader('hyd_stream_upload', contents); signalSender('hideOverlay');
            if (data.status === "error") { alert(data.message); return; }
            demLayer = clearMap(demLayer, mapObj); streamLayer = clearMap(streamLayer, mapObj);
            streamLayer = await displayTerrain(mapObj, data.content.tile_url, data.content.bounds);
            await drawColorbar(obj.colorBar, data.content.min_max, 'Stream', 'terrain');
        } catch (error) { alert(`Detecting streams failed: ${error.message}`); }
    });
    obj.sourceLocation.addEventListener('click', () => { 
        if (streamLayer === null) { alert('Please detect streams first.'); return; }
        if (subbasinLayer !== null) { subbasinLayer = clearMap(subbasinLayer, mapObj); }
        picker = 'source'; obj.sourceContainer.style.display = 'none';
        snapLayer = clearMap(snapLayer, mapObj); outletPoint = null;
    });
    obj.sourceSnapBtn.addEventListener('click', () => {
        if (!outletPoint) { alert('Please pick a source (outlet) on the map first.'); return; }
        if (gridCells.length === 0) { alert('Please upload the unstructured grid first.'); return; }
        const minDepth = Number(obj.sourceMinDepth.value);
        if (obj.sourceMinDepth.value === '' || isNaN(minDepth) || minDepth < 0) { alert('Please define a valid minimum depth (m).'); return; }
        const r = snapToGrid(outletPoint.lat, outletPoint.lng, minDepth);
        if (r.status === 'too_far') {
            alert(`No grid cell within ${SOURCE_MAX_SNAP} m of the outlet (nearest: ${r.dist.toFixed(0)} m).\nPlease check the outlet or the grid.`);
            return;
        }
        drawSnappedSource(r.lat, r.lon, minDepth);
        let msg = r.moved ? `Source moved ${r.dist.toFixed(1)} m into the grid (cell depth ${fmtDepth(r.depth)} m).`
            : `Source is already inside a cell ${fmtDepth(r.depth)} m deep. No change.`;
        if (r.status === 'snapped_shallow' || r.status === 'inside_shallow') msg += `\nNo cell deeper than ${minDepth} m within ${SOURCE_MAX_SNAP} m.`;
        alert(msg + '\nYou can drag the green point to adjust it.');
    });
    obj.sourceComputeBtn.addEventListener('click', async () => {
        const lat = obj.sourceLat.value, lon = obj.sourceLon.value;
        if (lat === '' || lon === '') { alert('Please select a location on map.'); return; }
        const subArea = obj.sourceArea.value;
        if (subArea === '') { 
            alert('Selected hydrological source is not appropriate. Please select another source.'); return; 
        }
        const start = obj.sourceStart.value, end = obj.sourceEnd.value;
        if (start === '' || end === '') { alert('Please select start/end date(s).'); return; }
        const dischargeData = getDataFromTable(obj.dischargeTable, true);
        if (dischargeData.rows.length === 0) { alert('Please compute discharge first.'); return; }
        const basinArea = obj.basinArea.value;
        if (basinArea === '') { alert('Please define basin station from NVE dataset.'); return; }
        const initSalinity = obj.sourceInitSalinity.value;
        if (initSalinity === '') { alert('Please define initial salinity.'); return; }
        // Water temperature: column of the discharge table (computed) or the fixed value (checkbox not checked)
        const tIdx = dischargeData.columns.findIndex(c => c.startsWith('Inflow Water Temperature (°C)'));
        const fixed = obj.sourceWaterTemp.checked ? null : fixedWaterTemp();
        if (!obj.sourceWaterTemp.checked && fixed === null) { alert('Please enter the inflow water temperature (°C).'); return; }
        if (obj.sourceWaterTemp.checked && tIdx < 0) {
            alert('No inflow water temperature in the discharge table.' +
                '\nPlease download the discharge again with the option "Inflow Water Temperature" checked.'
            ); return;
        }
        try {
            deleteTable(obj.sourceTable); obj.sourceContainer.style.display = 'block';
            let missing = 0;
            dischargeData.rows.forEach(row => {
                const discharge = Number(row[1]) * Number(subArea) / Number(basinArea);
                const raw = obj.sourceWaterTemp.checked ? row[tIdx] : fixed;
                const temp = (
                    raw === undefined || raw === null || raw === '' || 
                    raw === 'null' || isNaN(Number(raw))) ? '' : Number(raw).toFixed(2)
                    ;
                if (temp === '') missing += 1;
                const values = [row[0], discharge.toFixed(3), initSalinity, temp];
                addRowToTable(obj.sourceTable, values, true);
            });
            if (missing > 0) alert(
                `${missing} row(s) have no inflow water temperature. Please fill the column "Inflow Water Temperature (°C)" before saving.`
            );
        } catch (error) { 
            alert(`Computing subbasin failed: ${error.message}`);
            obj.sourceContainer.style.display = 'none'; return;
        }
    });
    obj.sourceSave.addEventListener('click', async () => {
        const lat = obj.sourceLat.value, lon = obj.sourceLon.value;
        if (lat === '' || lon === '') { alert('Please select a location on map.'); return; }
        const data = getDataFromTable(obj.sourceTable, true);
        if (data.rows.length === 0) {alert('No data found in the table.'); return;}
        try {
            const content = [[lat, lon, '', ''], data.columns, ...data.rows];
            const csv = content.map(row => row.join(',')).join('\n');
            await saveFileSmart(csv, `source_${Number(lat).toFixed(4)}_${Number(lon).toFixed(4)}.csv`);
            alert(`Save file successfully.`);
        } catch (e) { alert(`Failed to save discharge data:\n${e.message}`); }
    });
}

async function meteoManagement() {
    await loadClient('era5', obj.meteoAPI); setRunning(false, METEO_KEY);
    obj.meteoLocation.addEventListener('click', () => { picker = 'meteo'; });
    obj.meteoSource.addEventListener('change', (e) => {
        const value = e.target.value; 
        if (value !== '') {
            obj.meteoLog.value = ''; deleteTable(obj.meteoTable);
            const row = ["YYYY-MM-DD HH:MM:SS", "Relative humidity", "Air temperature", "Cloud coverage"];
            addRowToTable(obj.meteoTable, row);
        }
        obj.meteoERA5Container.style.display = value === 'era5' ? 'flex': 'none';
    });
    obj.meteoDownload.addEventListener('click', async () => {
        const lat = obj.meteoLat.value, lon = obj.meteoLon.value;
        if (lat === '' || lon === '') { alert('Please select a location on map.'); return; }
        const start = obj.sourceStart.value, end = obj.sourceEnd.value;
        if (!start || !end) { alert('Please select start/end date(s).'); return; }
        if (new Date(start) > new Date(end)) { alert('Start date must not be after end date.'); return; }
        const source = obj.meteoSource.value, logFile = 'meteo_HYD_log.txt';
        if (source === '') { alert('Please select a data source.'); return; }
        obj.weatherSave.style.display = 'none'; const apiKey = obj.meteoAPI.value; 
        if (apiKey === '' && obj.meteoSource.value === 'era5') { alert('Please enter your ERA5 API key.'); return; }
        variables = ["relative_humidity_2m", "2m_temperature", "total_cloud_cover"];
        if (source === 'era5') { variables.push("2m_dewpoint_temperature"); }
        try {
            const contentChecker = { projectName: currentProject, key: METEO_KEY };
            const statusRes = await jsonLoader('check_download_status', contentChecker);
            if (statusRes.status === "running") {
                alert(statusRes.cancelling ? 'Previous download is being cancelled. Please wait a moment.'
                    : 'Meteo download is running.');
                followDownload(
                    currentProject, logFile, meteoFollowing, METEO_KEY, obj.meteoLogContainer, 
                    obj.meteoLog, obj.meteoTable, obj.meteoSave, obj.meteoCancelBtn
                ); return;
            }
            meteoFollowing = false; obj.meteoLogContainer.style.display = 'flex';
            obj.meteoTable.style.display = 'none';
            const content = { 
                projectName: currentProject, lat: lat, lon: lon, source: source, rh: true,
                startTime: start, endTime: end, key: METEO_KEY, logFile: logFile, 
                apiKey: apiKey, timeZone: getLastTimeZone(), variables: variables
            };
            if (source === 'era5') { request = await jsonLoader('download_era5', content); }
            else if (source === 'open-meteo') { request = await jsonLoader('download_point_weather', content); }
            if (request.status !== 'ok') { alert(request.message); return; }
            obj.meteoLog.value = ''; setRunning(true, METEO_KEY);
            updateLog(currentProject, obj.meteoLog, 2, METEO_KEY, async () => {
                const res = await jsonLoader('check_download_status', { projectName: currentProject, key: METEO_KEY });
                setRunning(false, METEO_KEY);
                if (res.cancelled) { alert('Meteo download cancelled. No data was saved.'); return; }
                if (res.status !== 'finished') { alert(`Meteo download failed: ${res.message}`); return; }
                alert('Downloading meteo data completed.');
                signalSender('showOverlay', 'Uploading meteological data to table. Please wait...');
                const csv = { projectName: currentProject, fileName: `${METEO_KEY}.csv` };
                try { meteo = await jsonLoader('upload_era5_csv', csv); }
                finally { signalSender('hideOverlay'); }
                if (meteo.status !== 'ok') { alert(meteo.message); return; }
                addDataToTable(obj.meteoTable, meteo.columns, meteo.content);
                obj.meteoLogContainer.style.display = 'none'; obj.meteoTable.style.display = 'table';
                obj.meteoSave.style.display = 'block';
            }, logFile);
        } catch (error) { alert(error.message || error); return; }
    });
    obj.meteoCancelBtn.addEventListener('click', async () => {
        if (!confirm('Cancel data download?')) return;
        obj.meteoCancelBtn.disabled = true; obj.meteoCancelBtn.textContent = 'Cancelling...';
        try {
            const res = await jsonLoader('cancel_download_era5', { projectName: currentProject, key: 'meteo' });
            if (res.status === 'idle') setRunning(false, METEO_KEY); 
            obj.meteoCancelBtn.style.display = 'none'; alert('Data download cancelled.');
        } catch (error) { 
            obj.meteoCancelBtn.disabled = false; alert(error.message || error);
        }
    });
    obj.meteoSave.addEventListener('click', async () => {
        const data = getDataFromTable(obj.meteoTable, true);
        if (data.rows.length === 0) {alert('No meteo observation found.'); return;}
        try {
            await saveCSV('meteo.csv', data.columns, data.rows);
            alert(`Save file successfully.`);
        } catch (e) { alert(`Failed to save meteo data:\n${e.message}`);}
    });
}

async function weatherManagement() {
    await loadClient('era5', obj.era5WeatherAPI); await loadClient('nve', obj.gtsWeatherAPI);
    setRunning(false, WEATHER_KEY);
    obj.weatherLocation.addEventListener('click', () => { picker = 'weather'; });
    obj.weatherSource.addEventListener('change', async(e) => {
        const value = e.target.value;
        if (value === "nve-gts") {
            obj.gtsContainer.style.display = 'flex'; obj.era5Container.style.display = 'none';
            if (obj.gtsWeatherAPI.value === '') await loadClient('nve', obj.gtsWeatherAPI);
        } else if (value === "era5") {
            obj.gtsContainer.style.display = 'none'; obj.era5Container.style.display = 'flex';
            if (obj.era5WeatherAPI.value === '') await loadClient('era5', obj.era5WeatherAPI);
        } else { obj.era5Container.style.display = 'none'; obj.gtsContainer.style.display = 'none'; }
        obj.weatherLog.value = ''; deleteTable(obj.weatherTable);
        addRowToTable(obj.weatherTable, ["YYYY-MM-DD HH:MM:SS", "Wind Speed", "Wind Direction"]);
    });
    obj.weatherDownload.addEventListener('click', async () => {
        const lat = obj.weatherLat.value, lon = obj.weatherLon.value, logFile = 'weather_HYD_log.txt';
        if (lat === '' || lon === '') { alert('Please select a location on map.'); return; }
        const start = obj.sourceStart.value, end = obj.sourceEnd.value;
        if (start === '' || end === '') { alert('Please select start/end date(s).'); return; }
        const source = obj.weatherSource.value;
        if (source === '') { alert('Please select the data source.'); return; }
        const apiKey = source === 'era5' ? obj.era5WeatherAPI.value.trim()
            : source === 'nve-gts' ? obj.gtsWeatherAPI.value.trim() : '';
        if (source === 'era5' && !apiKey) { alert('Please enter your CDS (ERA5) API key.'); return; }
        try {
            const contentChecker = {projectName: currentProject, key: WEATHER_KEY};
            const statusRes = await jsonLoader('check_download_status', contentChecker);
            if (statusRes.status === "running") {
                alert(statusRes.cancelling ? 'Previous download is being cancelled. Please wait a moment.'
                    : 'Weather download is running.');
                followDownload(
                    currentProject, logFile, weatherFollowing, WEATHER_KEY, null, 
                    obj.weatherLog, obj.weatherTable, obj.weatherSave, obj.weatherCancel
                ); return;
            }
            obj.weatherLog.value = ''; weatherFollowing = false; obj.weatherSave.style.display = 'none';
            const content = { 
                projectName: currentProject, lat: lat, lon: lon, source: source, timeZone: getLastTimeZone(),
                startTime: start, endTime: end, logFile: logFile, key: WEATHER_KEY, apiKey: apiKey
            };
            const request = await jsonLoader('hyd_weather_download', content);
            if (request.status !== 'ok') { alert(request.message); return; }
            setRunning(true, WEATHER_KEY);
            updateLog(currentProject, obj.weatherLog, 2, WEATHER_KEY, async () => {
                const res = await jsonLoader('check_download_status', { projectName: currentProject, key: WEATHER_KEY });
                setRunning(false, WEATHER_KEY);
                if (res.cancelled) { alert('Weather download cancelled. No data was saved.'); return; }
                if (res.status !== 'finished') { alert(`Weather download failed: ${res.message}`); return; }
                alert('Downloading weather data completed.');
                const csv = { projectName: currentProject, fileName: `${WEATHER_KEY}.csv` };
                signalSender('showOverlay', 'Uploading weather data to table. Please wait...');
                try { meteo = await jsonLoader('upload_era5_csv', csv); }
                finally { signalSender('hideOverlay'); }
                if (meteo.status !== 'ok') { alert(meteo.message); return; }
                addDataToTable(obj.weatherTable, meteo.columns, meteo.content); obj.weatherSave.style.display = 'block';
            }, logFile);
        } catch (error) { alert(error.message || error); return; }
    });
    obj.weatherCancel.addEventListener('click', async () => {
        if (!confirm('Cancel the weather download?')) return;
        obj.weatherCancel.disabled = true; obj.weatherCancel.textContent = 'Cancelling...';
        try {
            const res = await jsonLoader('cancel_download_era5', { projectName: currentProject, key: WEATHER_KEY });
            if (res.status === 'idle') { setRunning(false, WEATHER_KEY); }
            obj.weatherCancel.style.display = 'none'; alert('Weather download cancelled.');
        } catch (error) { 
            obj.weatherCancel.textContent = 'Cancel';
            obj.weatherCancel.disabled = false; alert(error.message || error); 
        }
    });
    obj.weatherSave.addEventListener('click', async () => {
        const data = getDataFromTable(obj.weatherTable, true);
        if (data.rows.length === 0) {alert('No wind observation found.'); return;}
        try {
            await saveCSV('wind.csv', data.columns, data.rows);
            alert(`Save file successfully.`);
        } catch (e) { alert(`Failed to save wind data:\n${e.message}`);}
    });
}

function followDownload(currentProject, logFile, keyFollow, key, logContainer, logText, table,
    saveBtn, cancelBtn, clearLog=false) {
    if (keyFollow) { alert('Data is being downloaded.'); return; }
    keyFollow = true;
    if (clearLog) logText.value = '';
    if (logContainer) logContainer.style.display = 'flex'; 
    saveBtn.style.display = 'none'; table.style.display = 'none';
    setRunning(true, key);
    updateLog(currentProject, logText, 2, key, async () => {
        keyFollow = false;
        const res = await jsonLoader('check_download_status', { projectName: currentProject, key: key });
        setRunning(false, key);
        if (res.status !== 'finished') { alert(`Weather download failed: ${res.message}`); return; }
        signalSender('showOverlay', 'Uploading weather data to table. Please wait...');
        let csv;
        try { csv = await jsonLoader('upload_era5_csv', { projectName: currentProject, fileName: `${key}.csv` }); }
        finally { signalSender('hideOverlay'); }
        if (csv.status === 'error') { alert(csv.message); return; }
        addDataToTable(table, csv.columns, csv.content);
        saveBtn.style.display = 'block'; logContainer.style.display = 'none';
        table.style.display = 'table'; cancelBtn.style.display = 'none';
    }, logFile);
}

function setRunning(running, key) {
    if (key === METEO_KEY) {
        obj.meteoDownload.disabled = running;
        if (obj.meteoCancelBtn) {
            obj.meteoCancelBtn.style.display = running ? 'inline-block' : 'none';
            obj.meteoCancelBtn.disabled = false; obj.meteoCancelBtn.textContent = 'Cancel';
        }
    } else if (key === WEATHER_KEY) {
        obj.weatherDownload.disabled = running;
        if (obj.weatherCancel) {
            obj.weatherCancel.style.display = running ? 'inline-block' : 'none';
            obj.weatherCancel.disabled = false; obj.weatherCancel.textContent = 'Cancel';
        }
    }
}

function mapOptions(map) {
    mapContainer = map.getContainer();
    map.on('mousemove', function (e) {
        if (picker === 'weather' || picker === 'meteo' || picker === 'source') {
            mapContainer.style.cursor = "crosshair";
            const html = `Click on map to select location.`;
            hoverTooltip.setLatLng(e.latlng).setContent(html);
            map.openTooltip(hoverTooltip);
        }
        if (picker === 'source-draw') {
            mapContainer.style.cursor = "crosshair";
            const message = pointCollections.length === 0
                ? 'Draw a polygon on map to define area.'
                : 'Right-click to finish drawing.';
            hoverTooltip.setLatLng(e.latlng).setContent(message);
            map.openTooltip(hoverTooltip);
        }
        if (picker === '') { map.closeTooltip(hoverTooltip);}
    });
    map.on('click', async function (e) {
        if (nveLayer) {
            nveLayer.closeTooltip(); nveLayer.unbindTooltip();
            const layer = nveLayer;
            if (layer._hoverTooltip) {
                layer.bindTooltip(layer._hoverTooltip, {
                    sticky: true, permanent: false,
                    direction: 'bottom', opacity: 1, offset: [0, 10]
                });
            }
            nveLayer = null;
        }
        if (picker === 'weather') {
            obj.weatherLat.value = e.latlng.lat; 
            obj.weatherLon.value = e.latlng.lng;
            picker = ''; hoverTooltip.closeTooltip(); 
        } else if (picker === 'meteo') {
            obj.meteoLat.value = e.latlng.lat; 
            obj.meteoLon.value = e.latlng.lng;
            picker = ''; hoverTooltip.closeTooltip(); 
        } else if (picker === 'source') {
            pointLayer = clearMap(pointLayer, map); const key = 'dem';
            pointLayer = L.circleMarker(e.latlng, {
                radius: 4, fillColor: 'blue', color: 'red', weight: 2, opacity: 1, fillOpacity: 1
            }).addTo(map);
            signalSender('showOverlay', 'Generating catchment. Please wait ...');
            const contents = {
                projectName: currentProject, lat: e.latlng.lat, lon: e.latlng.lng, 
                folder: `${key}s`, fileName: key, snapDistance: 50
            }
            const response = await jsonLoader('catchment_definer', contents); signalSender('hideOverlay');
            if (response.status === "error") { alert(response.message); return; }
            catchmentLayer = clearMap(catchmentLayer, map);
            catchmentLayer = L.geoJSON(response.content, {
                style: { color: 'blue', weight: 2, fillColor: '#10b9d6', fillOpacity: 0.5 }
            }).addTo(map);
            obj.sourceLat.value = e.latlng.lat; obj.sourceLon.value = e.latlng.lng;
            outletPoint = e.latlng; snapLayer = clearMap(snapLayer, map);
            obj.sourceArea.value = response.area; picker = ''; hoverTooltip.closeTooltip();
        } else if (picker === 'source-draw' && drawChecked) {
            pointCollections.push(e.latlng);
            const marker = L.circleMarker(e.latlng, {
                radius: 4, color: '#2563eb', 
                fillColor: '#ffffff', fillOpacity: 1, weight: 2
            }).addTo(map);
            polygonMarkers.push(marker);
            if (pointCollections.length >= 3) {
                if (currentPolygon) { currentPolygon.setLatLngs(pointCollections);
                } else {
                    currentPolygon = L.polygon(pointCollections, {
                        color: '#2563eb', weight: 2,
                        fillColor: '#3b82f6', fillOpacity: 0.2
                    }).addTo(map);
                }
            }
            hoverTooltip.setLatLng(e.latlng).setContent('Right-click to finish drawing.');
            map.openTooltip(hoverTooltip);
        }
        mapContainer.style.cursor = "";
    });
    map.on('contextmenu', async function (e) {
        if (picker !== 'source-draw' || !drawChecked) return;
        e.originalEvent.preventDefault();
        if (drawChecked) {
            if (pointCollections.length < 3) { alert('At least 3 points are required to create a polygon.'); return; }
            drawChecked = false; picker = ''; mapContainer.style.cursor = ""; hoverTooltip.closeTooltip();
            const bounds = L.latLngBounds(pointCollections);
            obj.sourceTopLeft.value = `(${Number(bounds.getNorth()).toFixed(8)}, ${Number(bounds.getWest()).toFixed(8)})`;
            obj.sourceBottomRight.value = `(${Number(bounds.getSouth()).toFixed(8)}, ${Number(bounds.getEast()).toFixed(8)})`;
        }
    });
}
function clearMap(layer, map) {
    if (layer) { map.removeLayer(layer); }
    return null;
}

// ---------- Source point: snap the catchment outlet into the grid ----------
function gridCellsFromGeojson(geojson) {
    // One entry per grid cell: outer ring [[lon, lat], ...], centre and bed level (from /grid_from_nc)
    return (geojson?.features || []).map(f => {
        const g = f.geometry; if (!g) return null;
        const ring = g.type === 'Polygon' ? g.coordinates[0] : g.type === 'MultiPolygon' ? g.coordinates[0][0] : null;
        if (!ring || ring.length < 3) return null;
        const pts = ring.slice(0, -1).length >= 3 ? ring.slice(0, -1) : ring;
        const cx = pts.reduce((s, p) => s + p[0], 0) / pts.length, cy = pts.reduce((s, p) => s + p[1], 0) / pts.length;
        const bed = f.properties?.bed;
        return { ring, cx, cy, bed: (bed === null || bed === undefined) ? null : Number(bed) };
    }).filter(Boolean);
}
function pointInRing(lon, lat, ring) {
    let inside = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
        const [xi, yi] = ring[i], [xj, yj] = ring[j];
        if (((yi > lat) !== (yj > lat)) && (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi)) inside = !inside;
    }
    return inside;
}
function distM(lat1, lon1, lat2, lon2) {
    const dx = (lon2 - lon1) * 111320 * Math.cos(lat1 * Math.PI / 180), dy = (lat2 - lat1) * 110540;
    return Math.hypot(dx, dy);
}
function cellDepth(c) {   // depth below the shoreline level (datum independent)
    return (c.bed === null || gridZShore === null) ? null : gridZShore - c.bed;
}
function fmtDepth(d) { return (d === null || d === undefined || isNaN(d)) ? '?' : Number(d).toFixed(1); }
function findCell(lat, lon) {
    return gridCells.find(c => pointInRing(lon, lat, c.ring)) || null;
}
function snapToGrid(lat, lon, minDepth) {
    // Keep the point if its cell is deep enough, otherwise move it to the centre of the nearest cell
    // at least minDepth deep within SOURCE_MAX_SNAP m (none: nearest cell of any depth)
    const deepEnough = c => { const d = cellDepth(c); return d === null || d >= minDepth; };
    const cell = findCell(lat, lon);
    if (cell && deepEnough(cell)) return { lat, lon, moved: false, dist: 0, depth: cellDepth(cell), status: 'inside' };
    const ranked = gridCells.map(c => ({ c, d: distM(lat, lon, c.cy, c.cx) })).filter(o => o.d <= SOURCE_MAX_SNAP)
        .sort((a, b) => a.d - b.d);
    let best = ranked.find(o => deepEnough(o.c)), status = 'snapped';
    if (!best) { best = ranked[0]; status = 'snapped_shallow'; }
    if (!best) {
        const dmin = Math.min(...gridCells.map(c => distM(lat, lon, c.cy, c.cx)));
        return { lat, lon, moved: false, dist: dmin, depth: null, status: cell ? 'inside_shallow' : 'too_far' };
    }
    return { lat: best.c.cy, lon: best.c.cx, moved: true, dist: best.d, depth: cellDepth(best.c), status };
}
function drawSnappedSource(lat, lon, minDepth) {
    // Red/blue circle = catchment outlet (DEM), green draggable point = model source, dashed line between
    snapLayer = clearMap(snapLayer, mapObj);
    const icon = L.divIcon({ className: '', iconSize: [14, 14], iconAnchor: [7, 7],
        html: '<div style="width:14px;height:14px;border-radius:50%;background:#22c55e;border:2px solid #fff;box-shadow:0 0 3px #000;"></div>' });
    const marker = L.marker([lat, lon], { icon, draggable: true, zIndexOffset: 1000 });
    const line = L.polyline([outletPoint, [lat, lon]], { color: '#22c55e', weight: 2, dashArray: '5 5' });
    snapLayer = L.layerGroup([line, marker]).addTo(mapObj);
    const update = (la, lo) => {
        marker.setLatLng([la, lo]); line.setLatLngs([outletPoint, [la, lo]]);
        obj.sourceLat.value = la; obj.sourceLon.value = lo;
        const cell = findCell(la, lo);
        marker.bindTooltip(`Model source: ${distM(outletPoint.lat, outletPoint.lng, la, lo).toFixed(1)} m from outlet, `
            + `cell depth ${fmtDepth(cell ? cellDepth(cell) : null)} m`, { className: 'dash-tooltip' });
    };
    update(lat, lon);
    marker.on('dragend', () => {
        const p = marker.getLatLng();
        if (findCell(p.lat, p.lng)) { update(p.lat, p.lng); return; }   // inside the grid: keep the user's choice
        const r = snapToGrid(p.lat, p.lng, minDepth);
        if (r.status === 'too_far') { alert('The point must be inside the grid.'); update(Number(obj.sourceLat.value), Number(obj.sourceLon.value)); return; }
        update(r.lat, r.lon);   // dropped outside: back to the nearest suitable cell
    });
}