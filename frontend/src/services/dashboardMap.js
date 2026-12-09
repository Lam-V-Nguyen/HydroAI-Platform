// Dashboard map (Leaflet) – centred on the SIMULATION RESULTS:
//  - HYD/WAQ fields on the computational mesh (canvas), coloured by variable/layer/time
//  - HYD/WAQ monitoring stations (click to select the station for the profile & time series)
//  - Alert zones at stations exceeding thresholds
//  - Context layers: lake boundary, catchment, rivers, sample depths, project GIS layers
//  - Layer on/off list in the sidebar (saved in localStorage) + legend with colour scale

import { icon } from './icons.js';
import { cssVar, seriesColors } from './dashboardCharts.js';

const L = window.L;
const LAYER_STATE_KEY = 'dash-layer-state-v2';
const BASEMAP_KEY = 'dash-basemap';

export const BASEMAPS = {
    dark: {
        label: 'Dark', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}',
        attribution: 'Tiles &copy; Esri, HERE, Garmin, &copy; OpenStreetMap', maxZoom: 16,
    },
    satellite: {
        label: 'Satellite', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        attribution: 'Tiles &copy; Esri', maxZoom: 19,
    },
    light: {
        label: 'Light', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
        attribution: 'Tiles &copy; Esri, HERE, Garmin, &copy; OpenStreetMap', maxZoom: 16,
    },
    osm: {
        label: 'OSM', url: 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
        attribution: '&copy; OpenStreetMap contributors', maxZoom: 19,
    },
};

// Colour scales per variable type (low -> high)
export const PALETTES = {
    thermal: ['#1e3a8a', '#2563eb', '#06b6d4', '#a3e635', '#facc15', '#f97316', '#dc2626'],
    haline: ['#0c4a6e', '#0284c7', '#22d3ee', '#a7f3d0', '#fef9c3'],
    speed: ['#0f172a', '#1e3a8a', '#7c3aed', '#db2777', '#f97316', '#fde047'],
    level: ['#312e81', '#4f46e5', '#38bdf8', '#a5f3fc'],
    depth: ['#a5f3fc', '#38bdf8', '#2563eb', '#4c1d95', '#1e1b4b'],
    quality: ['#10b981', '#a3e635', '#facc15', '#f97316', '#dc2626', '#7f1d1d'],
    quality_rev: ['#7f1d1d', '#dc2626', '#f97316', '#facc15', '#a3e635', '#10b981'],
    bathymetry: ['#22d3ee', '#3b82f6', '#8b5cf6', '#ec4899', '#f97316', '#fde047'],
    flow: ['#1e3a8a', '#2563eb', '#06b6d4', '#67e8f9', '#fde047', '#f97316'],
    speed_light: ['#bae6fd', '#a5f3fc', '#a7f3d0', '#fef08a', '#fdba74', '#fca5a5'],
};

export const LAYER_DEFS = [
    { key: 'field', label: 'Simulation field', kind: 'gradient', on: true },
    { key: 'stations', label: 'Observation stations', kind: 'point', color: '#e879f9', icon: 'eye', on: true },
    { key: 'alerts', label: 'Alert zones', kind: 'zone', color: '#f43f5e', on: true },
    // context: true -> always listed, only enabled when the project has the matching file in <project>/others
    { key: 'lake', label: 'Lake boundary', kind: 'polygon', color: '#38bdf8', on: true, context: true, file: 'lake*.geojson' },
    { key: 'catchment', label: 'Catchment', kind: 'polygon-dashed', color: '#a3e635', on: false, context: true, file: 'catchment*.geojson' },
    { key: 'rivers', label: 'River network', kind: 'line', color: '#60a5fa', on: false, context: true, file: 'river*.geojson' },
    { key: 'bathymetry', label: 'Bathymetry points', kind: 'gradient', palette: 'bathymetry', on: false, context: true, file: 'bathymetry*.csv / depth*.csv' },
    // Extra layers: can only be enabled when the project has data (see setAvailability / registerExtra)
    { key: 'movement', label: 'Flow movement (HYD)', kind: 'gradient', palette: 'speed_light', on: false, extra: true },
    { key: 'pollution', label: 'Pollutant spread (WAQ)', kind: 'gradient', palette: 'quality', on: false, extra: true },
    { key: 'wflow', label: 'Wflow results', kind: 'gradient', palette: 'flow', on: false, extra: true },
    { key: 'wflow3d', label: 'Wflow 3D', kind: 'gradient', palette: 'flow', on: false, extra: true },
];

