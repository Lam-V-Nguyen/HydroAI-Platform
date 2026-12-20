import { setupTabs } from "./tabManager.js";
import { getUser, signalSender, getProjectList, jsonLoader, 
    updateLog, nameChecker, escapeHtml
} from "./commonFunctions.js";
import { projectRender } from "./projectManager.js";
import { CENTER, ZOOM, getLastTimeZone } from "./constant.js";
import { isInvalidNumber } from "./flowFunctions.js";


const $ = (id) => document.getElementById(id);
const obj = {
    projectList: $('project-list'), projectName: $('project-name'), projectOpener: $('open-btn'),
    modelInterval: $('model-step'), modelStart: $('model-start'), modelEnd: $('model-end'),
    modelCheckBtn: $('model-check-btn'), modelLogText: $('model-log'), 
    modelLat: $('model-lat'), modelLon: $('model-lon'), modelRunBtn: $('model-run-btn')
}
const intervalOption = {'1h': 3600, '1d': 86400, '1w': 604800, '1ME': 2592000};

let currentProject;
const REQUIRED = {
    overland_flow: "flow direction and particle speed on land",
    overland_depth: "particle speed and the water depth layer on land",
    river_discharge: "particle speed in rivers",
    river_depth: "particle speed and the water depth layer in rivers",
};

setupTabs(document); await getProject(); 
setupMovementOutputGuard(); modelManager();


async function getProject() { 
    const userName = await getUser(); currentProject = userName.split('/').pop();
    const respond = await getProjectList(currentProject, '', 'getProjects', 'flows');
    await projectRender(obj.projectName, obj.projectList, respond);
}


function positionNotice(box, notice) {
    const rect = box.getBoundingClientRect();
    // Temporarily show the notice so its dimensions can be measured.
    const wasHidden = notice.hidden; notice.hidden = false;
    const width = notice.offsetWidth, height = notice.offsetHeight;
    const gap = 8, margin = 12;
    // Align with the checkbox, but keep the notice inside the viewport.
    const left = Math.max(margin, Math.min(rect.left, window.innerWidth - width - margin));
    // Prefer below the checkbox.
    let top = rect.bottom + gap;
    // If there is not enough room below, show it above.
    if (top + height > window.innerHeight - margin) {
        top = rect.top - height - gap;
    }
    // Prevent overflow at the top of the viewport.
    top = Math.max(margin, top);
    notice.style.left = `${left}px`; notice.style.top = `${top}px`;
    notice.hidden = wasHidden;
}
function noticeFor(box) {
    const id = `${box.id}-keep-notice`;
    let n = document.getElementById(id);
    if (n) return n;
    // Create a floating notice.
    n = document.createElement("div"); n.id = id;
    n.className = "output-keep-notice";
    n.setAttribute("role", "status"); n.hidden = true;
    n.innerHTML = `
        <span class="output-keep-text"></span>
        <button type="button" class="output-keep-btn">Keep it</button>`;
    n.querySelector(".output-keep-btn").addEventListener("click", () => {
        box.checked = true;
        box.dispatchEvent(new Event("change", { bubbles: true }));
        box.focus();
    });
    // Append to body so the notice is not constrained by the checkbox row's layout or stacking context.
    document.body.appendChild(n);
    box.setAttribute("aria-describedby", id);
    return n;
}
function update(box) {
    const n = noticeFor(box);
    if (box.checked) { n.hidden = true; return; }
    n.querySelector(".output-keep-text").textContent =
        `Recommended: keep this output. It is needed for ${REQUIRED[box.id]} in the flow animation.`;
    // Position the notice immediately below the checkbox.
    const rect = box.getBoundingClientRect();
    n.hidden = false; positionNotice(box, n);
}
export function setupMovementOutputGuard(root = document) {
    for (const id of Object.keys(REQUIRED)) {
        const box = root.querySelector(`#${id}`);
        if (!box) { console.warn(`[outputs] Cannot find checkbox #${id}`); continue; }
        box.addEventListener("change", () => update(box));
        if (!box.checked) update(box);
    }
}

function modelManager() {
    obj.projectOpener.addEventListener('click', async () => {
        const name = obj.projectName.value.trim();
        if (!name || name === '') { alert('Please define scenario name.'); return; }
        if (nameChecker(name)) { alert('Scenario name contains invalid characters.'); return; }
        const content = { projectName: currentProject, flowName: name };
        signalSender('showOverlay', 'Reading forcing data to get start and end dates.\nPlease wait...');
        const data = await jsonLoader('flow_project', content); signalSender('hideOverlay');
        if (data.status === 'error') { alert(data.message); return; }
        const forcing = data.content['forcing'];
        obj.modelStart.value = forcing.start; obj.modelEnd.value = forcing.end;
        obj.modelInterval.value = intervalOption[forcing.interval];
    });
    obj.modelCheckBtn.addEventListener('click', async () => {
        const name = obj.projectName.value.trim(), key = 'wflow_check', logFile = 'log_wflow_check.txt';
        if (!name || name === '') { alert('Please define scenario name.'); return; }
        if (nameChecker(name)) { alert('Scenario name contains invalid characters.'); return; }
        try {
            obj.modelLogText.value = '';
            const content = { 
                projectName: currentProject, flowName: name, key: 'check', 
                keyChecker: key, timeZone: getLastTimeZone(), logFile: logFile
            };
            const request = await jsonLoader('wflow_model', content);
            if (request.status === 'error') { 
                obj.modelLogText.value = request.message; return; 
            }
            updateLog(currentProject, obj.modelLogText, 2, key, async () => {
                alert('Checking model parameters completed.');
                obj.modelLat.value = request.content.lat_lon[0];
                obj.modelLon.value = request.content.lat_lon[1];
            }, logFile);
        } catch (error) { alert(`Checking model parameters failed: ${error.message}`); }
    });
    obj.modelRunBtn.addEventListener('click', async () => {
        const name = obj.projectName.value.trim(), keyChecker = 'wflow_run', logFile = 'log_wflow_run.txt';
        if (!name || name === '') { alert('Please define scenario name.'); return; }
        if (nameChecker(name)) { alert('Scenario name contains invalid characters.'); return; }
        const start = obj.modelStart.value, end = obj.modelEnd.value;
        if (start === '' || end === '') { alert('Please select a start and end date.'); return; }
        const lat = obj.modelLat.value, lon = obj.modelLon.value;
        if (lat === '' || lon === '') { alert('Please add a upstream location on map first.'); return; }
        try {
            const contentCheck = { projectName: currentProject, key: keyChecker };
            const statusRes = await jsonLoader('check_download_status', contentCheck);
            if (statusRes.status === "running") { alert("Running Wflow model is in progress."); return; }
            obj.modelLogText.value = '';
            const inputs = [...document.querySelectorAll(".input-parameters input")];
            const bad = inputs.filter(i => isInvalidNumber(i.value)).map(i => i.id);
            if (bad.length) { alert(`Invalid parameters: ${bad.join(', ')}`); return; }
            const params_in = Object.fromEntries(inputs.map(i => [i.id, Number(i.value)]));
            const outputs = [...document.querySelectorAll(".output-parameters input")];
            const params_out = Object.fromEntries(outputs.map(o => [o.id, o.checked]));
            const content = { 
                projectName: currentProject, flowName: name, key: 'run', 
                start: start, end: end, timeZone: getLastTimeZone(), logFile: logFile,
                keyChecker: keyChecker, step: obj.modelInterval.value, lat: lat, lon: lon, 
                params_input: params_in, params_output: params_out
            };
            const request = await jsonLoader('wflow_model', content);
            if (request.status === 'error') { alert(request.message); return; }
            updateLog(currentProject, obj.modelLogText, 5, keyChecker, async () => {
                alert('Running Wflow model completed.'); 
            }, logFile, true);
        } catch (error) { alert(`Running Wflow model failed: ${error.message}`); }
    });
}

