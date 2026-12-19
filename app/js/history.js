// JOSFER PRO — Persistent SQLite Download History Controller
import { dom } from "./dom.js";
import { apiGet, apiPost } from "./api.js";
import { showToast, escapeHtml } from "./toast.js";
import { appendUrlsToBox } from "./downloader.js";

const STATUS_META = {
    completed: { icon: "✓", cls: "ok", label: "Completado" },
    skipped: { icon: "↷", cls: "warn", label: "Existente" },
    failed: { icon: "✕", cls: "err", label: "Error" },
    cancelled: { icon: "■", cls: "warn", label: "Cancelado" }
};

export function initHistory() {
    if (!dom.btnHistory || !dom.historyModal) return;

    dom.btnHistory.addEventListener("click", openHistoryModal);
    dom.btnCloseHistoryModal.addEventListener("click", closeHistoryModal);
    dom.historyModal.addEventListener("click", (e) => {
        if (e.target === dom.historyModal) closeHistoryModal();
    });

    dom.btnClearHistory.addEventListener("click", async () => {
        if (!confirm("¿Deseas limpiar todo el historial de descargas?")) return;
        try {
            await apiPost("/api/history-clear");
            renderHistoryList([]);
            showToast("Historial limpiado", "info");
        } catch {
            showToast("No se pudo limpiar el historial", "error");
        }
    });
}

async function openHistoryModal() {
    dom.historyModal.classList.add("active");
    dom.historyList.innerHTML = `<div class="history-empty">Cargando historial...</div>`;
    try {
        const { ok, data } = await apiGet("/api/history?limit=60");
        if (ok) {
            renderHistoryList(data.items || []);
        } else {
            dom.historyList.innerHTML = `<div class="history-empty">No se pudo cargar el historial.</div>`;
        }
    } catch {
        dom.historyList.innerHTML = `<div class="history-empty">Error de conexión con el servidor local.</div>`;
    }
}

export function closeHistoryModal() {
    if (dom.historyModal) {
        dom.historyModal.classList.remove("active");
    }
}

function renderHistoryList(items) {
    if (!items || items.length === 0) {
        dom.historyList.innerHTML = `<div class="history-empty">Aún no hay descargas registradas en el historial.</div>`;
        return;
    }

    dom.historyList.innerHTML = items.map(it => {
        const meta = STATUS_META[it.status] || { icon: "•", cls: "", label: it.status };
        const zoomTag = it.is_zoom ? `<span class="history-zoom-tag">ZOOM</span>` : "";
        const errHtml = it.error
            ? `<div class="history-error" title="${escapeHtml(it.error)}">${escapeHtml(it.error)}</div>`
            : "";

        return `
            <div class="history-item">
                <span class="queue-dot ${meta.cls}" title="${meta.label}">${meta.icon}</span>
                <div class="history-body">
                    <div class="history-title-row">
                        <span class="history-title" title="${escapeHtml(it.title)}">${escapeHtml(it.title)}</span>
                        ${zoomTag}
                    </div>
                    <div class="history-meta">${escapeHtml(it.time_label)} · ${escapeHtml(meta.label)}</div>
                    ${errHtml}
                </div>
                <div class="history-actions">
                    <button class="btn-mini-action" data-action="requeue" data-url="${escapeHtml(it.url)}" title="Cargar enlace de nuevo" type="button">↩</button>
                    ${it.output_dir ? `<button class="btn-mini-action" data-action="open" data-dir="${escapeHtml(it.output_dir)}" title="Abrir carpeta destino" type="button">📂</button>` : ""}
                </div>
            </div>
        `;
    }).join("");

    dom.historyList.querySelectorAll(".btn-mini-action").forEach(btn => {
        btn.addEventListener("click", async () => {
            const action = btn.dataset.action;
            if (action === "requeue" && btn.dataset.url) {
                appendUrlsToBox(btn.dataset.url);
                closeHistoryModal();
                showToast("Enlace cargado en la lista", "success");
            } else if (action === "open" && btn.dataset.dir) {
                try {
                    const { data } = await apiPost("/api/open-folder", { path: btn.dataset.dir });
                    showToast(data.success ? "Carpeta abierta" : "La carpeta ya no existe", data.success ? "info" : "warning");
                } catch {
                    showToast("Error abriendo carpeta", "error");
                }
            }
        });
    });
}
