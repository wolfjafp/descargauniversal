// JOSFER PRO — Centralized Local REST API Client & Debounced Settings Sync

let pendingPatch = {};
let saveTimer = null;

export async function apiGet(path, options = {}) {
    const res = await fetch(path, { method: "GET", ...options });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
}

export async function apiPost(path, payload = null, options = {}) {
    const headers = payload !== null ? { "Content-Type": "application/json" } : undefined;
    const body = payload !== null ? JSON.stringify(payload) : undefined;
    const res = await fetch(path, {
        method: "POST",
        headers,
        body,
        ...options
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