// Calibration tab (Wflow): observed discharge -> gauge -> LHS batch -> optimisation -> validation -> save
const cal = {
    timeCol: $('cal-time-col'), valueCol: $('cal-value-col'), obsFile: $('cal-obs-file'),
    exclude: $('cal-exclude'), obsInfo: $('cal-obs-info'), obsStats: $('cal-obs-stats'),
    obsRemoved: $('cal-obs-removed'), obsRemovedWrap: $('cal-obs-removed-wrap'), log: $('cal-log'),
    gaugeLat: $('cal-gauge-lat'), gaugeLon: $('cal-gauge-lon'), gaugeArea: $('cal-gauge-area'),
    gaugeRadius: $('cal-gauge-radius'), gaugeBtn: $('cal-gauge-btn'), gaugeInfo: $('cal-gauge-info'),
    warmupStart: $('cal-warmup-start'), start: $('cal-start'), end: $('cal-end'),
    objective: $('cal-objective'), freq: $('cal-freq'), samples: $('cal-samples'),
    parallel: $('cal-parallel'), seed: $('cal-seed'), timestep: $('cal-timestep'),
    loadParamsBtn: $('cal-load-params-btn'), newParam: $('cal-new-param'), paramSuggest: $('cal-param-suggest'),
    addParamBtn: $('cal-add-param-btn'), resetParamsBtn: $('cal-reset-params-btn'), paramTable: $('cal-param-table'),
    startBtn: $('cal-start-btn'), optMode: $('cal-opt-mode'), optTrials: $('cal-opt-trials'),
    optBtn: $('cal-opt-btn'), stopBtn: $('cal-stop-btn'), progress: $('cal-progress'), status: $('cal-status'),
    resultsBtn: $('cal-results-btn'), bestInfo: $('cal-best-info'), hydrograph: $('cal-hydrograph'),
    resultsTable: $('cal-results-table'), runModelBtn: $('cal-run-model-btn'),
    resultsSummary: $('cal-results-summary'), runsTile: $('cal-runs-tile'),
    spinupStart: $('cal-spinup-start'), validStart: $('cal-valid-start'), validEnd: $('cal-valid-end'),
    validateBtn: $('cal-validate-btn'), saveBtn: $('cal-save-btn'), validInfo: $('cal-valid-info')
};
// Default parameters (Wflow v1 standard names). '_factor' multiplies a map and keeps its spatial pattern.
const CAL_DEFAULT_PARAMS = [
    ['soil_surface_water__vertical_saturated_hydraulic_conductivity_factor', 0.3, 3.0, 'log', true],
    ['soil_water__vertical_saturated_hydraulic_conductivity_scale_parameter_factor', 0.5, 2.0, 'linear', true],
    ['subsurface_water__horizontal_to_vertical_saturated_hydraulic_conductivity_ratio', 10, 1000, 'log', true],
    ['snowpack__degree_day_coefficient', 1.5, 6.0, 'linear', true],
    ['atmosphere_air__snowfall_temperature_threshold', -1.5, 1.5, 'linear', false],
    ['snowpack__melting_temperature_threshold', -1.0, 1.5, 'linear', false],
    ['soil__thickness_factor', 0.5, 2.0, 'linear', false],
    ['river_water_flow__manning_n_parameter_factor', 0.5, 2.0, 'linear', false],
    ['forcing:atmosphere_water__precipitation_volume_flux_factor', 0.8, 1.3, 'linear', true],
];
const CAL_METRICS = ['KGE', 'NSE', 'logNSE', 'PBIAS'];
let calPollTimer = null, calRuns = [], calSelected = null;

function calFlowName() {
    const name = obj.projectName.value.trim();
    if (!name) { alert('Please select a scenario first.'); return null; }
    if (nameChecker(name)) { alert('Scenario name contains invalid characters.'); return null; }
    return name;
}
function calBase() {
    const flowName = calFlowName();
    return flowName ? { projectName: currentProject, flowName } : null;
}
function calNumber(input, label, { int = false, min = -Infinity } = {}) {
    const v = Number(input.value);
    if (input.value.trim() === '' || !Number.isFinite(v) || v < min || (int && !Number.isInteger(v))) {
        throw new Error(`Invalid value for ${label}.`);
    }
    return v;
}
function calExcluded() {
    // "2021-01-01, 2021-03-31" per line -> [["2021-01-01", "2021-03-31"], ...]
    const out = [];
    for (const line of cal.exclude.value.split('\n').map(l => l.trim()).filter(Boolean)) {
        const parts = line.split(/[,;]\s*|\s+-\s+|\s+/).filter(Boolean);
        if (parts.length !== 2 || parts.some(p => isNaN(Date.parse(p)))) throw new Error(`Invalid excluded period: '${line}'.`);
        out.push(parts);
    }
    return out;
}
function calFmt(v, d = 3) {
    return (v === null || v === undefined || !Number.isFinite(Number(v))) ? '–' : Number(v).toFixed(d);
}

// parameter table
function calAddParamRow(name, lower, upper, scale = 'linear', use = true) {
    const tbody = cal.paramTable.tBodies[0];
    if ([...tbody.rows].some(r => r.dataset.name === name)) { alert(`'${name}' is already in the list.`); return; }
    const tr = document.createElement('tr'); tr.dataset.name = name;
    tr.innerHTML = `
        <td><input type="checkbox" class="cal-use" ${use ? 'checked' : ''}></td>
        <td class="cal-name">${escapeHtml(name)}</td>
        <td><input type="text" class="cal-lower" value="${lower}" style="width: 80px;"></td>
        <td><input type="text" class="cal-upper" value="${upper}" style="width: 80px;"></td>
        <td><select class="cal-scale"><option value="linear">linear</option><option value="log">log</option></select></td>
        <td><button type="button" class="cal-remove">✕</button></td>`;
    tr.querySelector('.cal-scale').value = scale;
    tr.querySelector('.cal-remove').addEventListener('click', () => tr.remove());
    tbody.appendChild(tr);
}
function calResetParams() {
    cal.paramTable.tBodies[0].innerHTML = '';
    CAL_DEFAULT_PARAMS.forEach(p => calAddParamRow(...p));
}
function calSelectedParams() {
    // [[name, lower, upper, scale], ...] for the ticked rows (the format of calibration_functions._normalize_params)
    const out = [];
    for (const tr of cal.paramTable.tBodies[0].rows) {
        if (!tr.querySelector('.cal-use').checked) continue;
        const name = tr.dataset.name, lo = Number(tr.querySelector('.cal-lower').value);
        const hi = Number(tr.querySelector('.cal-upper').value), scale = tr.querySelector('.cal-scale').value;
        if (!Number.isFinite(lo) || !Number.isFinite(hi) || lo >= hi) throw new Error(`'${name}': lower must be smaller than upper.`);
        if (scale === 'log' && lo <= 0) throw new Error(`'${name}': log scale needs a lower bound > 0.`);
        out.push([name, lo, hi, scale]);
    }
    if (!out.length) throw new Error('Tick at least one parameter.');
    return out;
}
function calSettings() {
    const warmup = cal.warmupStart.value, start = cal.start.value, end = cal.end.value;
    if (!warmup || !start || !end) throw new Error('Please set the warm-up start, calibration start and end.');
    if (!(Date.parse(warmup) < Date.parse(start) && Date.parse(start) < Date.parse(end))) {
        throw new Error('Dates must follow: warm-up start < calibration start < calibration end.');
    }
    return {
        params: calSelectedParams(), objective: cal.objective.value, freq: cal.freq.value, 
        timestep: cal.timestep.value, warmup_start: warmup, calib_start: start, 
        calib_end: end, exclude: calExcluded(), 
        n_samples: calNumber(cal.samples, 'Nr. Samples', { int: true, min: 2 }),
        parallel: calNumber(cal.parallel, 'Parallel Runs', { int: true, min: 1 }),
        seed: calNumber(cal.seed, 'Seed', { int: true, min: 0 })
    };
}

