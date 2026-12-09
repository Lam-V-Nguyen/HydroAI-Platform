import { jsonLoader } from "./commonFunctions.js";
import { origin, setLastProject } from "./constant.js";

export async function projectModifier(user) {
    const overlay = document.createElement("div");
    overlay.className = "pm-overlay";
    const modal = document.createElement("div");
    modal.className = "pm-modal";
    modal.innerHTML = `<h3>Open Project</h3>
        <div class="pm-row">
            <label for="projectList">Select Project</label>
            <select id="projectList">
                <option value="">-- No selected --</option>
            </select>
        </div>
        <div class="pm-actions">
            <button class="pm-open" id="okBtn">Open</button>
            <button class="pm-cancel" id="closeBtn">Cancel</button>
        </div>
    `;
    overlay.appendChild(modal);
    document.body.appendChild(overlay);
    const projectList = modal.querySelector("#projectList");
    const contents = {filename: '',  key: 'getProjects', folder_check: ''};
    const data = await jsonLoader('select_project', contents);
    if (data.status === "error") { alert(data.message); overlay.remove(); return; }
    data.content.forEach(project => {
        const option = document.createElement("option"); option.value = project;
        // "<owner>:<project>" = shared with you by <owner>
        const i = project.indexOf(':');
        option.textContent = i < 0 ? project : project.startsWith('public:') ? `${project.slice(i + 1)}  (sample project, read only)`
            : `${project.slice(i + 1)}  (shared by ${project.slice(0, i)})`;
        projectList.appendChild(option);
    });
    if (data.content.length > 0) { projectList.selectedIndex = 1; }
    modal.querySelector("#okBtn").onclick = async () => {
        const value = projectList.value.trim();
        if (value === "") {
            alert("Please select a project from the list."); return;
        }
        setLastProject(value);
        window.parent.postMessage(
            { type: 'showNote', content: `${user}/${value}` }, origin
        );
        overlay.remove(); location.reload();
    };
    modal.querySelector("#closeBtn").onclick = () => { overlay.remove(); };
}

export function pdfOpener(pdfName=null) {
    if (!pdfName) return;
    const win = window.open(`src_frontend/pdfs/${pdfName}`, '_blank');
    if (!win) alert('Please allow popups for this document');
}

export async function projectRender(objectInput, objectList, fullList) {
    // The list is moved to <body> and placed with position: fixed next to the input, so no parent with
    // overflow: hidden / backdrop-filter (tile, tab) can cut it off. It opens upwards when there is more room above.
    const place = () => {
        const r = objectInput.getBoundingClientRect(), gap = 4, margin = 8;
        const below = window.innerHeight - r.bottom - gap - margin, above = r.top - gap - margin;
        const up = below < 160 && above > below;
        Object.assign(objectList.style, {
            position: 'fixed', zIndex: '10000', overflowY: 'auto', boxSizing: 'border-box',
            left: `${r.left}px`, width: `${r.width}px`, right: 'auto',
            top: up ? 'auto' : `${r.bottom + gap}px`, bottom: up ? `${window.innerHeight - r.top + gap}px` : 'auto',
            maxHeight: `${Math.max(120, Math.min(320, up ? above : below))}px`,
        });
    };
    const show = () => {
        if (objectList.parentNode !== document.body) document.body.appendChild(objectList);
        objectList.classList.add('floating'); objectList.style.display = 'block'; place();
    };
    const hide = () => { objectList.style.display = 'none'; };
    const onMove = () => { if (objectList.style.display === 'block') place(); };
    window.addEventListener('resize', onMove); window.addEventListener('scroll', onMove, true);
    objectList.addEventListener('mousedown', (e) => e.preventDefault());   // keep focus: scrollbar drag does not close it
    // Update project list
    objectInput.addEventListener('input', (e) => { 
        const value = e.target.value.trim();
        if (fullList.length === 0) { hide(); return; }
        objectList.innerHTML = "";
        const filtered = fullList.filter(p => p.toLowerCase().includes(value.toLowerCase()));
        if (filtered.length === 0) { hide(); return; }
        filtered.forEach(p => {
            const li = document.createElement("li");
            li.textContent = p;
            li.addEventListener('mousedown', () => { objectInput.value = p; hide(); });
            objectList.appendChild(li);
        });
        show();
    });
    objectInput.addEventListener('click', async () => {
        objectInput.dispatchEvent(new Event('input'));
    });
    objectInput.addEventListener('blur', () => { setTimeout(hide, 100); });
}