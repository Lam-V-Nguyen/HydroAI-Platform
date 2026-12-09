// accessControl.js – what the signed-in user may do with the CURRENT project, and the UI that follows from it.
// The backend is the real guard (403 on every write: see functions.basic_auth / project_definer); this module only
// makes the shell honest: tools that would change or run the project are shown locked instead of failing on click.
//
//   viewer account              -> every tool marked `edit` in toolRegistry.js is locked
//   'view' share / sample project (non-admin) -> `edit` tools are locked, except `ownCopy` tools
//                                  (Create HYD Scenario: create or copy a project into the user's own folder)
import { getLastProject } from './constant.js';
import { allTools, getTool } from './toolRegistry.js';
import { icon } from './icons.js';

const SHARE_SEP = ':', PUBLIC_OWNER = 'public';
const MESSAGES = {
    viewer: 'Your account is a viewer (read only): you can look at results but not create, change or run models. '
        + 'Contact the developer to change your role.',
    share: 'This project is shared with you as read only (view). '
        + 'Copy it to your own projects with Create HYD Scenario → Copy to change or run it.',
    sample: 'The sample project is read only. '
        + 'Copy it to your own projects with Create HYD Scenario → Copy to change or run it.',
};

// reason: null (may edit) | 'viewer' | 'share' | 'sample'; hint: server text for viewers (/auth/me role_hint,
// includes the developer's contact when SUPPORT_CONTACT / ADMIN_EMAILS is set)
let state = { reason: null, accountReadOnly: false, hint: null };
const BANNER_KEY = 'readonly-banner-hidden';

async function myAccess(project) {
    try {
        const r = await fetch(`/auth/shares?project=${encodeURIComponent(project)}`);
        const d = await r.json().catch(() => ({}));
        return r.ok ? d.my_access : null;
    } catch (e) { return null; }
}

// me = /auth/me user ({role, ...}) or null when unknown (then nothing is locked: the backend still refuses writes)
export async function resolveAccess(me) {
    state = { reason: null, accountReadOnly: false, hint: null };
    if (!me) return state;
    if (me.role === 'viewer') { state = { reason: 'viewer', accountReadOnly: true, hint: me.role_hint || null }; return state; }
    const project = getLastProject() || '';
    const i = project.indexOf(SHARE_SEP);
    if (i <= 0) return state;                                     // own project
    const owner = project.slice(0, i);
    if (owner === PUBLIC_OWNER) {
        if (me.role !== 'admin') state.reason = 'sample';
        return state;
    }
    if (owner === me.username) return state;
    const access = await myAccess(project);
    if (access !== 'edit') state.reason = 'share';
    return state;
}

export const isReadOnly = () => state.reason !== null;
export const readOnlyMessage = () => (state.reason === 'viewer' && state.hint) || MESSAGES[state.reason] || '';

export function isToolLocked(id) {
    const tool = getTool(id);
    if (!tool || !tool.edit || !state.reason) return false;
    return state.accountReadOnly || !tool.ownCopy;
}

// Locks sidebar / quick buttons, closes locked widgets restored from a saved layout, hides threshold editing.
export function applyAccessUI({ removeWidget = null, hasWidget = null } = {}) {
    const msg = readOnlyMessage();
    document.querySelectorAll('[data-tool]').forEach(el => {
        const locked = isToolLocked(el.dataset.tool);
        el.classList.toggle('locked', locked);
        el.setAttribute('aria-disabled', locked ? 'true' : 'false');
        if (locked) {
            el.title = `${getTool(el.dataset.tool)?.title || ''} – ${msg}`;
            if (!el.querySelector('.lock-mark')) el.insertAdjacentHTML('beforeend', `<span class="lock-mark">${icon('lock', 13)}</span>`);
        } else el.querySelector('.lock-mark')?.remove();
    });
    // A multi-tool group whose tools are ALL locked: lock its header too
    document.querySelectorAll('.nav-group').forEach(g => {
        const tools = [...g.querySelectorAll('.nav-sub [data-tool]')];
        g.classList.toggle('locked', tools.length > 0 && tools.every(t => t.classList.contains('locked')));
    });
    if (removeWidget && hasWidget) {
        allTools().filter(t => isToolLocked(t.id) && hasWidget(t.id)).forEach(t => removeWidget(t.id));
    }
    // Thresholds: reading stays possible, saving / resetting is refused by the backend -> hide the buttons
    ['thr-save', 'thr-reset'].forEach(id => { const b = document.getElementById(id); if (b) b.hidden = isReadOnly(); });
    // Notice at the top of every view; the user may hide it for the rest of this browser session
    const banner = document.getElementById('readonly-banner');
    if (banner) {
        const key = `${BANNER_KEY}:${state.reason}`;
        banner.hidden = !isReadOnly() || sessionStorage.getItem(key) === '1';
        banner.querySelector('.text').textContent = msg;
        banner.querySelector('.storage-close')?.addEventListener('click', () => {
            banner.hidden = true; sessionStorage.setItem(key, '1');
        }, { once: true });
    }
}