// status polling
function calSetStatus(info) {
    cal.progress.value = Number(info.progress) || 0;
    const counter = info.total ? ` (${info.current || 0}/${info.total})` : '';
    const status = String(info.status || 'No calibration job running.');
    cal.status.textContent = `${status.charAt(0).toUpperCase()}${status.slice(1)}${counter}: ${info.message || ''}`;
    if (info.best) {
        const m = CAL_METRICS.filter(k => info.best[k] !== undefined).map(k => `${k} = ${calFmt(info.best[k])}`).join(', ');
        cal.bestInfo.textContent = `Best so far: ${m}`;
    }
}
// Live log of the running job (calibration.log, optimization.log, ... chosen by the job kind)
const calLog = { kind: null, offset: 0 };
async function calTailLog(base, kind) {
    if (!kind) return;
    if (kind !== calLog.kind) { calLog.kind = kind; calLog.offset = -100000; cal.log.value = ''; }
    const res = await jsonLoader('wflow_calib_log', { ...base, kind, offset: calLog.offset });
    if (!Array.isArray(res.lines)) return;
    if (calLog.offset > 0 && res.offset < calLog.offset) cal.log.value = '';      // a new job started its log again
    if (res.lines.length) {
        const atEnd = cal.log.scrollTop + cal.log.clientHeight >= cal.log.scrollHeight - 20;
        cal.log.value += res.lines.join('\n') + '\n';
        if (atEnd) cal.log.scrollTop = cal.log.scrollHeight;                     // keep the user's scroll position
    }
    calLog.offset = res.offset;
}
// 5. Run: empty display (no job of this scenario is running)
function calResetRunDisplay() {
    clearInterval(calPollTimer); calPollTimer = null;
    cal.progress.value = 0; cal.status.textContent = 'No calibration job running.';
    cal.log.value = ''; calLog.kind = null; calLog.offset = 0;
}
function calPoll() {
    clearInterval(calPollTimer);
    const base = calBase(); if (!base) return;
    const tick = async () => {
        const info = await jsonLoader('wflow_calib_status', base); calSetStatus(info);
        try { await calTailLog(base, info.kind); } catch (e) { console.warn('calibration log', e); }
        if (info.status !== 'running') {
            clearInterval(calPollTimer); calPollTimer = null;
            if (info.status === 'finished' && info.kind === 'compare') await calLoadComparison(true);
            else if (info.kind !== 'model' && (info.status === 'finished' || info.status === 'stopped')) await calLoadResults(true);
            if (info.kind === 'model' && info.status !== 'running') alert(info.message || `Wflow model run ${info.status}.`);
        }
    };
    tick(); calPollTimer = setInterval(tick, 5000);
}

// results, hydrograph, selection
async function calLoadResults(silent = false) {
    const base = calBase(); if (!base) return;
    const res = await jsonLoader('wflow_calib_results', base);
    if (res.status === 'error') { if (!silent) alert(res.message); return; }
    calRuns = res.runs || [];
    if (!calRuns.length) { if (!silent) alert('No calibration runs yet.'); cal.resultsTable.innerHTML = ''; return; }
    const objective = cal.objective.value;
    const score = r => objective === 'PBIAS' ? -Math.abs(r[objective]) : r[objective];
    calRuns.sort((a, b) => (Number.isFinite(score(b)) ? score(b) : -Infinity) - (Number.isFinite(score(a)) ? score(a) : -Infinity));
    const params = Object.keys(calRuns[0]).filter(k => !['id', 'status', 'n', 'source', ...CAL_METRICS].includes(k));
    const short = k => k.replace(/^forcing:/, 'P: ').replace(/__/g, ' ').replace(/_factor$/, ' ×');
    cal.resultsTable.innerHTML = `<thead><tr><th>Run</th>${CAL_METRICS.map(m => `<th>${m}</th>`).join('')}
        ${params.map(p => `<th title="${escapeHtml(p)}">${escapeHtml(short(p))}</th>`).join('')}<th>Status</th></tr></thead><tbody>
        ${calRuns.map(r => `<tr data-id="${r.id}" style="cursor: pointer;"><td>${r.id}${r.source ? ` (${escapeHtml(r.source)})` : ''}</td>
            ${CAL_METRICS.map(m => `<td>${calFmt(r[m], m === 'PBIAS' ? 1 : 3)}</td>`).join('')}
            ${params.map(p => `<td>${calFmt(r[p], 4)}</td>`).join('')}<td>${escapeHtml(r.status || '')}</td></tr>`).join('')}</tbody>`;
    cal.resultsTable.querySelectorAll('tbody tr').forEach(tr => tr.addEventListener('click', () => calSelectRun(Number(tr.dataset.id))));
    calRenderResultsSummary(objective); if (!silent) cal.runsTile.scrollIntoView({ behavior: 'smooth', block: 'start' });
    const best = calRuns.find(r => r.status === 'ok');
    if (best) await calSelectRun(best.id);
}
// 6. Results: counts and the best run of the table (LHS batch and optimisation checks)
function calRenderResultsSummary(objective) {
    const ok = calRuns.filter(r => r.status === 'ok'), opt = calRuns.filter(r => r.source);
    const best = ok[0];                                                  // calRuns is sorted by the objective
    const tiles = [
        ['Runs', calRuns.length], ['Usable', ok.length], ['Failed / stopped', calRuns.length - ok.length],
        ['From optimization', opt.length],
        [`Best ${objective}`, best ? calFmt(best[objective], objective === 'PBIAS' ? 1 : 3) : '–'],
        ['Best run', best ? `${best.id}${best.source ? ` (${best.source})` : ''}` : '–'],
    ];
    cal.resultsSummary.innerHTML = tiles.map(([k, v]) =>
        `<div class="cal-stat"><b>${escapeHtml(String(v))}</b><span>${escapeHtml(k)}</span></div>`).join('');
    cal.resultsSummary.hidden = false;
}
async function calSelectRun(id) {
    const run = calRuns.find(r => r.id === id); if (!run) return;
    cal.resultsTable.querySelectorAll('tbody tr').forEach(tr => {
        tr.style.background = Number(tr.dataset.id) === id ? 'rgba(66, 165, 245, 0.25)' : '';
    });
    const params = Object.fromEntries(Object.entries(run).filter(([k]) => !['id', 'status', 'n', 'source', ...CAL_METRICS].includes(k)));
    calSelected = { id, params, metrics: Object.fromEntries(CAL_METRICS.map(m => [m, run[m]])) };
    cal.validInfo.textContent = `Selected set: run ${id} (${CAL_METRICS.map(m => `${m} = ${calFmt(run[m])}`).join(', ')}).`;
    if (run.status !== 'ok') return;
    const base = calBase(); if (!base) return;
    const res = await jsonLoader('wflow_calib_results', { ...base, run: id, freq: cal.freq.value });
    if (res.status === 'error' || !res.hydrograph) return;
    calPlotHydrograph(res.hydrograph, `Run ${id}: KGE = ${calFmt(run.KGE)}, NSE = ${calFmt(run.NSE)}`);
}
function calPlotHydrograph(h, title) {
    if (typeof Plotly === 'undefined') { console.warn('Plotly is not loaded.'); return; }
    const traces = [
        { x: h.time, y: h.obs, name: 'Observed', mode: 'lines', line: { color: '#e6eefc', width: 1.5 } },
        { x: h.time, y: h.sim, name: 'Simulated', mode: 'lines', line: { color: '#42a5f5', width: 1.5 } }
    ];
    const layout = {
        title: { text: title, font: { size: 14 } }, paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
        font: { color: '#e6eefc' }, margin: { l: 60, r: 20, t: 40, b: 40 },
        xaxis: { gridcolor: 'rgba(255,255,255,0.1)' }, legend: { orientation: 'h', y: 1.12 },
        yaxis: { title: { text: 'Discharge (m³/s)' }, gridcolor: 'rgba(255,255,255,0.1)', rangemode: 'tozero' }
    };
    Plotly.react(cal.hydrograph, traces, layout, { responsive: true, displaylogo: false });
    Plotly.Plots.resize(cal.hydrograph);    // the div was hidden (:empty) before the first plot: fit it to the tile width
}

