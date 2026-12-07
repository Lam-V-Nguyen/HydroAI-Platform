import { calibrationParams, getCalibrationParam } from "./constant.js";
import { jsonLoader, stringToUTC, numberFormatter, appendToLog } from "./commonFunctions.js";


let activeProject = null, logInterval = null, lastOffsetHYD = 0, running = false;
export const isBusy = () => running;


export function esc(v) {
    return String(v ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

function overrideRowHtml(row = ['', '', '']) {
    return `<tr>${row.map((v, i) => `<td><input type="text" value="${esc(v)}"
        placeholder="${['MDU key', 'Value', 'Note'][i]}"></td>`).join('')}</tr>`;
}

export function fillOverrides(rows, table) {
    const tbody = table.querySelector('tbody');
    tbody.innerHTML = (rows && rows.length ? rows : [['', '', '']]).map(overrideRowHtml).join('');
}

export function updateLogSimulation(hydProject, key, logObject, progressBarObject, progressTextObject, 
    seconds, logFile, startOffset = 0, onFinish = null) {
    if (logInterval) { clearInterval(logInterval); logInterval = null; }
    activeProject = hydProject; lastOffsetHYD = startOffset; running = true;
    lastOffsetHYD = Number.isFinite(startOffset) ? startOffset : 0;
    const fetchLog = async () => {
        const res = await fetch(`/calibration_log_tail/${hydProject}?offset=${lastOffsetHYD}&log_file=${logFile}`);
        if (!res.ok) { 
            const txt = await res.text();
            progressTextObject.innerText = txt;
            console.error('log tail', res.status, txt); return; 
        }
        const data = await res.json();
        if (data.lines.length) appendToLog(logObject, data.lines.join("\n") + "\n");
        lastOffsetHYD = data.offset;
    };
    logInterval = setInterval(async () => {
        if (activeProject !== hydProject) { 
            clearInterval(logInterval); logInterval = null; running = false; return; 
        }
        try {
            await fetchLog();
            const statusRes = await jsonLoader('check_sim_status_calibration', { projectName: hydProject, key });
            progressTextObject.innerText = statusRes.message;
            progressBarObject.value = statusRes.progress;
            if (statusRes.status !== "running") {
                clearInterval(logInterval); logInterval = null; running = false; 
                await fetchLog(); appendToLog(logObject, statusRes.message + "\n");
                if (onFinish) await onFinish(statusRes);
            }
        } catch (error) {
            progressTextObject.innerText = `Error: ${error}`;
            clearInterval(logInterval); logInterval = null; running = false;
            if (onFinish) await onFinish({ status: 'error', message: String(error) });
        }
    }, seconds * 1000);
}

function parameterRowHtml(param) {
    const scale = param.scale || 'linear';
    return `
        <div class="parameter-row" data-param="${param.value}" title="MDU: ${param.value}">
            <div><input class="param-check" type="checkbox" ${param.checked ? 'checked' : ''}></div>
            <div>${param.name}</div>
            <div><input class="param-lower" type="text" value="${param.lower}" placeholder="Lower"></div>
            <div><input class="param-upper" type="text" value="${param.upper}" placeholder="Upper"></div>
            <div><select class="param-scale">
                <option value="linear" ${scale === 'linear' ? 'selected' : ''}>linear</option>
                <option value="log" ${scale === 'log' ? 'selected' : ''}>log</option>
            </select></div>
        </div>`;
}

export async function initParameterContainer(container, addParamKey, addParamBtn) {
    container.innerHTML = `
        <div class="parameter-header">
            <div>Use</div><div>Parameter</div>
            <div>Lower</div><div>Upper</div><div>Scale</div>
        </div>
        ${calibrationParams.map(parameterRowHtml).join('')}
    `;
    container.addEventListener('change', e => {
        const row = e.target.closest('.parameter-row');
        if (!row) return;
        const param = getCalibrationParam(row.dataset.param);
        if (!param) return;
        if (e.target.classList.contains('param-check')) param.checked = e.target.checked;
        if (e.target.classList.contains('param-lower')) param.lower = parseFloat(e.target.value);
        if (e.target.classList.contains('param-upper')) param.upper = parseFloat(e.target.value);
        if (e.target.classList.contains('param-scale')) param.scale = e.target.value;
    });
    addParamBtn.addEventListener('click', () => {
        // 'Key', 'Key_factor' or 'Key[i]', optionally followed by ', lower, upper'
        const [key = '', lo, hi] = addParamKey.value.split(',').map(s => s.trim());
        if (!/^[A-Za-z0-9_]+(\[\d+\])?$/.test(key)) {
            alert("Use 'Key', 'Key_factor' or 'Key[i]', optionally followed by ', lower, upper'\n(e.g. Secchidepth, 1, 8).");
            return;
        }
        if (getCalibrationParam(key)) { alert(`'${key}' is already in the list.`); return; }
        const isFactor = key.endsWith('_factor');
        const lower = (lo ?? '') !== '' ? Number(lo) : (isFactor ? 0.5 : 0);
        const upper = (hi ?? '') !== '' ? Number(hi) : (isFactor ? 1.5 : 1);
        if (!Number.isFinite(lower) || !Number.isFinite(upper)) { alert('Lower/upper must be numbers.'); return; }
        const param = { name: key, value: key, checked: true, lower, upper, scale: 'linear' };
        calibrationParams.push(param);
        container.insertAdjacentHTML('beforeend', parameterRowHtml(param)); addParamKey.value = '';
    });
}

// Open the observations removed by the quality control in a new browser tab (table + CSV download).
// The tab is opened after a server request, so a pop-up blocker may stop it: the CSV is then downloaded.
export function showRemovedObservations(rows, { title = 'Observations removed by the quality control (QC)',
    fileName = 'obs_qc_removed.csv', note = '' } = {}) {
    if (!Array.isArray(rows) || rows.length === 0) return;
    const cols = ['Time', 'depth', 'temperature', 'reason'];
    const cell = (v) => { const s = String(v ?? ''); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
    const csv = [cols.join(','), ...rows.map(r => cols.map(c => cell(r[c])).join(','))].join('\n');
    const csvUrl = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    const counts = rows.reduce((m, r) => (m[r.reason] = (m[r.reason] || 0) + 1, m), {});
    const fmtT = (v) => (v === null || v === undefined || v === '') ? '' : Number(v).toFixed(3);
    const html = `<!DOCTYPE html><html><head><meta charset="utf-8"><title>${esc(title)}</title><style>
        body { font-family: Arial, sans-serif; margin: 24px; color: #222; }
        h2 { margin: 0 0 6px 0; } p { margin: 4px 0 12px 0; color: #555; }
        table { border-collapse: collapse; font-size: 13px; }
        th, td { border: 1px solid #ccc; padding: 4px 10px; text-align: left; }
        th { background: #f0f0f0; position: sticky; top: 0; }
        tr:nth-child(even) td { background: #fafafa; } td.num { text-align: right; }
        a.btn { display: inline-block; padding: 6px 12px; background: #1f77b4; color: #fff; border-radius: 6px; text-decoration: none; }
    </style></head><body>
        <h2>${esc(title)}</h2>
        <p>${esc(note || `${rows.length} value(s) removed`)} · ${Object.entries(counts).map(([k, n]) => `${esc(k)}: ${n}`).join(' · ')}</p>
        <p><a class="btn" href="${csvUrl}" download="${esc(fileName)}">Download ${esc(fileName)}</a></p>
        <table><thead><tr><th>#</th><th>Time</th><th>Depth (m)</th><th>Temperature (°C)</th><th>Reason</th></tr></thead><tbody>
        ${rows.map((r, i) => `<tr><td class="num">${i + 1}</td><td>${esc(r.Time)}</td><td class="num">${esc(r.depth)}</td>
            <td class="num">${fmtT(r.temperature)}</td><td>${esc(r.reason)}</td></tr>`).join('')}
        </tbody></table></body></html>`;
    const win = window.open(URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' })), '_blank');
    if (!win) {
        // pop-up blocked -> download the CSV instead
        const a = document.createElement('a'); a.href = csvUrl; a.download = fileName;
        document.body.appendChild(a); a.click(); a.remove();
        alert(`The browser blocked the new tab, so the list of removed observations was downloaded as "${fileName}".\n` +
            'Allow pop-ups for this site to see it in a new tab next time.'
        );
    }
}

export function plotComparison(container, data) {
    const dfSim = data.sim, dfObs = data.obs, merge = data.merge, minMax = data.min_max;
    const depths = data.depth, metrics = data.metrics, totalRMSE = data.rmse;
    const initial = data.initial || null;              // run before calibration (optional)
    const calLabel = initial ? 'Calibrated' : 'Simulation';
    const fmtM = (m) => `RMSE = ${m?.[0] == null ? '--' : Number(m[0]).toFixed(3)}°C · ` +
        `Bias = ${m?.[2] == null ? '--' : (m[2] > 0 ? '+' : '') + Number(m[2]).toFixed(2)}°C · ` +
        `R² = ${m?.[1] == null ? '--' : Number(m[1]).toFixed(3)}`;
    const seriesOf = (rows, col) => {
        const x = [], y = [];
        (rows || []).forEach(row => {
            const time = stringToUTC(row.Time), raw = row[col];
            if (raw === null || raw === undefined || raw === '') return;
            const value = Number(raw);
            if (time && Number.isFinite(value)) { x.push(time); y.push(value); }
        });
        return { x, y };
    };
    if (!container || !Array.isArray(dfSim) || !Array.isArray(dfObs) ||
        !Array.isArray(depths) || depths.length === 0) {
        if (container) { container.innerHTML = '<p>No simulation or observation data available.</p>'; }
        return;
    }
    if (depths.length === 0) { container.innerHTML = '<p>No depth data available.</p>'; return; }
    const margin = { l: 65, r: 15, t: 65, b: 50 };
    container.innerHTML = `<div class="comparison-grid"></div>`;
    const chartGrid = container.querySelector('.comparison-grid');
    // Temperature plots
    depths.forEach((d, idx) => {
        const chart = document.createElement('div'); 
        chart.id = `comparison-${idx}`; chart.className = 'comparison-chart'; 
        chartGrid.appendChild(chart); 
        const obsCol = `obs_${d}`, simCol = `sim_${d}`, traces = [];
        const metric = metrics[String(d)], metricInit = initial?.metrics?.[String(d)];
        // Observation
        if (Array.isArray(dfObs) && dfObs.length > 0) { 
            const x = [], y = []; 
            dfObs.forEach(row => { 
                const time = stringToUTC(row.Time), rawValue = row[obsCol];
                // Skip missing observation values
                if (rawValue === null || rawValue === undefined || rawValue === '' ||
                    (typeof rawValue === 'string' && rawValue.trim() === '')
                ) { return; }
                const value = Number(rawValue);
                if (time && Number.isFinite(value)) { x.push(time); y.push(value); } 
            }); 
            if (x.length > 0) { 
                traces.push({ 
                    x, y, type: 'scatter', mode: 'lines+markers', name: `Observation`,
                    line: { color: '#d62728', width: 1.4 }, marker: { size: 3 }, 
                    opacity: 0.85, hovertemplate: 'Observation: %{y:.3f}°C<extra></extra>',
                });
            }
        }
        // Original scenario (before calibration)
        if (initial) {
            const { x, y } = seriesOf(initial.sim, simCol);
            if (x.length > 0) {
                traces.push({
                    x, y, type: 'scatter', mode: 'lines', name: 'Original',
                    line: { color: '#7f7f7f', width: 1.3, dash: 'dash' }, opacity: 0.9,
                    hovertemplate: 'Original: %{y:.3f}°C<extra></extra>',
                });
            }
        }
        // Calibrated scenario
        if (Array.isArray(dfSim) && dfSim.length > 0) { 
            const { x, y } = seriesOf(dfSim, simCol);
            if (x.length > 0) { 
                traces.push({ 
                    x, y, type: 'scatter', mode: 'lines+markers', 
                    opacity: 0.85, name: calLabel, marker: { size: 3 },
                    line: { color: '#1f77b4', width: 1.4 }, 
                    hovertemplate: `${calLabel}: %{y:.3f}°C<extra></extra>`,
                });
            }
        }
        // Values not used in the line or the metrics: raw values removed by the QC (grey x, within 0.5 m of this
        // depth) and isolated jumps in this depth series (orange diamond). The y axis keeps the range of the data;
        // a value outside it is drawn at the edge as a triangle (the hover gives the real value).
        const ys = traces.flatMap(t => t.y).filter(Number.isFinite);
        let yRange = null;
        if (ys.length) {
            const lo = Math.min(...ys), hi = Math.max(...ys), pad = Math.max(0.3, 0.06 * (hi - lo));
            yRange = [lo - pad, hi + pad];
        }
        const addFlagged = (rows, name, color, symbol) => {
            if (!rows.length) return;
            const val = rows.map(r => Number(r.temperature));
            const out = (v) => yRange && v > yRange[1] ? 'triangle-up' : yRange && v < yRange[0] ? 'triangle-down' : symbol;
            traces.push({
                x: rows.map(r => stringToUTC(r.Time)), type: 'scatter', mode: 'markers', name, cliponaxis: false,
                y: val.map(v => yRange ? Math.min(yRange[1], Math.max(yRange[0], v)) : v),
                customdata: rows.map((r, i) => [val[i], r.depth, r.reason]),
                marker: { color, size: 8, symbol: val.map(out), line: { width: 1, color } },
                hovertemplate: `${name}: %{customdata[0]:.2f}°C at %{customdata[1]} m (%{customdata[2]})<extra></extra>`,
            });
        };
        addFlagged((data.removed || []).filter(r => Math.abs(Number(r.depth) - Number(d)) <= 0.5), 'Removed (QC)', '#7f7f7f', 'x');
        addFlagged((data.outliers || []).filter(r => Number(r.depth) === Number(d)), 'Outlier', '#ff7f0e', 'diamond-open');
        // Layout
        const layout = {
            title: {
                text: `<b>Station: ${data.station} - Water Depth: ${d} m</b>`, font: { size: 16 },
                x: 0.5, xref: 'paper', xanchor: 'center', y: 1, yref: 'paper', yanchor: 'bottom',
                pad: { b: (initial ? 30 : 15) + 10 }                 // = height of the metrics lines + gap
            },
            xaxis: {
                title: {text: `<b>Time<b>`, standoff: 15, 
                    font: { size: 14, family: 'Arial', weight: 700}
                },
                type: 'date', showgrid: true, gridcolor: 'rgba(0,0,0,0.15)',
                linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
            },
            yaxis: {
                title: {text: `<b>Temperature (°C)<b>`, standoff: 10, 
                    font: { size: 14, family: 'Arial', weight: 700}
                },
                showgrid: true, gridcolor: 'rgba(0,0,0,0.15)',
                linecolor: 'black', ticks: 'outside', ticklen: 6, 
                tickwidth: 1, tickcolor: 'black', ...(yRange ? { range: yRange } : {}),
            },
            legend: {
                x: 0.03, y: 0.95, xanchor: 'left', yanchor: 'top', bgcolor: 'rgba(255,255,255,0.65)',
                bordercolor: 'rgba(128,128,128,0.4)', borderwidth: 1, font: { size: 12 }
            },
            annotations: [{
                x: 0.5, y: 1, xref: 'paper', yref: 'paper', xanchor: 'center', yanchor: 'bottom', yshift: 2,
                text: initial ? `Original: ${fmtM(metricInit)}<br>Calibrated: ${fmtM(metric)}` : fmtM(metric),
                showarrow: false, align: 'center', font: { size: 12 }
            }],
            margin: { ...margin, t: (initial ? 30 : 15) + 40 }, autosize: true, hovermode: 'x unified'
        };
        const config = { responsive: true, displaylogo: false };
        Plotly.newPlot(chart, traces, layout, config).then(() => {
            requestAnimationFrame(() => { Plotly.Plots.resize(chart)})
        });
    });
    // Parity plot
    const parityChart = document.createElement('div');
    parityChart.className = 'comparison-chart';
    chartGrid.appendChild(parityChart);
    const traces = [], minValue = minMax[0], maxValue = minMax[1];
    const depthColors = [ '#1f77b4', '#ff7f0e', '#2ca02c',
        '#9467bd', '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf'
    ];
    // Calibrated = filled markers, initial = open markers, same colour per depth
    const pairsOf = (rows, depth) => {
        const obsCol = `obs_${depth}`, simCol = `sim_${depth}`, x = [], y = [];
        (rows || []).forEach(row => {
            const obs = Number(row[obsCol]), sim = Number(row[simCol]);
            if (row[obsCol] != null && row[simCol] != null && Number.isFinite(obs) && Number.isFinite(sim)) { x.push(obs); y.push(sim); }
        });
        return { x, y };
    };
    const traceDepth = [];
    depths.forEach((depth, index) => {
        const color = depthColors[index % depthColors.length];
        if (initial) {
            const { x, y } = pairsOf(initial.merge?.[String(depth)], depth);
            if (x.length) { traces.push({ x, y, type: 'scatter', mode: 'markers', name: `Original ${depth} m`,
                legendgroup: `d${index}`, marker: { color, size: 6, opacity: 0.6, symbol: 'circle-open' } }); traceDepth.push(index); }
        }
        const { x, y } = pairsOf(merge[String(depth)], depth);
        if (x.length) { traces.push({ x, y, type: 'scatter', mode: 'markers',
            name: initial ? `Calibrated ${depth} m` : `Depth ${depth} m`, legendgroup: `d${index}`,
            marker: { color, size: 6, opacity: 0.5 } }); traceDepth.push(index); }
    });
    // Add 1:1 line
    traces.push({
        x: [minValue, maxValue], y: [minValue, maxValue], 
        type: 'scatter', mode: 'lines', name: 'Line 1:1', showlegend: false,
        line: { color: 'black', dash: 'dash', width: 1.5 }, hoverinfo: 'skip'
    }); traceDepth.push(-1);
    // Depth combobox: one depth (default: the first) or all depths. The legend sits under the plot in two
    // columns (Original | Calibrated), so it never covers points; the bottom margin grows with its rows.
    const shownDepths = depths.map((_, k) => k).filter(k => traceDepth.includes(k));
    const visibleFor = (k) => traceDepth.map(t => t === -1 || k === null || t === k);
    // Own margins for this chart: narrower sides leave more room for a 4-column legend
    const pm = { ...margin, l: 52, r: 6 };
    const plotWidth = Math.max(200, (parityChart.clientWidth || 600) - pm.l - pm.r);
    const legendCols = 4;
    const colW = Math.floor(plotWidth / legendCols);
    const legendTextW = Math.max(30, colW - 44);          // entrywidth = text only (symbol ≈ 40 px in front)
    if (colW < 120) {                                     // narrow chart: short names so the text fits its column
        traces.forEach(t => { if (t.name) t.name = t.name.replace(/^Original /, 'Orig. ').replace(/^Calibrated /, 'Cal. '); });
    }
    const legendRows = (k) => Math.ceil(traceDepth.filter(t => t !== -1 && (k === null || t === k)).length / legendCols);
    const bottomFor = (k) => 52 + 16 * legendRows(k);
    const firstDepth = shownDepths.length ? shownDepths[0] : null;
    traces.forEach((t, i) => { t.visible = visibleFor(firstDepth)[i]; });
    const depthButtons = [
        ...shownDepths.map(k => ({ label: `Depth ${depths[k]} m`, method: 'update',
            args: [{ visible: visibleFor(k) }, { 'margin.b': bottomFor(k) }] })),
        { label: 'All depths', method: 'update', args: [{ visible: visibleFor(null) }, { 'margin.b': bottomFor(null) }] },
    ];
    // Plotly layout
    const layout = {
        title: {
            text: `<b>Simulation vs. Observation (Station: ${data.station})</b>`, font: { size: 16 },
            x: 0.5, xref: 'paper', xanchor: 'center', y: 1, yref: 'paper', yanchor: 'bottom', pad: { b: 25 }
        },
        xaxis: {
            title: {text: `<b>Observation (°C)<b>`, standoff: 15, 
                font: { size: 14, family: 'Arial', weight: 700}
            }, 
            range: [minValue, maxValue], showline: true, 
            linewidth: 1, linecolor: 'black', ticks: 'outside',
            ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
        },
        yaxis: {
            title: {text: `<b>Simulation (°C)<b>`, standoff: 4, 
                font: { size: 14, family: 'Arial', weight: 700}
            },
            range: [minValue, maxValue], showline: true, linewidth: 1, 
            linecolor: 'black', ticks: 'outside', ticklen: 6, 
            tickwidth: 1, tickcolor: 'black',
        },
        legend: {
            orientation: 'h', entrywidth: legendTextW, entrywidthmode: 'pixels', itemwidth: 30,
            x: 0, xanchor: 'left', y: 0, yref: 'container', yanchor: 'bottom', tracegroupgap: 0,
            bgcolor: 'rgba(0,0,0,0)', font: { size: 10 }, traceorder: 'normal'
        },
        annotations: [{
            x: 0.5, y: 1, xref: 'paper', yref: 'paper', xanchor: 'center', yanchor: 'bottom', yshift: 2,
            text: initial
                ? `Total RMSE: Original = ${initial.rmse == null ? '--' : Number(initial.rmse).toFixed(3)}°C → ` +
                  `Calibrated = ${totalRMSE == null ? '--' : Number(totalRMSE).toFixed(3)}°C`
                : `Total RMSE = ${totalRMSE == null ? '--' : Number(totalRMSE).toFixed(3)}°C`,
            showarrow: false, align: 'center', font: { size: 12 }
        }],
        updatemenus: [{
            type: 'dropdown', buttons: depthButtons, active: 0, showactive: true,
            x: 0.01, xanchor: 'left', y: 0.99, yanchor: 'top',                   // top-left corner, over the plot
            pad: { r: 0, t: 0, b: 0, l: 0 },
            bgcolor: 'rgba(255,255,255,0.9)', bordercolor: 'rgba(128,128,128,0.6)', font: { size: 12 }
        }],
        margin: { ...pm, t: 49, b: bottomFor(firstDepth) }, autosize: true, hovermode: 'closest'
    };
    const config = { responsive: true, displaylogo: false };
    // Plotly puts legend text 40 px after the entry start even with the minimum itemwidth (30):
    // move it closer to the marker after every redraw (also after a depth is chosen in the combobox)
    const tightenLegend = () => parityChart.querySelectorAll('.legend .legendtext')
        .forEach(t => t.setAttribute('x', 26));
    Plotly.newPlot(parityChart, traces, layout, config).then(() => {
        parityChart.on('plotly_afterplot', tightenLegend); tightenLegend();
        requestAnimationFrame(() => { Plotly.Plots.resize(parityChart)})
    });
}

export function plotOptuna(container, trials, importance, key) {
    if (!container || !Array.isArray(trials) || trials.length === 0) {
        container.innerHTML = '<p>No optimal trial data available.</p>'; return;
    }
    const validTrials = trials.filter(
        trial =>
            trial.value !== null && trial.value !== undefined &&
            Number.isFinite(Number(trial.value))
    );
    if (validTrials.length === 0) {
        container.innerHTML = '<p>No valid trial results available.</p>'; return;
    }
    const values = validTrials.map(trial => Number(trial.value));
    const trialNumbers = validTrials.map((trial, index) => trial.number ?? index);
    const maximize = key === 'R2', better = (a, b) => maximize ? a > b : a < b;
    const bestValue = maximize ? Math.max(...values) : Math.min(...values);
    container.innerHTML = `
        <div class="optuna-chart-grid">
            <div class="optuna-chart" id="optuna-convergence"></div>
            <div class="optuna-chart" id="optuna-distribution"></div>
            <div class="optuna-chart" id="optuna-importance"></div>
            <div class="optuna-chart" id="optuna-sensitivity"></div>
        </div>
    `;
    let currentBest = maximize ? -Infinity : Infinity, name, y1, x2, unit;
    const cumulativeBest = values.map(value => {
        if (better(value, currentBest)) currentBest = value; return currentBest;
    });
    if (key === 'R2') {
        y1 = 'Highest R²'; x2 = 'R²'; name = 'R²'; unit = '';
    } else {
        y1 = `Smallest ${key} (°C)`; x2 = `${key} (°C)`; name = key; unit = ' (°C)';
    }
    // Convergence Process
    Plotly.newPlot(
        'optuna-convergence',
        [{
            x: trialNumbers, y: cumulativeBest, type: 'scatter',
            mode: 'lines', name: 'Best target so far', line: { width: 2 }
        }],
        {
            title: {
                text: "Optimal Convergence Process", font: { size: 20, weight: "bold" }
            },
            xaxis: { 
                title: {text: '<b>Iterations (Trials)<b>', standoff: 15, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
            }, 
            yaxis: { 
                title: {text: `<b>${y1}<b>`, standoff: 10, 
                    font: { size: 16, family: 'Arial', weight: 700 }
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black',
            },
            margin: { l: 70, r: 30, t: 60, b: 60 }, hovermode: 'x unified'
        },
        { responsive: true, displaylogo: false }
    );
    // Error handling for the Optuna distribution plot
    Plotly.newPlot(
        'optuna-distribution',
        [{
            x: values, type: 'histogram', name: name, nbinsx: 25, opacity: 0.75
        },
        {
            x: [bestValue, bestValue], y: [0, Math.max(1, values.length)],
            type: 'scatter', mode: 'lines', name: `Best: ${bestValue.toFixed(4)}`,
            line: { dash: 'dash', width: 2 }
        }],
        {
            title: {
                text: 'Error Distribution Across Trials', font: { size: 20, weight: "bold" }
            },
            xaxis: { 
                title: {text: `<b>${x2}<b>`, standoff: 15, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
            }, 
            yaxis: { 
                title: {text: '<b>Number of Trials<b>', standoff: 10, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black',
            },
            legend: {
                x: 1, y: 1, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(255,255,255,0.7)', bordercolor: 'gray', borderwidth: 1
            },
            margin: { l: 70, r: 30, t: 60, b: 60 }, bargap: 0.05
        },
        { responsive: true, displaylogo: false }
    );
    const importanceNames = importance.map(item => item[0]);
    const importanceValues = importance.map(item => item[1]);
    // Parameter Importance
    Plotly.newPlot(
        'optuna-importance',
        [{
            x: importanceValues, y: importanceNames, type: 'bar', orientation: 'h',
            marker: {
                color: importanceValues, colorscale: 'Viridis', showscale: false
            },
            text: importanceValues.map(value => `${(value * 100).toFixed(1)}%`),
            textposition: 'outside', font: { size: 14 },
            hovertemplate:'%{y}<br>Importance: %{x:.3f}<extra></extra>'
        }],
        {
            title: { text: 'Importance of Parameters', font: { size: 20, weight: "bold" }},
            xaxis: {
                title: {text: '<b>Relative Importance<b>', standoff: 15, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                range: [0, Math.max(...importanceValues, 0.1) * 1.15],
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
            }, 
            yaxis: {
                title: {text: '', standoff: 10},
                tickfont: { size: 17, family: 'Arial', weight: 700 },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black',
            },
            margin: { l: 100, r: 60, t: 60, b: 60 }
        },
        { responsive: true, displaylogo: false }
    );
    const mostImportantParam = importanceNames.length > 0 
        ? importanceNames[importanceNames.length - 1] : null;
    if (!mostImportantParam) {
        document.getElementById('optuna-sensitivity').innerHTML =
            '<p>No parameter data available.</p>';
        return;
    }
    const sensitivityColumn = `params_${mostImportantParam}`;
    const sensitivityData = validTrials
        .map(trial => ({
            x: Number(trial[sensitivityColumn]), y: Number(trial.value), trial: trial.number
        }))
        .filter(item => Number.isFinite(item.x) && Number.isFinite(item.y));
    const bestTrial = validTrials.reduce(
        (best, trial) => better(Number(trial.value), Number(best.value)) ? trial : best, validTrials[0]
    );
    const bestParamValue = Number(bestTrial[sensitivityColumn]);
    const xLabel = calibrationParams.find(
        param => param.value === mostImportantParam
    )?.name ?? mostImportantParam;
    Plotly.newPlot(
        'optuna-sensitivity',
        [{
            x: sensitivityData.map(item => item.x), y: sensitivityData.map(item => item.y),
            type: 'scatter', mode: 'markers', name: 'Trials',
            marker: { 
                size: 6, opacity: 0.9, color: sensitivityData.map(item => item.y),
                colorscale: 'RdBu', showscale: false,
                colorbar: {title: { text: `<b>${name}${unit}</b>`, side: 'right' }}
            },
            text: sensitivityData.map(item => `Trial ${item.trial}`),
            hovertemplate:
                `${xLabel}: %{x}<br>` + `${name}: %{y:.4f}${unit}<br>` + `%{text}<extra></extra>`
        },
        {
            x: [bestParamValue, bestParamValue], y: [Math.min(...values),Math.max(...values)],
            type: 'scatter', mode: 'lines', name: `Best: ${numberFormatter(bestParamValue)}`,
            line: { dash: 'dash', width: 2 }
        }],
        {
            title: {
                text: `Sensitivity Analysis: ${xLabel} - ${mostImportantParam}`,
                font: { size: 20, weight: "bold" }
            },
            xaxis: { 
                title: {text: `<b>${xLabel} (${mostImportantParam})<b>`, standoff: 15, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black', showgrid: true,
            }, 
            yaxis: { 
                title: {text: `<b>${x2}<b>`, standoff: 10, 
                    font: { size: 16, family: 'Arial', weight: 700}
                },
                showline: true, linewidth: 1, linecolor: 'black', ticks: 'outside',
                ticklen: 6, tickwidth: 1, tickcolor: 'black',
            },
            legend: {
                x: 1, y: 1, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(255,255,255,0.7)', bordercolor: 'gray', borderwidth: 1
            },
            margin: { l: 70, r: 30, t: 60, b: 60 }, hovermode: 'closest'
        },
        { responsive: true, displaylogo: false }
    );
}

export function updateLogOptimization(project, key, logObject, progressBarObject, progressTextObject, resultsObject, seconds, logFile, onFinish=false) {
    activeProject = project; running = true; lastOffsetHYD = 0;
    // Prevent multiple polling intervals
    if (logInterval !== null) { clearInterval(logInterval); logInterval = null; }
    const pollStatus = async () => {
        if (activeProject !== project) { clearInterval(logInterval); logInterval = null; }
        try {
            const content = { projectName: project, key: key };
            const statusRes = await jsonLoader('check_optimization_status_calibration', content);
            if (progressTextObject !== null) { progressTextObject.innerText = statusRes.message; }
            if (progressBarObject !== null) { progressBarObject.value = statusRes.progress; }
            if (statusRes.status !== "running") {
                appendToLog(logObject, statusRes.message + "\n"); running = false;
                if (statusRes.best_params !== '' && statusRes.best_params) {
                    if (resultsObject) resultsObject.style.display = 'block';
                    // Update optimal parameter container
                    const bestParams = statusRes.best_params;
                    const container = document.querySelector('.parameter-optimal');
                    container.innerHTML = `
                        <div class="parameter-header-optimal">
                            <div>Parameter</div><div>Abbreviation</div><div>Value</div>
                        </div>
                        ${Object.entries(bestParams).map(([key, value]) => {
                            const param = calibrationParams.find(p => p.value === key) || { name: key, value: key };
                            return `
                                <div class="parameter-row-optimal" data-param="${param.value}">
                                    <div>${param.name}</div><div>${param.value}</div>
                                    <div><input type="text" value="${value}"></div>
                                </div>
                            `;
                        }).join('')}
                    `;
                }
                if (logInterval) { clearInterval(logInterval); logInterval = null; }
                if (statusRes.status === 'finished' && onFinish) { await onFinish(); }
            }
            const res = await fetch(`/calibration_log_tail/${project}?offset=${lastOffsetHYD}&log_file=${logFile}`);
            if (!res.ok) return;
            const data = await res.json();
            if (data.lines.length) appendToLog(logObject, data.lines.join("\n") + "\n");
            lastOffsetHYD = data.offset;
        } catch (error) { 
            if (resultsObject) resultsObject.style.display = 'none';
            alert("Error: " + (error.message || error)); running = false;
            clearInterval(logInterval); logInterval = null; 
            if (progressTextObject !== null) { 
                progressTextObject.innerText = "Error: " + (error.message || error); 
            }
        }
    }
    logInterval = setInterval(pollStatus, seconds * 1000); pollStatus(); 
}

export function updateLogResampling(project, key, logArea, progressBarObject, progressTextObject, seconds){
    activeProject = project; running = true;
    // Prevent multiple polling intervals
    if (logInterval !== null) { clearInterval(logInterval); logInterval = null; }
    const pollStatus = async () => {
        if (activeProject !== project) { clearInterval(logInterval); logInterval = null; running = false; return; }
        try {
            const content = { projectName: project, key: key };
            const statusRes = await jsonLoader('check_calibration', content);
            // Update progress
            if (typeof statusRes.progress === 'number') {
                progressBarObject.value = Math.max(0, Math.min(100, statusRes.progress));
            }
            // Update message
            if (statusRes.message) { progressTextObject.innerText = statusRes.message; }
            if (statusRes.status === "finished" || statusRes.status === "stopped") {
                progressBarObject.value = statusRes.progress; running = false;
                progressTextObject.innerText = statusRes.message || 'Resampling completed.';
                clearInterval(logInterval); logInterval = null;
            }
            if (statusRes.status === "failed") {
                progressTextObject.innerText = statusRes.message || 'Resampling failed.';
                running = false; clearInterval(logInterval); logInterval = null;
            }
            if (logArea && typeof statusRes.his === 'string') { 
                logArea.value = ''; appendToLog(logArea, statusRes.his); 
            }
        } catch (error) { 
            alert("Polling error: " + (error.message || error)); running = false;
            clearInterval(logInterval); logInterval = null; progressTextObject.innerText = 'Polling error.';
        }
    }
    pollStatus(); logInterval = setInterval(pollStatus, seconds * 1000);
}

export async function sensitivityRender(container, data, key) {
    if (!data || data.length === 0) { return; }
    const parameters = Object.keys(data[0]).filter(k => k !== key);
    const variables = [...parameters, key];
    const sensitivityColumns = 2, rowHeight = 300;
    const sensitivityRows = Math.ceil(parameters.length / sensitivityColumns);
    const traces = [], z = [], text = [];
    variables.forEach(v1 => {
        const row = [], textRow = [];
        variables.forEach(v2 => {
            const pairs = data
                .map(row => [Number(row[v1]), Number(row[v2])])
                .filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y));
            const x = pairs.map(p => p[0]), y = pairs.map(p => p[1]);
            const corr = pearsonCorrelation(x, y);
            row.push(corr);
            textRow.push(Number.isFinite(corr) ? corr.toFixed(3) : "");
        });
        z.push(row); text.push(textRow);
    });
    // Reverse Y direction so first variable is at the top
    const zReversed = z.slice().reverse();
    const textReversed = text.slice().reverse();
    const yReversed = variables.slice().reverse();
    traces.push({
        type: "heatmap", z: zReversed, text: textReversed, texttemplate: "%{text}",
        x: variables, y: yReversed, xaxis: "x", yaxis: "y",
        zmin: -1, zmax: 1, colorscale: "RdBu", textfont: { size: 13 }, colorbar: { title: "Pearson" },
        hovertemplate: "%{x} vs %{y}<br>" + "r = %{z:.3f}" +  "<extra></extra>"
    });
    // Sensitivity plots
    parameters.forEach((parameter, index) => {
        const validData = data
            .map(row => ({ x: Number(row[parameter]), y: Number(row[key]) }))
            .filter(row => Number.isFinite(row.x) && Number.isFinite(row.y));
        if (validData.length === 0) { return; }
        const x = validData.map(d => d.x), y = validData.map(d => d.y);
        const row = Math.floor(index / 2), col = index % 2;
        const subplotIndex = row * 2 + col + 2;
        const xAxisName = subplotIndex === 1 ? "x" : `x${subplotIndex}`;
        const yAxisName = subplotIndex === 1 ? "y" : `y${subplotIndex}`;
        traces.push({
            type: "scatter", x: x, y: y, mode: "markers", xaxis: xAxisName,
            yaxis: yAxisName, marker: { size: 8, opacity: 0.7 }, 
            name: parameter, showlegend: false,
            hovertemplate: `${parameter}: %{x}<br>` + `${key}: %{y:.4f}` + `<extra></extra>`
        });
        if (validData.length >= 2) {
            const meanX = x.reduce((a, b) => a + b, 0) / x.length;
            const meanY = y.reduce((a, b) => a + b, 0) / y.length;
            let numerator = 0, denominator = 0;
            for (let i = 0; i < x.length; i++) {
                numerator += (x[i] - meanX) * (y[i] - meanY);
                denominator += (x[i] - meanX) ** 2;
            }
            if (denominator !== 0) {
                const slope = numerator / denominator;
                const intercept = meanY - slope * meanX;
                const minX = Math.min(...x), maxX = Math.max(...x);
                traces.push({
                    type: "scatter", x: [minX, maxX],
                    y: [slope * minX + intercept, slope * maxX + intercept],
                    mode: "lines", xaxis: xAxisName, yaxis: yAxisName,
                    line: { dash: "dash", width: 2 },
                    hoverinfo: "skip", showlegend: false
                });
            }
        }
    });
    const layout = {
        height: Math.max(500, sensitivityRows * rowHeight),
        margin: { l: 20, r: 30, t: 80, b: 60 },
        title: {
            text: "Correlation Analysis", font: { size: 24, weight: "bold" }
        },
        xaxis: {
            domain: [0.00, 0.28], tickangle: 0, automargin: true, showgrid: false, fixedrange: true
        },
        yaxis: {
            domain: [0.20, 0.80], tickangle: -90, automargin: true, showgrid: false, fixedrange: true
        }, annotations: []
    };
    parameters.forEach((parameter, index) => {
        const validData = data
            .map(row => ({ x: Number(row[parameter]), y: Number(row[key])}))
            .filter(row => Number.isFinite(row.x) && Number.isFinite(row.y));
        if (validData.length === 0) { return; }
        const x = validData.map(d => d.x), y = validData.map(d => d.y);
        const r = pearsonCorrelation(x, y);
        const row = Math.floor(index / 2), col = index % 2;
        const subplotIndex = row * 2 + col + 2;
        const xAxisName = subplotIndex === 1 ? "xaxis" : `xaxis${subplotIndex}`;
        const yAxisName = subplotIndex === 1 ? "yaxis" : `yaxis${subplotIndex}`;
        const xDomain = col === 0 ? [0.34, 0.64] : [0.70, 1.00], gap = 0.21;
        const plotHeight = (1 - gap * (sensitivityRows - 1)) / sensitivityRows;
        const yTop = 1 - row * (plotHeight + gap), yBottom = yTop - plotHeight;
        layout[xAxisName] = {
            domain: xDomain,
            anchor: subplotIndex === 2 ? "y2" : `y${subplotIndex}`,
            title: {text: `<b>${parameter}</b>`, font: { size: 13 }, standoff: 0 },
            tickangle: 0, automargin: true, showgrid: true,
            zeroline: true, showline: true, ticks: "outside"
        };
        layout[yAxisName] = {
            domain: [ yBottom, yTop ],
            anchor: subplotIndex === 2 ? "x2" : `x${subplotIndex}`,
            title: {text: `<b>${key}</b>`, font: { size: 13 }, standoff: 0 },
            tickangle: -90, tickpadding: 0, ticklen: 3, 
            automargin: true, showgrid: true
        };
        const annotationX = col === 0 ? 0.495 : 0.85;
        layout.annotations.push({
            x: annotationX, y: yTop - 0.015, xref: "paper", yref: "paper",
            xanchor: "center", yanchor: "bottom",
            text:
                `<b>${parameter} vs ${key}</b><br>` +
                `<span style="font-size:12px">` +
                `Pearson r = ${r.toFixed(3)}</span>`,
            showarrow: false, font: { size: 15 }
        });
    });
    Plotly.newPlot(
        container, traces, layout, { responsive: true, displaylogo: false }
    );
}

function pearsonCorrelation(x, y) {
    if (x.length !== y.length || x.length < 2) { return NaN; }
    const meanX = x.reduce((a, b) => a + b, 0) / x.length;
    const meanY = y.reduce((a, b) => a + b, 0) / y.length;
    let numerator = 0, denominatorX = 0, denominatorY = 0;
    for (let i = 0; i < x.length; i++) {
        const dx = x[i] - meanX, dy = y[i] - meanY;
        numerator += dx * dy; denominatorX += dx * dx; denominatorY += dy * dy;
    }
    const denominator = Math.sqrt(denominatorX * denominatorY);
    if (denominator === 0) { return NaN; }
    return numerator/Math.sqrt(denominatorX * denominatorY);
}