// Colour helpers
function hexToRgb(h) { const n = parseInt(h.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; }

export function paletteColor(t, palette) {
    const stops = PALETTES[palette] || PALETTES.thermal;
    if (t === null || t === undefined || Number.isNaN(t)) return null;
    const x = Math.max(0, Math.min(1, t)) * (stops.length - 1);
    const i = Math.min(stops.length - 2, Math.floor(x)), f = x - i;
    const a = hexToRgb(stops[i]), b = hexToRgb(stops[i + 1]);
    return `rgb(${Math.round(a[0] + (b[0] - a[0]) * f)},${Math.round(a[1] + (b[1] - a[1]) * f)},${Math.round(a[2] + (b[2] - a[2]) * f)})`;
}

export function paletteCss(palette, dir = 'to right') {
    return `linear-gradient(${dir}, ${(PALETTES[palette] || PALETTES.thermal).join(', ')})`;
}

function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

export function fmtVal(v, unit = '') {
    if (v === null || v === undefined || Number.isNaN(v)) return '-';
    if (v === 0) return unit ? `0${unit}` : '0';
    const a = Math.abs(v);
    const s = a >= 1000 ? v.toFixed(0) : a >= 100 ? v.toFixed(1) : a >= 1 ? v.toFixed(2) : a >= 0.01 ? v.toFixed(3) : v.toExponential(2);
    return unit ? `${s}${unit}` : s;
}

function loadState() { try { return JSON.parse(localStorage.getItem(LAYER_STATE_KEY)) || {}; } catch (e) { return {}; } }
function saveState(s) { try { localStorage.setItem(LAYER_STATE_KEY, JSON.stringify(s)); } catch (e) { /* ignore */ } }

// ======================================================================
export class DashboardMap {
    constructor({ mapId, legendEl, layerListEl, switchEl, coordsEl, toggleAllBtn, onExpand, onStationSelect }) {
        this.mapId = mapId; this.legendEl = legendEl; this.layerListEl = layerListEl; this.switchEl = switchEl;
        this.coordsEl = coordsEl; this.toggleAllBtn = toggleAllBtn; this.onExpand = onExpand; this.onStationSelect = onStationSelect;
        this.map = null; this.base = null; this.groups = {};
        this.defs = LAYER_DEFS.map(d => ({ ...d }));
        this.state = { ...Object.fromEntries(this.defs.map(d => [d.key, d.on])), ...loadState() };
        this.meshBounds = null; this.contextBounds = null;
        this.meshLayers = [];      // L.Polygon by cell index
        this.field = null;         // {values, min, max, label, unit, palette}
        this.stationLookup = {};   // station name -> [lat, lon]
        this.stationMarkers = {};
        this.selectedStation = null;
        this.alertMarkers = {};
        this.scaleMode = localStorage.getItem('dash-scale-mode') || 'fixed';
        this.extraHandlers = {};          // key -> async (on) => {...}  (extra layers)
        this.availability = {};           // key -> {available, ready, reason}
        this.baseAvail = {};              // key -> {available, reason}  (field, stations, alerts, base layers)
        this.extraLegends = {};           // key -> {title, palette, min, max, note} | [ ... ]
        this.settingsHandlers = {};       // key -> (btn) => open the settings panel
        this.loadingKeys = new Set();
        this.rawField = null;
        // Context layers can hold several files (one per Wflow scenario / depth upload) – see setContext
        this.contextItems = {};           // key -> [{id, label}]
        this.itemLayers = {};             // key -> {id: L.Layer}
        this.expanded = new Set();        // context keys whose file list is open in the Map Layers panel
    }

    setScaleMode(mode) {
        this.scaleMode = mode;
        try { localStorage.setItem('dash-scale-mode', mode); } catch (e) { /* ignore */ }
        if (this.rawField) this.setField(this.rawField);
    }

    // init
    init() {
        this.map = L.map(this.mapId, {
            zoomControl: false, attributionControl: true, minZoom: 3, zoomSnap: 0.25, zoomDelta: 0.5,
        }).setView([62.476969, 6.471598], 12);
        L.control.scale({ position: 'bottomleft', imperial: false, maxWidth: 140 }).addTo(this.map);
        this.map.createPane('field'); this.map.getPane('field').style.zIndex = 390;
        this.map.createPane('zones'); this.map.getPane('zones').style.zIndex = 420;
        this.canvas = L.canvas({ padding: 0.4, pane: 'field', tolerance: 1 });
        this.map.on('mousemove', (e) => this.showCoords(e.latlng));
        this.renderBasemapSwitch();
        this.setBasemap(localStorage.getItem(BASEMAP_KEY) || 'dark');
        document.getElementById('map-zoom-in')?.addEventListener('click', () => this.map.zoomIn());
        document.getElementById('map-zoom-out')?.addEventListener('click', () => this.map.zoomOut());
        document.getElementById('map-home')?.addEventListener('click', () => this.fit());
        document.getElementById('map-expand')?.addEventListener('click', () => this.onExpand && this.onExpand());
        this.toggleAllBtn?.addEventListener('click', () => this.toggleAll());
        this.renderLayerList();
        return this;
    }

    renderBasemapSwitch() {
        if (!this.switchEl) return;
        this.switchEl.innerHTML = Object.entries(BASEMAPS).map(([k, b]) => `<button data-basemap="${k}">${b.label}</button>`).join('');
        this.switchEl.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-basemap]');
            if (btn) this.setBasemap(btn.dataset.basemap);
        });
    }

    setBasemap(key) {
        const def = BASEMAPS[key] || BASEMAPS.dark;
        if (this.base) this.map.removeLayer(this.base);
        this.base = L.tileLayer(def.url, { attribution: def.attribution, subdomains: def.subdomains || 'abc', maxNativeZoom: def.maxZoom, maxZoom: 20 }).addTo(this.map);
        this.base.bringToBack();
        try { localStorage.setItem(BASEMAP_KEY, key); } catch (e) { /* ignore */ }
        this.switchEl?.querySelectorAll('[data-basemap]').forEach(b => b.classList.toggle('active', b.dataset.basemap === key));
    }

    showCoords(latlng) {
        if (!this.coordsEl) return;
        let txt = `${latlng.lat.toFixed(5)}°N  ${latlng.lng.toFixed(5)}°E`;
        if (this.hoverValue !== undefined && this.hoverValue !== null && this.field) {
            txt += `  ·  ${fmtVal(this.hoverValue, this.field.unit)}`;
        }
        this.coordsEl.textContent = txt;
    }

    _addGroup(key, group) {
        if (this.groups[key]) this.map.removeLayer(this.groups[key]);
        this.groups[key] = group;
        const def = this.defs.find(d => d.key === key);
        if (this.state[key] ?? def?.on ?? true) group.addTo(this.map);   // default from LAYER_DEFS (on: false -> hidden)
    }

    // Mesh + field
    setMesh(mesh) {
        this.meshLayers = [];
        const ok = !!mesh?.features?.length;
        this._setBase('field', ok, 'No map results (HYD/WAQ *_map) in this project');
        if (!ok) {
            this.field = null; this.rawField = null; this.meshBounds = null;
            this._addGroup('field', L.layerGroup()); this.renderLayerList(); this.renderLegend(); return;
        }
        const group = L.layerGroup();
        mesh.features.forEach((f, i) => {
            const ring = f.geometry.coordinates[0];
            if (!ring || ring.length < 4) { this.meshLayers.push(null); return; }
            const poly = L.polygon(ring.map(([x, y]) => [y, x]), {
                renderer: this.canvas, pane: 'field', stroke: true, weight: 0.3, color: 'rgba(10,18,32,0.35)',
                fillOpacity: 0.85, fillColor: '#1e293b', interactive: true,
            });
            poly.on('mouseover', () => { this.hoverValue = this.field?.values?.[i]; });
            poly.on('mouseout', () => { this.hoverValue = null; });
            poly.on('click', (e) => {
                const v = this.field?.values?.[i];
                L.popup({ closeButton: false }).setLatLng(e.latlng)
                    .setContent(`<div class="popup-title">${esc(this.field?.label || 'Value')}</div>
                        <div class="popup-kv"><span>Cell</span><span>#${i}</span><span>Value</span><span>${fmtVal(v, this.field?.unit)}</span>
                        <span>Time</span><span>${esc((this.field?.time || '').replace('T', ' ').slice(0, 16))}</span></div>`)
                    .openOn(this.map);
            });
            this.meshLayers.push(poly);
            group.addLayer(poly);
        });
        this._addGroup('field', group);
        this.meshBounds = L.latLngBounds(mesh.bounds);
        this.renderLayerList(); this.renderLegend();
    }

    setField(field) {
        // field: {values, min, max, label, unit, palette, time}
        this.rawField = field;
        // Colour scale: 'fixed' = P2–P98 over the whole period (stable during animation)
        //           'frame' = P2–P98 of the current frame (better contrast)
        if (this.scaleMode === 'frame') {
            const v = field.values.filter(x => x !== null && x !== undefined).sort((a, b) => a - b);
            if (v.length) { field = { ...field, min: v[Math.floor(v.length * 0.02)], max: v[Math.ceil(v.length * 0.98) - 1] }; }
        }
        this.field = field;
        const { values, min, max } = field;
        const span = (max - min) || 1;
        for (let i = 0; i < this.meshLayers.length; i++) {
            const p = this.meshLayers[i];
            if (!p) continue;
            const v = values[i];
            const c = v === null || v === undefined ? null : paletteColor((v - min) / span, field.palette);
            p.setStyle(c ? { fillColor: c, fillOpacity: 0.88 } : { fillColor: '#0b1220', fillOpacity: 0.25 });
        }
        this.renderLegend();
    }

    // stations
    setStations(stations) {
        // stations: [{name, lat, lon, sources:['hyd','waq'], coords:{hyd:[lat,lon], waq:[lat,lon]}}]
        // There may be 2 points with the same name (HYD and WAQ at two different locations).
        this.stationLookup = {}; this.stationMarkers = {};
        const g = L.layerGroup();
        const def = this.defs.find(d => d.key === 'stations');
        stations.filter(s => s.lat !== null && s.lon !== null).forEach(s => {
            if (!this.stationLookup[s.name]) this.stationLookup[s.name] = [s.lat, s.lon];
            s.sources.forEach(src => { this.stationLookup[`${src}:${s.name}`] = (s.coords && s.coords[src]) || [s.lat, s.lon]; });
            const m = L.marker([s.lat, s.lon], { icon: this._stationIcon(def.color, s.name === this.selectedStation), riseOnHover: true, zIndexOffset: 500 });
            m.bindTooltip(`${esc(s.name)} <span style="color:var(--muted)">${s.sources.map(x => x.toUpperCase()).join(' · ')}</span>`,
                { className: 'dash-tooltip', direction: 'top', offset: [0, -12] });
            m.on('click', () => { this.selectStation(s.name); this.onStationSelect && this.onStationSelect(s.name); });
            (this.stationMarkers[s.name] = this.stationMarkers[s.name] || []).push(m);
            g.addLayer(m);
        });
        this._addGroup('stations', g);
        this._setBase('stations', Object.keys(this.stationMarkers).length > 0, 'No observation stations with coordinates');
        this.groups.alerts = this.groups.alerts || L.layerGroup();
        if ((this.state.alerts ?? true) && !this.map.hasLayer(this.groups.alerts)) this.groups.alerts.addTo(this.map);
        this.renderLayerList(); this.renderLegend();
    }

    _stationIcon(color, selected) {
        return L.divIcon({
            className: '', iconSize: [24, 24], iconAnchor: [12, 12],
            html: `<div class="dash-marker${selected ? ' selected' : ''}" style="--c:${selected ? '#facc15' : color}">${icon('eye', 12)}</div>`,
        });
    }

    selectStation(name) {
        this.selectedStation = name;
        const def = this.defs.find(d => d.key === 'stations');
        Object.entries(this.stationMarkers).forEach(([n, ms]) => ms.forEach(m => m.setIcon(this._stationIcon(def.color, n === name))));
    }

    // context layers
    setContext(layers) {
        const parts = []; layers = layers || {};  // null = project does not exist / cannot be read -> everything greyed out
        const hasGeo = (gj) => !!(gj && (gj.features ? gj.features.length : gj.type));
        this.contextAvail = {
            // each context layer = [{id: file, label, data}] (one per Wflow scenario / depth upload)
            lake: (layers.lake || []).some(it => hasGeo(it.data)), catchment: (layers.catchment || []).some(it => hasGeo(it.data)),
            rivers: (layers.rivers || []).some(it => hasGeo(it.data)),
            bathymetry: (layers.bathymetry || []).some(it => Array.isArray(it.data) && it.data.length > 0),
        };
        // Update the state of ALL base layers (data -> can be enabled; none -> greyed out + reason), remove layers that no longer have data
        Object.entries(this.contextAvail).forEach(([k, ok]) => {
            const file = this.defs.find(d => d.key === k)?.file;
            this._setBase(k, ok, `No ${file} in the project folder 'others'`);
            if (!ok && this.groups[k]) { this.map.removeLayer(this.groups[k]); delete this.groups[k]; }
        });
        const allDepths = (layers.bathymetry || []).flatMap(it => (it.data || []).map(p => p[2]));
        const maxD = allDepths.length ? Math.max(...allDepths) : 1;
        const bathyRenderer = L.canvas({ padding: 0.3 });
        const makers = {
            lake: (gj) => L.geoJSON(gj, { style: { color: '#7dd3fc', weight: 1.4, fill: false, opacity: 0.9 }, interactive: false }),
            catchment: (gj) => L.geoJSON(gj, {
                style: { color: '#a3e635', weight: 1.3, dashArray: '5 5', fillColor: '#a3e635', fillOpacity: 0.03 }, interactive: false }),
            rivers: (gj) => L.geoJSON(gj, {
                style: (f) => ({ color: '#60a5fa', weight: Math.min(4, 1 + (f.properties?.Width || 0.5)), opacity: 0.8 }), interactive: false }),
            bathymetry: (pts) => L.layerGroup(pts.map(([la, lo, d]) => L.circleMarker([la, lo], {
                renderer: bathyRenderer, radius: 2.4, stroke: false, fillOpacity: 0.85, fillColor: paletteColor(d / maxD, 'bathymetry'),
            }).bindTooltip(`Depth: ${d.toFixed(1)} m`, { className: 'dash-tooltip' }))),
        };
        Object.entries(makers).forEach(([key, make]) => {
            if (!this.contextAvail[key]) { this.contextItems[key] = []; this.itemLayers[key] = {}; return; }
            const items = layers[key], hidden = new Set(this.state.hiddenItems?.[key] || []), group = L.layerGroup();
            this.contextItems[key] = items.map(it => ({ id: it.id, label: it.label }));
            this.itemLayers[key] = {};
            items.forEach(it => {
                const lyr = make(it.data);
                this.itemLayers[key][it.id] = lyr;
                if (!hidden.has(it.id)) group.addLayer(lyr);
                if (key === 'lake' && lyr.getBounds) parts.push(lyr.getBounds());
            });
            this._addGroup(key, group);
        });
        // Remove previous GIS layers
        Object.keys(this.groups).filter(k => k.startsWith('gis:')).forEach(k => {
            this.map.removeLayer(this.groups[k]); delete this.groups[k];
        });
        this.defs = this.defs.filter(d => !d.key.startsWith('gis:'));
        const palette = seriesColors();
        Object.entries(layers.gis || {}).forEach(([name, gj], i) => {
            const key = `gis:${name}`, color = palette[i % palette.length];
            this.defs.push({ key, label: name, kind: 'polygon', color, on: true });
            this._addGroup(key, L.geoJSON(gj, {
                style: { color, weight: 1.6, fillColor: color, fillOpacity: 0.1 },
                pointToLayer: (f, ll) => L.circleMarker(ll, { radius: 5, color, weight: 2, fillOpacity: 0.7 }),
                onEachFeature: (f, lyr) => {
                    const props = Object.entries(f.properties || {}).slice(0, 8).map(([k, v]) => `<span>${esc(k)}</span><span>${esc(v)}</span>`).join('');
                    lyr.bindPopup(`<div class="popup-title">${esc(name)}</div><div class="popup-kv">${props}</div>`);
                },
            }));
        });
        this.contextBounds = parts.length ? parts.reduce((b, x) => b.extend(x), L.latLngBounds(parts[0].getSouthWest(), parts[0].getNorthEast())) : null;
        this.renderLayerList(); this.renderLegend();
    }

    // alerts
    setAlerts(alerts) {
        if (!this.groups.alerts) { this.groups.alerts = L.layerGroup(); if (this.state.alerts ?? true) this.groups.alerts.addTo(this.map); }
        const g = this.groups.alerts;
        g.clearLayers(); this.alertMarkers = {};
        const sevColor = { high: cssVar('--sev-high'), medium: cssVar('--sev-medium'), info: cssVar('--sev-info') };
        const byLoc = {};
        (alerts || []).forEach(a => {
            const loc = this.stationLookup[`${a.source}:${a.location}`] || this.stationLookup[a.location];
            if (!loc) return;
            const key = loc.join(',');   // group by LOCATION (two stations with the same name may be in two places)
            (byLoc[key] = byLoc[key] || { name: a.location, loc, items: [] }).items.push(a);
        });
        Object.values(byLoc).forEach(({ name, loc, items }) => {
            const worst = items.some(i => i.severity === 'high') ? 'high' : items.some(i => i.severity === 'medium') ? 'medium' : 'info';
            const circle = L.circle(loc, {
                pane: 'zones', radius: worst === 'high' ? 380 : 280, color: sevColor[worst], weight: 1.6, dashArray: '4 4',
                fillColor: sevColor[worst], fillOpacity: 0.12, className: 'pulse-zone',
            });
            circle.bindPopup(`<div class="popup-title">${esc(name)}</div>` +
                items.map(i => `<div style="margin:3px 0"><span class="sev-pill sev-${i.severity}">${i.severity}</span> ${esc(i.title)}</div>`).join(''));
            g.addLayer(circle);
            items.forEach(i => { this.alertMarkers[i.id] = circle; });
        });
        this._setBase('alerts', Object.keys(byLoc).length > 0, Object.keys(this.stationMarkers).length
            ? 'No alerts for the selected period / filters' : 'No observation stations - no alert zones');
        this.renderLayerList(); this.renderLegend();
    }

    focusAlert(alert) {
        const layer = this.alertMarkers[alert.id];
        const loc = layer ? layer.getLatLng() : ((this.stationLookup[`${alert.source}:${alert.location}`] || this.stationLookup[alert.location])
            ? L.latLng(this.stationLookup[`${alert.source}:${alert.location}`] || this.stationLookup[alert.location]) : null);
        if (!loc) return false;
        this.map.flyTo(loc, Math.max(this.map.getZoom(), 14), { duration: 0.6 });
        if (layer) setTimeout(() => layer.openPopup(), 650);
        return true;
    }

    // Data available to toggle? Extra layers: from /dashboard/extras; GIS layers: always (only created when a file exists);
    // others: from the loaded data (not loaded yet -> greyed out, "Checking data…")
    _setBase(key, available, reason) { this.baseAvail[key] = { available: !!available, reason: available ? '' : reason }; }
    isAvailable(d) {
        if (d.extra) return !!this.availability[d.key]?.available;
        if (d.key.startsWith('gis:')) return true;
        return !!this.baseAvail[d.key]?.available;
    }
    reasonOf(d) { return (d.extra ? this.availability[d.key]?.reason : this.baseAvail[d.key]?.reason) || 'Checking data…'; }
    // list & legend
    renderLayerList() {
        if (!this.layerListEl) return;
        this.layerListEl.innerHTML = this.defs.map(d => {
            const av = this.availability[d.key]; const disabled = !this.isAvailable(d);
            const on = !disabled && (this.state[d.key] ?? d.on); const loading = this.loadingKeys.has(d.key);
            const sw = d.kind === 'gradient' ? paletteCss(d.palette || this.field?.palette || 'thermal') : d.color;
            const tip = disabled ? this.reasonOf(d) : (d.extra && av?.reason ? `${d.label} – ${av.reason}` : d.label);
            const items = (!disabled && this.contextItems[d.key]) || [], multi = items.length > 1, open = multi && this.expanded.has(d.key);
            const hidden = new Set(this.state.hiddenItems?.[d.key] || []), shown = items.filter(it => !hidden.has(it.id)).length;
            const name = multi ? `${esc(d.label)} <span class="layer-count">${shown}/${items.length}</span>` : esc(d.label);
            const itemTip = items.length === 1 && items[0].label !== 'default' ? `${d.label}: ${items[0].label}` : tip;
            let html = `<label class="layer-item${disabled ? ' disabled' : ''}${loading ? ' loading' : ''}" title="${esc(itemTip)}">
                <input type="checkbox" data-layer="${esc(d.key)}" ${on ? 'checked' : ''} ${disabled ? 'disabled' : ''}>
                <span class="layer-check"></span><span class="layer-name">${name}</span>
                ${multi ? `<button type="button" class="layer-more${open ? ' open' : ''}" data-more="${esc(d.key)}" title="Choose files" aria-expanded="${open}">▾</button>` : ''}
                ${d.extra && on && this.settingsHandlers[d.key] ? `<button type="button" class="layer-gear" data-settings="${esc(d.key)}" title="${esc(d.label)} settings">⚙</button>` : ''}
                <span class="swatch" style="background:${sw}"></span></label>`;
            if (open) {
                html += `<div class="layer-sub" data-sub="${esc(d.key)}">
                    <div class="layer-sub-actions"><button type="button" data-items-all="${esc(d.key)}">All</button><button type="button" data-items-none="${esc(d.key)}">None</button></div>
                    ${items.map(it => `<label class="layer-subitem" title="${esc(it.id)}">
                        <input type="checkbox" data-item="${esc(d.key)}" data-id="${esc(it.id)}" ${hidden.has(it.id) ? '' : 'checked'}>
                        <span class="layer-check"></span><span class="layer-name">${esc(it.label)}</span></label>`).join('')}
                </div>`;
            }
            return html;
        }).join('');
        this.layerListEl.onclick = (e) => {             // ⚙ / ▾ buttons inside <label>: do not toggle the checkbox
            const more = e.target.closest('[data-more]');
            if (more) {
                e.preventDefault(); e.stopPropagation();
                const k = more.dataset.more;
                this.expanded.has(k) ? this.expanded.delete(k) : this.expanded.add(k);
                this.renderLayerList(); return;
            }
            const all = e.target.closest('[data-items-all],[data-items-none]');
            if (all) {
                e.preventDefault();
                const k = all.dataset.itemsAll || all.dataset.itemsNone;
                this.setItems(k, (this.contextItems[k] || []).map(it => it.id), !!all.dataset.itemsAll); return;
            }
            const g = e.target.closest('[data-settings]');
            if (!g) return;
            e.preventDefault(); e.stopPropagation();
            this.settingsHandlers[g.dataset.settings]?.(g);
        };
        this.layerListEl.onchange = (e) => {
            const item = e.target.closest('[data-item]');
            if (item) { this.setItems(item.dataset.item, [item.dataset.id], item.checked); return; }
            const input = e.target.closest('[data-layer]');
            if (input && !input.disabled) this.toggle(input.dataset.layer, input.checked);
        };
    }

    // Show / hide individual files of a context layer (e.g. the catchment of one Wflow scenario).
    // Hidden file ids are saved per layer, so files added later are shown by default.
    setItems(key, ids, on) {
        const hidden = new Set(this.state.hiddenItems?.[key] || []);
        ids.forEach(id => on ? hidden.delete(id) : hidden.add(id));
        this.state.hiddenItems = { ...(this.state.hiddenItems || {}), [key]: [...hidden] };
        saveState(this.state);
        const group = this.groups[key];
        if (group) Object.entries(this.itemLayers[key] || {}).forEach(([id, lyr]) => {
            if (hidden.has(id)) group.removeLayer(lyr); else if (!group.hasLayer(lyr)) group.addLayer(lyr);
        });
        if (on && !this.isOn(key)) this.toggle(key, true);   // ticking a file switches its layer on
        this.renderLayerList(); this.renderLegend();
    }

    //  extra layers (movement, wflow)
    registerExtra(key, handler, onSettings = null) {
        this.extraHandlers[key] = handler;
        if (onSettings) this.settingsHandlers[key] = onSettings;
    }

    setAvailability(key, status) {
        this.availability[key] = status || { available: false, reason: 'No data' };
        this.renderLayerList();
    }

    setLoading(key, on) {
        on ? this.loadingKeys.add(key) : this.loadingKeys.delete(key);
        const item = this.layerListEl?.querySelector(`[data-layer="${CSS.escape(key)}"]`)?.closest('.layer-item');
        if (item) item.classList.toggle('loading', on);
    }

    setExtraLegend(key, info) {
        if (info) this.extraLegends[key] = info; else delete this.extraLegends[key];
        this.renderLegend();
    }

    // Set the checkbox state WITHOUT calling the handler (e.g. when enabling failed)
    setChecked(key, on) {
        this.state[key] = on; saveState(this.state);
        const cb = this.layerListEl?.querySelector(`[data-layer="${CSS.escape(key)}"]`);
        if (cb) cb.checked = on;
        this.renderLegend();
    }

    isOn(key) {
        const d = this.defs.find(x => x.key === key);
        return !!(this.state[key] ?? d?.on);
    }

    toggle(key, on) {
        const def = this.defs.find(d => d.key === key);
        if (def?.extra) {
            if (!this.availability[key]?.available) return;
            this.setChecked(key, on);
            this.renderLayerList();                      // show/hide the ⚙ button
            const h = this.extraHandlers[key];
            if (h) h(on);
            return;
        }
        if (!this.isAvailable(def || { key })) return;     // greyed out: do not change the saved state
        this.state[key] = on; saveState(this.state);
        const g = this.groups[key];
        if (g) { on ? g.addTo(this.map) : this.map.removeLayer(g); }
        const cb = this.layerListEl?.querySelector(`[data-layer="${CSS.escape(key)}"]`);
        if (cb) cb.checked = on;
        this.renderLegend();
    }

    toggleAll() {
        // Extra (heavy) layers are not toggled in bulk
        const base = this.defs.filter(d => !d.extra && this.isAvailable(d));
        const anyOff = base.some(d => !(this.state[d.key] ?? d.on));
        base.forEach(d => this.toggle(d.key, anyOff));
    }

    renderLegend() {
        if (!this.legendEl) return;
        const sym = (d) => {
            if (d.kind === 'point') return `<span class="pt" style="background:${d.color}"></span>`;
            if (d.kind === 'line') return `<span class="ln" style="background:${d.color}"></span>`;
            if (d.kind === 'zone') return `<span class="zone" style="border-color:${d.color}"></span>`;
            if (d.kind === 'gradient') return `<span class="ln" style="background:${paletteCss(d.palette || 'bathymetry')}"></span>`;
            const dash = d.kind === 'polygon-dashed' ? 'dashed' : 'solid';
            return `<span class="pg" style="border-color:${d.color}; border-style:${dash}; background:${d.color}22"></span>`;
        };
        const hasContent = (g) => !g.getLayers || g.getLayers().length > 0;
        const active = this.defs.filter(d => d.key !== 'field' && this.isAvailable(d) && (this.state[d.key] ?? d.on) && this.groups[d.key] && hasContent(this.groups[d.key]));
        let html = '';
        if (this.field && this.isAvailable({ key: 'field' }) && (this.state.field ?? true)) {
            const x = this.field;
            html += `<div class="legend-field">
                <div class="lf-title">${esc(this.field.label)}${this.field.unit ? ` (${esc(this.field.unit)})` : ''}</div>
                <div class="lf-mode">Scale: <button data-scale="fixed" class="${this.scaleMode === 'fixed' ? 'active' : ''}">all times</button><button data-scale="frame" class="${this.scaleMode === 'frame' ? 'active' : ''}">this frame</button></div>
                <div class="lf-bar" style="background:${paletteCss(this.field.palette)}"></div>
                <div class="lf-scale"><span>${fmtVal(x.min)}</span><span>${fmtVal(x.mid ?? (x.min + x.max) / 2)}</span><span>${x.maxPrefix || ''}${fmtVal(x.max)}</span></div>
            </div>`;
        }
        Object.entries(this.extraLegends).forEach(([key, xs]) => {
            if (!this.isOn(key)) return;
            [].concat(xs).forEach(x => { html += `<div class="legend-field legend-extra">
                <div class="lf-title">${esc(x.title)}</div>
                <div class="lf-bar" style="background:${paletteCss(x.palette)}"></div>
                <div class="lf-scale"><span>${fmtVal(x.min)}</span><span>${fmtVal((x.min + x.max) / 2)}</span><span>${fmtVal(x.max)}</span></div>
                ${x.note ? `<div class="lf-note">${esc(x.note)}</div>` : ''}
            </div>`; });
        });
        html += active.map(d => `<div class="legend-row"><span class="legend-sym">${sym(d)}</span><span class="lr-name">${esc(d.label)}</span></div>`).join('');
        this.legendEl.style.display = html ? '' : 'none';
        this.legendEl.innerHTML = html ? `<h5>Legend</h5>${html}` : '';
        this.legendEl.querySelectorAll('[data-scale]').forEach(b => b.addEventListener('click', () => this.setScaleMode(b.dataset.scale)));
    }

    // utils
    // Is the map hidden (e.g. covered by the Wflow 3D frame, size 0×0)? Leaflet then computes the wrong zoom
    // (fitBounds on a 0×0 frame -> maximum zoom), so skip.
    isShown() {
        const c = this.map?.getContainer();
        return !!(c && c.offsetWidth > 0 && c.offsetHeight > 0);
    }
    fit() {
        if (!this.isShown()) return;
        const b = this.meshBounds || this.contextBounds;
        if (b && b.isValid()) this.map.fitBounds(b, { padding: [28, 28] });
    }
    invalidate(refit = false) {
        setTimeout(() => {
            if (!this.isShown()) return;
            this.map?.invalidateSize();
            if (refit) this.fit();
        }, 60);
    }
}