// Replaces <datalist> (its popup width cannot be styled): full-width list, filter by words, keyboard support
let calParamOptions = CAL_DEFAULT_PARAMS.map(p => ({ name: p[0], hint: 'default' })), calSuggestIndex = -1;

function calSuggestItems() {
    const words = cal.newParam.value.split(',')[0].trim().toLowerCase().split(/\s+/).filter(Boolean);
    return calParamOptions.filter(o => words.every(w => o.name.toLowerCase().includes(w))).slice(0, 300);
}
function calRenderSuggest() {
    const items = calSuggestItems(); calSuggestIndex = -1;
    cal.paramSuggest.innerHTML = items.length
        ? items.map(o => `<li data-name="${escapeHtml(o.name)}">${escapeHtml(o.name)}` +
            `${o.hint ? `<small>${escapeHtml(o.hint)}</small>` : ''}</li>`).join('')
        : '<li class="empty">No matching parameter. Click "Get Model Parameters" to list the keys of this model.</li>';
    cal.paramSuggest.hidden = false;
}
function calPickSuggest(name) {
    cal.newParam.value = `${name}, `; cal.paramSuggest.hidden = true; cal.newParam.focus();
}
function calSetupParamSuggest() {
    cal.newParam.addEventListener('focus', calRenderSuggest);
    cal.newParam.addEventListener('input', () => {
        if (cal.newParam.value.includes(',')) cal.paramSuggest.hidden = true; else calRenderSuggest();
    });
    cal.newParam.addEventListener('keydown', (e) => {
        const items = [...cal.paramSuggest.querySelectorAll('li[data-name]')];
        if (cal.paramSuggest.hidden || !items.length) { if (e.key === 'Enter') cal.addParamBtn.click(); return; }
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            calSuggestIndex = (calSuggestIndex + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
            items.forEach((li, i) => li.classList.toggle('active', i === calSuggestIndex));
            items[calSuggestIndex].scrollIntoView({ block: 'nearest' });
        } else if (e.key === 'Enter') {
            e.preventDefault();
            if (calSuggestIndex >= 0) calPickSuggest(items[calSuggestIndex].dataset.name);
            else { cal.paramSuggest.hidden = true; cal.addParamBtn.click(); }
        } else if (e.key === 'Escape') cal.paramSuggest.hidden = true;
    });
    cal.paramSuggest.addEventListener('mousedown', (e) => {          // mousedown fires before the input loses focus
        const li = e.target.closest('li[data-name]'); if (!li) return;
        e.preventDefault(); calPickSuggest(li.dataset.name);
    });
    cal.newParam.addEventListener('blur', () => setTimeout(() => { cal.paramSuggest.hidden = true; }, 150));
}

// 1. observed discharge: overview + values not used
function calRenderObs(c, fileName = '') {
    const show = !!c;
    cal.obsStats.hidden = !show; cal.obsRemovedWrap.hidden = !(show && c.periods?.length);
    if (!show) { cal.obsInfo.textContent = 'No observations loaded.'; return; }
    const removed = Object.entries(c.removed || {}).map(([k, v]) => `${k}: ${v}`).join(', ');
    cal.obsInfo.textContent = `${fileName ? fileName + ': ' : ''}${c.count} values (${c.start.slice(0, 10)} – ${c.end.slice(0, 10)}), ` +
        `${c.kept} kept after quality control${removed ? ` (not used – ${removed})` : ''}.`;
    const f = (v, d = 2) => (v === null || v === undefined) ? '–' : Number(v).toFixed(d);
    const st = c.stats || {};
    const tiles = [
        ['Time step', `${c.step_hours >= 24 ? f(c.step_hours / 24, 0) + ' d' : f(c.step_hours, c.step_hours < 1 ? 2 : 0) + ' h'}`],
        ['Usable', `${f(c.completeness, 1)} %`], ['Missing steps', c.missing_steps ?? 0],
        ['Mean (m³/s)', f(st.mean)], ['Min / max', `${f(st.min)} / ${f(st.max)}`],
        ['Q95 (low flow)', f(st.q95)], ['Q50 (median)', f(st.q50)], ['Q5 (high flow)', f(st.q5)],
    ];
    cal.obsStats.innerHTML = tiles.map(([k, v]) => `<div class="cal-stat"><b>${escapeHtml(String(v))}</b><span>${escapeHtml(k)}</span></div>`).join('');
    if (!c.periods?.length) { cal.obsRemoved.innerHTML = ''; return; }
    const more = c.periods_total > c.periods.length ? ` (first ${c.periods.length} of ${c.periods_total})` : '';
    cal.obsRemoved.innerHTML = `<thead><tr><th>Not used${more}</th><th>From (UTC)</th><th>To (UTC)</th><th>Values</th></tr></thead><tbody>
        ${c.periods.map(p => `<tr><td class="cal-reason-${p.reason.replace(/\s+/g, '')}">${escapeHtml(p.reason)}</td>
            <td>${escapeHtml(p.start)}</td><td>${escapeHtml(p.end)}</td><td>${p.n}</td></tr>`).join('')}</tbody>`;
}
async function calLoadObsInfo(base) {
    let exclude = [];
    try { exclude = calExcluded(); } catch (e) { /* invalid line: shown when the calibration starts */ }
    try {
        const res = await jsonLoader('wflow_calib_obs_info', { ...base, exclude });
        calRenderObs(res.status === 'ok' ? res.content : null);
    } catch (e) { calRenderObs(null); }
}

