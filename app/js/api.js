// JOSFER PRO — Authenticated Local REST API Client & Unload-Safe Settings Sync

let pendingPatch = {};
let saveTimer = null;

function getSessionToken() {
    const meta = document.querySelector('meta[name="josfer-token"]');
    return meta ? (meta.getAttribute("content") || "").trim() : "";
}

function buildAuthHeaders(extraHeaders = {}, includeJson = false) {
    const headers = { ...extraHeaders };
    const token = getSessionToken();
    if (token) {
        headers["X-Josfer-Token"] = token;
    }
    if (includeJson) {
        headers["Content-Type"] = "application/json";
    }
    return headers;
}

export async function apiGet(path, options = {}) {
    const { headers: extraHeaders, ...rest } = options;
    const res = await fetch(path, {
        method: "GET",
        headers: buildAuthHeaders(extraHeaders, false),
        ...rest
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
}

export async function apiPost(path, payload = null, options = {}) {
    const { headers: extraHeaders, ...rest } = options;
    const hasBody = payload !== null;
    const res = await fetch(path, {
        method: "POST",
        headers: buildAuthHeaders(extraHeaders, hasBody),
        body: hasBody ? JSON.stringify(payload) : undefined,
        ...rest
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
}

export async function loadSettings() {
    try {
        const { ok, data } = await apiGet("/api/settings");
        return ok ? data : null;
    } catch {
        return null;
    }
}

export function flushPendingSettings() {
    if (saveTimer) {
        clearTimeout(saveTimer);
        saveTimer = null;
    }
    if (Object.keys(pendingPatch).length === 0) return;
    const payload = { ...pendingPatch };
    pendingPatch = {};
    fetch("/api/settings", {
        method: "POST",
        headers: buildAuthHeaders({}, true),
        body: JSON.stringify(payload),
        keepalive: true
    }).catch(() => {});
}

export function persistSettings(patch) {
    Object.assign(pendingPatch, patch);
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
        const payload = { ...pendingPatch };
        pendingPatch = {};
        saveTimer = null;
        apiPost("/api/settings", payload).catch(() => {});
    }, 180);
}

window.addEventListener("pagehide", flushPendingSettings);
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
        flushPendingSettings();
    }
});