// Fill tiles 1 (excluded periods), 3 and 4 again from calibration/settings.json (saved at every start)
async function calRestoreSettings(base) {
    let s = null;
    try {
        const res = await jsonLoader('wflow_calib_settings', base);
        s = res.status === 'ok' ? res.content : null;
    } catch (e) { console.warn('calibration settings', e); }
    if (!s) {                                            // no calibration yet: do not keep the values of another scenario
        cal.exclude.value = ''; cal.warmupStart.value = ''; cal.start.value = ''; cal.end.value = '';
        calResetParams(); return;
    }
    const setText = (input, v) => { input.value = (v === undefined || v === null) ? '' : String(v); };
    const setSelect = (input, v) => {
        if (v !== undefined && v !== null && [...input.options].some(o => o.value === String(v))) input.value = String(v);
    };
    cal.exclude.value = Array.isArray(s.exclude) ? s.exclude.map(p => p.join(', ')).join('\n') : '';
    setText(cal.warmupStart, s.warmup_start); setText(cal.start, s.calib_start); setText(cal.end, s.calib_end);
    if (s.n_samples != null) setText(cal.samples, s.n_samples);
    if (s.parallel != null) setText(cal.parallel, s.parallel);
    if (s.seed != null) setText(cal.seed, s.seed);
    setSelect(cal.objective, s.objective); setSelect(cal.freq, s.freq); setSelect(cal.timestep, s.timestep);
    // parameters: [[name, lower, upper, scale], ...] of the ticked rows; the other default rows stay unticked
    if (Array.isArray(s.params) && s.params.length) {
        calResetParams();
        const saved = new Map(s.params.map(p => [p[0], p]));
        for (const tr of [...cal.paramTable.tBodies[0].rows]) {
            const p = saved.get(tr.dataset.name);
            tr.querySelector('.cal-use').checked = !!p;
            if (!p) continue;
            tr.querySelector('.cal-lower').value = p[1]; tr.querySelector('.cal-upper').value = p[2];
            tr.querySelector('.cal-scale').value = p[3] || 'linear'; saved.delete(tr.dataset.name);
        }
        for (const [name, lo, hi, scale] of saved.values()) calAddParamRow(name, lo, hi, scale || 'linear', true);
    }
}

// event handlers
function calibrationManager() {
    calResetParams(); calSetupParamSuggest(); calComparisonManager(); calGaugeMapManager();
    cal.resetParamsBtn.addEventListener('click', () => { if (confirm('Reset the parameter list to the defaults?')) calResetParams(); });
    cal.obsFile.addEventListener('change', async (e) => {
        const base = calBase(); const file = e.target.files[0];
        if (!base || !file) { e.target.value = ''; return; }
        const form = new FormData();
        form.append('file', file); form.append('projectName', base.projectName); form.append('flowName', base.flowName);
        form.append('timeCol', cal.timeCol.value.trim() || 'Time'); form.append('valueCol', cal.valueCol.value.trim());
        try { form.append('exclude', JSON.stringify(calExcluded())); } catch (err) { alert(err.message); e.target.value = ''; return; }
        signalSender('showOverlay', 'Reading observed discharge. Please wait...');
        try {
            const response = await fetch('/wflow_calib_obs_upload', { method: 'POST', body: form });
            const data = await response.json().catch(() => ({}));
            if (!response.ok || data.status === 'error') { alert(data.message || data.detail || `HTTP ${response.status}`); return; }
            const c = data.content; calRenderObs(c, file.name);
            if (!cal.start.value) cal.start.value = c.start.slice(0, 10);
            if (!cal.end.value) cal.end.value = c.end.slice(0, 10);
        } catch (error) { alert(`Upload failed: ${error.message}`); }
        finally { signalSender('hideOverlay'); e.target.value = ''; }
    });
    cal.exclude.addEventListener('change', () => { const base = calBase(); if (base) calLoadObsInfo(base); });
    cal.gaugeBtn.addEventListener('click', () => calSnapGauge());
    cal.loadParamsBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        const res = await jsonLoader('wflow_calib_parameters', base);
        if (res.status === 'error') { alert(res.message); return; }
        // Suggestions: '<name>_factor' for maps and values, '<name>' for uniform values, '<name>[i]' for layered values
        const options = [];
        for (const p of res.content || []) {
            const prefix = p.section === 'static' ? '' : `${p.section}:`;
            if (Array.isArray(p.value)) p.value.forEach((v, i) => options.push({ name: `${prefix}${p.name}[${i + 1}]`, hint: `layer ${i + 1} = ${v}` }));
            else if (p.value !== undefined && p.value !== null) options.push({ name: `${prefix}${p.name}`, hint: `value = ${p.value}` });
            options.push({ name: `${prefix}${p.name}_factor`, hint: p.map ? `× map ${p.map}` : '× value' });
        }
        calParamOptions = options;
        cal.newParam.focus(); calRenderSuggest();
    });
    cal.addParamBtn.addEventListener('click', () => {
        const parts = cal.newParam.value.split(',').map(s => s.trim()).filter(Boolean);
        if (!parts.length) { alert('Type a parameter name, optionally followed by lower and upper bounds.'); return; }
        const name = parts[0];
        if (!/^((static|forcing|cyclic):)?[A-Za-z0-9_]+(\[\d+\])?$/.test(name)) { alert(`Invalid parameter name '${name}'.`); return; }
        const factor = /_factor(\[\d+\])?$/.test(name);
        const lo = parts.length > 1 ? Number(parts[1]) : (factor ? 0.5 : 0), hi = parts.length > 2 ? Number(parts[2]) : (factor ? 1.5 : 1);
        if (!Number.isFinite(lo) || !Number.isFinite(hi) || lo >= hi) { alert('Lower must be smaller than upper.'); return; }
        calAddParamRow(name, lo, hi, 'linear', true); cal.newParam.value = '';
    });
    cal.startBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        let settings;
        try { settings = calSettings(); } catch (error) { alert(error.message); return; }
        if (!confirm(`Start ${settings.n_samples} Wflow runs (${settings.parallel} at a time) after one warm-up run?\n` +
            'Results of an earlier batch in this scenario are replaced.')) return;
        const res = await jsonLoader('wflow_calib_start', { ...base, settings });
        if (res.status === 'error') { alert(res.message); return; }
        calPoll();
    });
    cal.optBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        let settings, nTrials;
        try {
            settings = calSettings();
            nTrials = calNumber(cal.optTrials, 'Nr. Trials', { int: true, min: 1 });
        } catch (error) { alert(error.message); return; }
        const mode = cal.optMode.value;
        const what = mode === 'direct' ? `${nTrials} Wflow runs (TPE)` : `a Gaussian process on the batch and ${nTrials} TPE trials on it`;
        if (!confirm(`Start the optimization: ${what}?`)) return;
        const res = await jsonLoader('wflow_calib_optimize', { ...base, settings, mode, nTrials, warmStart: 5 });
        if (res.status === 'error') { alert(res.message); return; }
        calPoll();
    });
    cal.stopBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        if (!confirm('Stop the running calibration? Finished runs are kept.')) return;
        const res = await jsonLoader('wflow_calib_stop', base);
        alert(res.message || 'Stop requested.');
    });
    cal.resultsBtn.addEventListener('click', () => calLoadResults(false));
    cal.validateBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        if (!calSelected) { alert('Select a parameter set in the results table first.'); return; }
        const spinupStart = cal.spinupStart.value, validStart = cal.validStart.value, validEnd = cal.validEnd.value;
        if (!validStart || !validEnd) { alert('Please set the validation start and end.'); return; }
        if (Date.parse(validStart) >= Date.parse(validEnd)) { alert('Validation start must be before its end.'); return; }
        if (spinupStart && Date.parse(spinupStart) >= Date.parse(validStart)) { alert('Spin-up start must be before the validation start.'); return; }
        signalSender('showOverlay', 'Running Wflow for the validation period. Please wait...');
        try {
            const res = await jsonLoader('wflow_calib_validate', { ...base, params: calSelected.params,
                validStart, validEnd, spinupStart: spinupStart || null });
            if (res.status !== 'ok') { alert(res.message || `Validation ${res.status}.`); return; }
            cal.validInfo.textContent = `Validation of run ${calSelected.id} (${validStart} - ${validEnd}, n = ${res.n}): ` +
                CAL_METRICS.map(m => `${m} = ${calFmt(res[m], m === 'PBIAS' ? 1 : 3)}`).join(', ') + '.';
            calSelected.validation = { start: validStart, end: validEnd, ...Object.fromEntries(CAL_METRICS.map(m => [m, res[m]])) };
        } finally { signalSender('hideOverlay'); }
    });
    cal.saveBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        if (!calSelected) { alert('Select a parameter set in the results table first.'); return; }
        if (!confirm(`Write the parameters of run ${calSelected.id} into wflow_sbm.toml?\n` +
            "The original file is kept as wflow_sbm.uncalibrated.toml. Then use 'Run Calibrated Model' to update the model results.")) return;
        const res = await jsonLoader('wflow_calib_save', { ...base, params: calSelected.params,
            metrics: { calibration: calSelected.metrics, validation: calSelected.validation || null },
            note: `Run ${calSelected.id}, objective ${cal.objective.value}` });
        alert(res.message);
    });
    cal.runModelBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        if (!confirm('Run the Wflow model with the saved calibrated parameters?\n' +
            'The model results (maps, dashboard) are replaced. Progress and log: tile 5.')) return;
        const res = await jsonLoader('wflow_calib_run_model', base);
        if (res.status === 'error') { alert(res.message); return; }
        calPoll();
    });
    // Resume the display of a calibration started earlier (or by another session)
    obj.projectOpener.addEventListener('click', async () => {
        const flowName = obj.projectName.value.trim();
        if (!flowName || nameChecker(flowName)) return;                 // modelManager already reports the problem
        const base = { projectName: currentProject, flowName };
        calMap.loadedFor = null; cal.gaugeInfo.textContent = 'Gauge not set.';
        if (calMap.map && calMap.div.offsetParent) calLoadRiverMap(true);
        await calRestoreSettings(base);                 // tiles 1, 3, 4 first: the excluded periods are used by the summary
        calLoadObsInfo(base); calResetRunDisplay();
        const info = await jsonLoader('wflow_calib_status', base);
        if (info.status === 'running') calPoll();         // only a job that is still running is shown again
    });
}

// gauge map (click to place the gauge)
const calMap = { div: $('cal-gauge-map'), reloadBtn: $('cal-river-reload-btn'), map: null, renderer: null,
    rivers: null, marks: null, loadedFor: null };

function calInitGaugeMap() {
    if (calMap.map) return true;
    if (typeof L === 'undefined') { console.warn('Leaflet is not loaded.'); return false; }
    calMap.map = L.map(calMap.div, { preferCanvas: true, attributionControl: false }).setView(CENTER, ZOOM);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(calMap.map);
    L.control.scale({ imperial: false }).addTo(calMap.map);
    calMap.renderer = L.canvas({ padding: 0.5 });
    calMap.rivers = L.layerGroup().addTo(calMap.map);
    calMap.marks = L.layerGroup().addTo(calMap.map);
    // Empty map: snap within the search radius. A river cell (blue dot) stops the event and uses radius 0.
    calMap.map.on('click', (e) => calPickOnMap(e.latlng.lat, e.latlng.lng));
    return true;
}
function calRiverRadius(area) {
    return area ? Math.min(7, 1.5 + 1.3 * Math.log10(Math.max(area, 1))) : 2;
}
async function calLoadRiverMap(force = false) {
    const flowName = obj.projectName.value.trim();
    if (!flowName || nameChecker(flowName) || !calInitGaugeMap()) return;
    if (!force && calMap.loadedFor === flowName) { calMap.map.invalidateSize(); return; }
    const res = await jsonLoader('wflow_calib_river_map', { projectName: currentProject, flowName });
    calMap.rivers.clearLayers(); calMap.marks.clearLayers(); calMap.map.invalidateSize();
    if (res.status === 'error' || !res.content) {
        cal.gaugeInfo.textContent = `River network not available: ${res.message || 'build and run the Wflow model first'}.`; return;
    }
    const net = res.content; calMap.loadedFor = flowName;
    net.lat.forEach((lat, k) => {
        const lon = net.lon[k], area = net.area[k];
        L.circleMarker([lat, lon], { renderer: calMap.renderer, radius: calRiverRadius(area), stroke: false,
            fillColor: '#1e88e5', fillOpacity: 0.8 })
            .bindTooltip(area != null ? `Upstream area: ${calFmt(area, 1)} km²` : 'River cell', { sticky: true })
            .on('click', (e) => { L.DomEvent.stop(e); calPickCell(lat, lon); })
            .addTo(calMap.rivers);
    });
    calMap.map.fitBounds(net.bounds, { padding: [10, 10] });
    if (net.gauge && net.gauge.lat != null) {
        cal.gaugeLat.value = net.gauge.gauge_lat ?? ''; cal.gaugeLon.value = net.gauge.gauge_lon ?? '';
        cal.gaugeArea.value = net.gauge.observed_area_km2 ?? ''; calShowGauge(net.gauge);
    } else {
        cal.gaugeInfo.textContent = `Gauge not set. ${net.shown} river cells shown` +
            (net.min_area_km2 != null ? ` (of ${net.total}; upstream area ≥ ${net.min_area_km2} km²)` : '') + '.';
    }
}
function calPickOnMap(lat, lon) {
    // empty part of the map: this is the gauge position, snapped within the search radius
    cal.gaugeLat.value = Number(lat).toFixed(6); cal.gaugeLon.value = Number(lon).toFixed(6);
    calSnapGauge();
}
function calPickCell(lat, lon) {
    // river cell (blue dot / yellow ring): take this cell, keep the gauge position (or use the cell if none yet)
    if (!cal.gaugeLat.value.trim() || !cal.gaugeLon.value.trim()) {
        cal.gaugeLat.value = Number(lat).toFixed(6); cal.gaugeLon.value = Number(lon).toFixed(6);
    }
    calSnapGauge({ pickLat: lat, pickLon: lon });
}
async function calSnapGauge(pick = null) {
    const base = calBase(); if (!base) return;
    try {
        const lat = calNumber(cal.gaugeLat, 'latitude'), lon = calNumber(cal.gaugeLon, 'longitude');
        const areaKm2 = cal.gaugeArea.value.trim() ? calNumber(cal.gaugeArea, 'catchment area', { min: 0 }) : null;
        const radius = calNumber(cal.gaugeRadius, 'search radius', { int: true, min: 0 });
        const res = await jsonLoader('wflow_calib_gauge', { ...base, lat, lon, areaKm2, radius, ...(pick || {}) });
        if (res.status === 'error') { alert(res.message); return; }
        calShowGauge(res.content);
        if (res.message) alert(res.message);
    } catch (error) { alert(error.message); }
}
function calCandidateText(c) {
    return `Upstream area ${calFmt(c.area_km2, 1)} km², ${Math.round(c.distance_m)} m from the gauge` +
        (c.q_lskm2 != null ? `<br>Observed mean flow → ${calFmt(c.q_lskm2, 1)} l/s/km²` : '');
}
function calShowGauge(g) {
    let text = `Gauge snapped ${Math.round(g.distance_m)} m to a river cell`;
    if (g.model_area_km2 != null) text += `; model upstream area ${calFmt(g.model_area_km2, 1)} km²`;
    if (g.area_error_pct != null) text += ` (${g.area_error_pct > 0 ? '+' : ''}${g.area_error_pct} % vs. gauge)`;
    if (g.q_lskm2 != null) text += `; observed mean flow = ${calFmt(g.q_lskm2, 1)} l/s/km² over this area`;
    text += '.';
    if ((g.candidates || []).length > 1) text += ' Other river cells near the gauge are yellow rings: click one if it is the gauged river.';
    cal.gaugeInfo.textContent = text;
    if (!calMap.map) return;
    calMap.marks.clearLayers();
    for (const c of (g.candidates || []).filter(c => !c.selected)) {
        L.circleMarker([c.lat, c.lon], { radius: 7, color: '#ffca28', weight: 2, fill: true, fillOpacity: 0.01 })
            .bindTooltip(calCandidateText(c), { sticky: true })
            .on('click', (e) => { L.DomEvent.stop(e); calPickCell(c.lat, c.lon); })
            .addTo(calMap.marks);
    }
    if (g.gauge_lat != null) {
        L.polyline([[g.gauge_lat, g.gauge_lon], [g.lat, g.lon]], { color: '#ffffff', weight: 1.5, dashArray: '4 4' }).addTo(calMap.marks);
        L.circleMarker([g.gauge_lat, g.gauge_lon], { radius: 5, color: '#000', weight: 1.5, fillColor: '#ffffff', fillOpacity: 1 })
            .bindTooltip('Gauge position').addTo(calMap.marks);
    }
    const sel = (g.candidates || []).find(c => c.selected) || { ...g, area_km2: g.model_area_km2 };
    L.circleMarker([g.lat, g.lon], { radius: 7, color: '#fff', weight: 2, fillColor: '#e53935', fillOpacity: 1 })
        .bindTooltip(`<b>Selected river cell</b><br>${calCandidateText(sel)}`, { sticky: true }).addTo(calMap.marks);
    if (!calMap.map.getBounds().contains([g.lat, g.lon])) calMap.map.panTo([g.lat, g.lon]);
}
function calGaugeMapManager() {
    // Leaflet cannot size a map inside a hidden tab: create / resize it when the tab is shown
    document.querySelector('.tab-btn[data-tab="calibration-tab"]')?.addEventListener('click', () =>
        setTimeout(() => calLoadRiverMap(false), 50));
    calMap.reloadBtn.addEventListener('click', () => calLoadRiverMap(true));
}

// before / after comparison
const calCmp = {
    source: $('cal-cmp-source'), spinup: $('cal-cmp-spinup'), start: $('cal-cmp-start'), end: $('cal-cmp-end'),
    plotType: $('cal-cmp-plot'), runBtn: $('cal-cmp-run-btn'), loadBtn: $('cal-cmp-load-btn'),
    info: $('cal-cmp-info'), plot: $('cal-cmp-plot-div'), table: $('cal-cmp-table')
};
const CAL_CMP_COLORS = { obs: '#e6eefc', before: '#ffa726', after: '#42a5f5' };
const CAL_PERIOD_FILL = { Calibration: 'rgba(66, 165, 245, 0.08)', Validation: 'rgba(102, 187, 106, 0.10)' };
let calComparison = null;

function calPlotLayout(extra = {}) {
    const axis = { gridcolor: 'rgba(255,255,255,0.1)', zerolinecolor: 'rgba(255,255,255,0.25)' };
    return {
        paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)', font: { color: '#e6eefc' },
        margin: { l: 65, r: 20, t: 75, b: 45 }, hovermode: 'x unified',
        legend: { orientation: 'h', x: 0, y: 1.02, yanchor: 'bottom' },
        ...extra, title: { ...(extra.title || {}), x: 0.01, xanchor: 'left', y: 0.97, yref: 'container' }, xaxis: { ...axis, ...(extra.xaxis || {}) }, yaxis: { ...axis, ...(extra.yaxis || {}) }
    };
}
function calPeriodShapes(c) {
    // shaded calibration / validation periods with a label at the top
    const shapes = [], annotations = [];
    for (const [name, [p0, p1]] of Object.entries(c.periods || {})) {
        if (!CAL_PERIOD_FILL[name]) continue;
        shapes.push({ type: 'rect', xref: 'x', yref: 'paper', x0: p0, x1: p1, y0: 0, y1: 1, line: { width: 0 },
            fillcolor: CAL_PERIOD_FILL[name], layer: 'below' });
        annotations.push({ xref: 'x', yref: 'paper', x: p0, y: 1, xanchor: 'left', yanchor: 'top', showarrow: false,
            text: name, font: { size: 11, color: 'rgba(230,238,252,0.7)' } });
    }
    return { shapes, annotations };
}
function calFdc(values) {
    // flow duration curve: exceedance probability (%) of each value, sorted from high to low
    const v = values.filter(x => x !== null && Number.isFinite(x)).sort((a, b) => b - a), n = v.length;
    return { x: v.map((_, i) => 100 * (i + 1) / (n + 1)), y: v };
}
function calMonthly(time, values) {
    // mean per calendar month over the period (null values skipped)
    const sum = Array(12).fill(0), cnt = Array(12).fill(0);
    time.forEach((t, i) => { const v = values[i]; if (v === null || !Number.isFinite(v)) return;
        const m = new Date(t).getUTCMonth(); sum[m] += v; cnt[m] += 1; });
    return sum.map((s, m) => cnt[m] ? s / cnt[m] : null);
}

function calPlotComparison() {
    const c = calComparison; if (!c) return;
    if (typeof Plotly === 'undefined') { console.warn('Plotly is not loaded.'); return; }
    // obs is null where quality control removed values: compare only time steps that have an observation
    const valid = c.obs.map(v => v !== null && Number.isFinite(v));
    const pick = arr => arr.map((v, i) => valid[i] ? v : null);
    const name = { before: 'Before calibration', after: 'After calibration' };
    const kind = calCmp.plotType.value, unit = 'm³/s';
    let traces, layout;
    if (kind === 'hydrograph') {
        traces = [
            { x: c.time, y: c.obs, name: 'Observed', mode: 'lines', line: { color: CAL_CMP_COLORS.obs, width: 1.5 } },
            { x: c.time, y: c.before, name: name.before, mode: 'lines', line: { color: CAL_CMP_COLORS.before, width: 1.2 } },
            { x: c.time, y: c.after, name: name.after, mode: 'lines', line: { color: CAL_CMP_COLORS.after, width: 1.2 } }
        ];
        layout = calPlotLayout({ title: { text: 'Observed vs simulated discharge', font: { size: 14 } },
            yaxis: { title: { text: `Discharge (${unit})` }, rangemode: 'tozero' }, ...calPeriodShapes(c) });
    } else if (kind === 'residual') {
        const res = key => c[key].map((v, i) => valid[i] && v !== null ? v - c.obs[i] : null);
        traces = ['before', 'after'].map(k => ({ x: c.time, y: res(k), name: name[k], mode: 'lines',
            line: { color: CAL_CMP_COLORS[k], width: 1 } }));
        layout = calPlotLayout({ title: { text: 'Residuals (simulated − observed); 0 = perfect fit', font: { size: 14 } },
            yaxis: { title: { text: `Residual (${unit})` }, zerolinewidth: 2 }, ...calPeriodShapes(c) });
    } else if (kind === 'scatter') {
        const values = [...pick(c.obs), ...pick(c.before), ...pick(c.after)].filter(v => v !== null && Number.isFinite(v));
        const max = values.length ? Math.max(...values) * 1.05 : 1;
        traces = ['before', 'after'].map(k => ({ x: pick(c.obs), y: pick(c[k]), name: name[k], mode: 'markers', type: 'scattergl',
            marker: { color: CAL_CMP_COLORS[k], size: 4, opacity: 0.55 } }));
        traces.push({ x: [0, max], y: [0, max], name: '1:1 line', mode: 'lines', line: { color: '#9e9e9e', dash: 'dash', width: 1 }, hoverinfo: 'skip' });
        layout = calPlotLayout({ title: { text: 'Simulated vs observed; points on the 1:1 line = perfect fit', font: { size: 14 } },
            hovermode: 'closest', xaxis: { title: { text: `Observed (${unit})` }, range: [0, max] },
            yaxis: { title: { text: `Simulated (${unit})` }, range: [0, max] } });
    } else if (kind === 'fdc') {
        traces = [['obs', 'Observed'], ['before', name.before], ['after', name.after]].map(([k, label]) => {
            const f = calFdc(pick(c[k]));
            return { x: f.x, y: f.y, name: label, mode: 'lines', line: { color: CAL_CMP_COLORS[k], width: k === 'obs' ? 2 : 1.5 } };
        });
        layout = calPlotLayout({ title: { text: 'Flow duration curve (high flows left, low flows right)', font: { size: 14 } },
            hovermode: 'closest', xaxis: { title: { text: 'Exceedance probability (%)' } },
            yaxis: { title: { text: `Discharge (${unit}, log)` }, type: 'log' } });
    } else {
        const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
        traces = [['obs', 'Observed'], ['before', name.before], ['after', name.after]].map(([k, label]) => ({
            x: months, y: calMonthly(c.time, pick(c[k])), name: label, type: 'bar', marker: { color: CAL_CMP_COLORS[k] } }));
        layout = calPlotLayout({ title: { text: 'Mean monthly discharge', font: { size: 14 } }, barmode: 'group',
            yaxis: { title: { text: `Discharge (${unit})` } } });
    }
    Plotly.react(calCmp.plot, traces, layout, { responsive: true, displaylogo: false });
    Plotly.Plots.resize(calCmp.plot);       // the div was hidden (:empty) before the first plot: fit it to the tile width
}

function calRenderComparisonTable() {
    const c = calComparison; if (!c) return;
    // better = closer to 1 for KGE / NSE / logNSE, closer to 0 for PBIAS
    const gap = (m, v) => m === 'PBIAS' ? Math.abs(v) : 1 - v;
    let rows = '';
    for (const [period, m] of Object.entries(c.metrics || {})) {
        rows += `<tr class="cal-period"><td colspan="4">${escapeHtml(period)} (${escapeHtml(m.start)} – ${escapeHtml(m.end)}, n = ${m.after?.n ?? '–'})</td></tr>`;
        for (const k of CAL_METRICS) {
            const b = m.before?.[k], a = m.after?.[k], d = Number.isFinite(b) && Number.isFinite(a) ? a - b : null;
            const cls = d === null || d === 0 ? '' : (gap(k, a) < gap(k, b) ? 'good' : 'bad');
            const digits = k === 'PBIAS' ? 1 : 3, sign = d > 0 ? '+' : '';
            rows += `<tr><td>${k}${k === 'PBIAS' ? ' (%)' : ''}</td><td>${calFmt(b, digits)}</td><td>${calFmt(a, digits)}</td>
                <td class="cal-change ${cls}">${d === null ? '–' : sign + d.toFixed(digits)}</td></tr>`;
        }
    }
    calCmp.table.innerHTML = `<thead><tr><th>Metric</th><th>Before</th><th>After</th><th>Change</th></tr></thead><tbody>${rows}</tbody>`;
}

async function calLoadComparison(silent = false) {
    const base = calBase(); if (!base) return;
    const res = await jsonLoader('wflow_calib_compare_load', base);
    if (res.status === 'error') { if (!silent) alert(res.message); return; }
    calComparison = res.content;
    const c = calComparison, whole = c.metrics?.['Whole period'];
    calCmp.info.textContent = `Parameter set: ${c.source || 'custom'}; period ${c.start} – ${c.end} (spin-up from ${c.spinup_start}), ` +
        `created ${c.created.replace('T', ' ').replace('Z', ' UTC')}.` +
        (whole ? ` Whole period KGE: ${calFmt(whole.before.KGE)} → ${calFmt(whole.after.KGE)}.` : '');
    if (!calCmp.start.value) calCmp.start.value = c.start;
    if (!calCmp.end.value) calCmp.end.value = c.end;
    calRenderComparisonTable(); calPlotComparison();
}

function calComparisonManager() {
    calCmp.plotType.addEventListener('change', calPlotComparison);
    calCmp.loadBtn.addEventListener('click', () => calLoadComparison(false));
    calCmp.runBtn.addEventListener('click', async () => {
        const base = calBase(); if (!base) return;
        // default period: calibration start .. validation end (or calibration end)
        const start = calCmp.start.value || cal.start.value, end = calCmp.end.value || cal.validEnd.value || cal.end.value;
        const spinup = calCmp.spinup.value || cal.spinupStart.value || cal.warmupStart.value;
        if (!start || !end) { alert('Please set the comparison period (or the calibration dates in step 3).'); return; }
        if (Date.parse(start) >= Date.parse(end)) { alert('Period start must be before its end.'); return; }
        if (spinup && Date.parse(spinup) >= Date.parse(start)) { alert('Spin-up start must be before the period start.'); return; }
        const source = calCmp.source.value, body = { ...base, source, start, end, spinupStart: spinup || null,
            validStart: cal.validStart.value || null, validEnd: cal.validEnd.value || null };
        if (source === 'selected') {
            if (!calSelected) { alert('Select a run in the results table first (or choose another parameter set).'); return; }
            body.params = calSelected.params; body.label = `run ${calSelected.id}`;
        }
        if (!confirm(`Run Wflow twice (before calibration and with the ${source === 'selected' ? `parameters of run ${calSelected.id}`
            : calCmp.source.selectedOptions[0].text.toLowerCase()}) for ${start} – ${end}?`)) return;
        calCmp.start.value = start; calCmp.end.value = end; if (spinup) calCmp.spinup.value = spinup;
        const res = await jsonLoader('wflow_calib_compare', body);
        if (res.status === 'error') { alert(res.message); return; }
        if (res.status === 'running' && res.message !== 'Comparison started.') { alert(res.message); return; }
        calPoll();
    });
}

calibrationManager();