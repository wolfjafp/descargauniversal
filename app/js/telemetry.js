// JOSFER PRO — Telemetry, Live Per-Item Queue, Engine Health & Event Terminal
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiGet, apiPost } from "./api.js";
import { escapeHtml, showToast } from "./toast.js";
import { getIdleButtonLabel } from "./downloader.js";

let isStatusPolling = false;
let cachedLogs = [];
let wasDownloading = false;

function playCompletionChime(isError = false) {
    try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        const now = ctx.currentTime;
        const notes = isError ? [392, 311.13] : [587.33, 880];
        notes.forEach((freq, i) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = "sine";
            osc.frequency.setValueAtTime(freq, now + i * 0.12);
            gain.gain.setValueAtTime(0.001, now + i * 0.12);
            gain.gain.exponentialRampToValueAtTime(0.06, now + i * 0.12 + 0.02);
            gain.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.12 + 0.32);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(now + i * 0.12);
            osc.stop(now + i * 0.12 + 0.35);
        });
        setTimeout(() => ctx.close().catch(() => {}), 900);
    } catch {}
}

const ITEM_ICONS = {
    pending: { icon: "⏳", cls: "" },
    downloading: { icon: "⚡", cls: "active" },
    processing: { icon: "⚙️", cls: "active" },
    completed: { icon: "✓", cls: "ok" },
    skipped: { icon: "↷", cls: "warn" },
    failed: { icon: "✕", cls: "err" },
    cancelled: { icon: "■", cls: "warn" }
};

export function initTelemetry() {
    startStatusPolling();
    setupConsoleDrawer();
}

function startStatusPolling() {
    if (state.pollInterval) clearInterval(state.pollInterval);

    const pollOnce = async () => {
        if (isStatusPolling) return;
        isStatusPolling = true;
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 2500);

        try {
            const { ok, data } = await apiGet("/api/status", { signal: controller.signal });
            clearTimeout(timeoutId);
            if (ok) {
                state.offlineFailures = 0;
                handleEngineState(data);
            }
        } catch {
            clearTimeout(timeoutId);
            state.offlineFailures += 1;
            if (state.offlineFailures >= 3) {
                setConnectionStatus(false);
            }
        } finally {
            isStatusPolling = false;
        }
    };

    pollOnce();
    state.pollInterval = setInterval(pollOnce, 500);
}

function setConnectionStatus(online, version = "") {
    if (!dom.statusIndicator || !dom.statusText) return;
    dom.statusIndicator.classList.toggle("offline", !online);
    if (!online) {
        dom.statusText.textContent = "SIN CONEXIÓN";
    } else if (version) {
        dom.statusText.textContent = `LISTO · v${version}`;
    } else {
        dom.statusText.textContent = "LISTO";
    }
}

function renderBatchSummary(s) {
    if (!dom.batchSummary) return;
    const total = s.total_items || 0;
    const ok = s.succeeded || 0;
    const skipped = s.skipped || 0;
    const failed = s.failed || 0;

    if (total <= 1 && failed === 0 && skipped === 0) {
        dom.batchSummary.style.display = "none";
        dom.batchSummary.innerHTML = "";
        return;
    }

    const pills = [`<span class="batch-pill">Total: ${total}</span>`];
    if (ok > 0) pills.push(`<span class="batch-pill ok">✓ ${ok} OK</span>`);
    if (skipped > 0) pills.push(`<span class="batch-pill warn">↷ ${skipped} Existente${skipped === 1 ? "" : "s"}</span>`);
    if (failed > 0) pills.push(`<span class="batch-pill err">✕ ${failed} Error${failed === 1 ? "" : "es"}</span>`);

    dom.batchSummary.innerHTML = pills.join("");
    dom.batchSummary.style.display = "flex";
}

function renderQueueItems(items) {
    if (!dom.queueList) return;
    if (!Array.isArray(items) || items.length <= 1) {
        if (dom.queueList.style.display !== "none") {
            dom.queueList.style.display = "none";
            dom.queueList.innerHTML = "";
            state.lastItemsSignature = "";
        }
        return;
    }

    const sig = items.map(it => `${it.index}:${it.status}:${it.title}:${it.error}`).join("|");
    if (sig === state.lastItemsSignature) return;
    state.lastItemsSignature = sig;

    dom.queueList.innerHTML = items.map(it => {
        const meta = ITEM_ICONS[it.status] || { icon: "•", cls: "" };
        const zoomBadge = it.is_zoom ? `<span class="queue-badge">ZOOM</span>` : "";
        const errLine = it.error ? `<div class="queue-item-err">${escapeHtml(it.error)}</div>` : "";
        return `
            <div class="queue-item ${meta.cls}">
                <span class="queue-dot ${meta.cls}">${meta.icon}</span>
                <div class="queue-item-body">
                    <div class="queue-item-title-row">
                        <span class="queue-item-idx">#${it.index}</span>
                        <span class="queue-item-name" title="${escapeHtml(it.title)}">${escapeHtml(it.title)}</span>
                        ${zoomBadge}
                    </div>
                    ${errLine}
                </div>
            </div>
        `;
    }).join("");
    dom.queueList.style.display = "flex";
}

function handleEngineState(s) {
    setConnectionStatus(true, s.engine_version || "");
    if (dom.btnUpdateEngine) {
        dom.btnUpdateEngine.classList.toggle("spinning", Boolean(s.is_updating));
    }

    const nowDownloading = (s.status === "downloading" || s.status === "processing");
    if (wasDownloading && !nowDownloading && (s.status === "completed" || s.status === "error")) {
        playCompletionChime(s.status === "error" || (s.failed || 0) > 0);
    }
    wasDownloading = nowDownloading;
    state.isDownloading = nowDownloading;
    renderBatchSummary(s);
    renderQueueItems(s.items);

    if (dom.btnRetryFailed) {
        dom.btnRetryFailed.style.display = s.has_failed_retry ? "flex" : "none";
    }

    if (state.isDownloading) {
        dom.progressCard.classList.add("active");
        dom.btnCancelDownload.style.display = "flex";
        dom.btnStartDownload.disabled = true;
        dom.btnStartLabel.textContent = s.status === "processing" ? "Guardando archivo final..." : "Descargando...";

        dom.progressBarFill.style.width = `${Math.min(s.progress || 0, 100)}%`;
        dom.statPercent.textContent = `${Math.round(s.progress || 0)}%`;
        dom.statSpeed.textContent = s.speed || "--";
        dom.statEta.textContent = s.eta || "--";
        dom.statSize.textContent = s.size || "--";

        dom.progressTitle.textContent = s.title || `Procesando enlace ${s.current_index} de ${s.total_items}`;
        dom.progressSubtitle.textContent = s.status === "processing"
            ? "Combinando video con audio en contenedor final MP4"
            : `Enlace ${s.current_index} de ${s.total_items}`;

        dom.progressStateIcon.textContent = s.status === "processing" ? "⚙️" : "⚡";
    } else {
        if (!state.isStarting) {
            dom.btnStartDownload.disabled = false;
            dom.btnStartLabel.textContent = getIdleButtonLabel();
        }
        dom.btnCancelDownload.style.display = "none";

        if (s.status === "completed") {
            dom.progressCard.classList.add("active");
            dom.progressBarFill.style.width = "100%";
            dom.statPercent.textContent = "100%";
            dom.statSpeed.textContent = "--";
            dom.statEta.textContent = "00:00";
            dom.progressTitle.textContent = s.title || "Lote finalizado";

            if (s.failed > 0) {
                dom.progressSubtitle.textContent = s.error || `${s.failed} enlace(s) fallaron. Usa "Reintentar Fallidos" o revisa el Terminal.`;
                dom.progressStateIcon.textContent = "⚠️";
            } else if (s.skipped > 0 && s.succeeded === 0) {
                dom.progressSubtitle.textContent = "Todos los archivos ya existían en la carpeta destino";
                dom.progressStateIcon.textContent = "ℹ️";
            } else {
                dom.progressSubtitle.textContent = "Todos los archivos han sido transferidos con éxito";
                dom.progressStateIcon.textContent = "✓";
            }
        } else if (s.status === "cancelled") {
            dom.progressCard.classList.add("active");
            dom.progressTitle.textContent = "Descarga cancelada";
            dom.progressSubtitle.textContent = "Proceso detenido por el usuario";
            dom.progressStateIcon.textContent = "✕";
        } else if (s.status === "error") {
            dom.progressCard.classList.add("active");
            dom.progressBarFill.style.width = "0%";
            dom.statPercent.textContent = "0%";
            dom.progressTitle.textContent = s.title || "Descarga interrumpida";
            dom.progressSubtitle.textContent = s.error || "Ocurrió un error en el proceso. Abre el Terminal de Eventos.";
            dom.progressStateIcon.textContent = "⚠️";
        } else if (s.status === "idle") {
            dom.progressCard.classList.remove("active");
        }
    }

    const seq = typeof s.log_seq === "number" ? s.log_seq : -1;
    if (seq !== state.lastLogSeq) {
        state.lastLogSeq = seq;
        cachedLogs = Array.isArray(s.logs) ? s.logs : [];

        const el = dom.consoleBody;
        const wasAtBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 36;

        if (cachedLogs.length === 0) {
            el.innerHTML = `<div class="log-line info"><span class="log-t">--:--:--</span> [CORE] Terminal listo.</div>`;
        } else {
            const lastLogs = cachedLogs.slice(-150);
            el.innerHTML = lastLogs
                .map(l => `<div class="log-line ${escapeHtml(l.level)}"><span class="log-t">${escapeHtml(l.time)}</span> ${escapeHtml(l.msg)}</div>`)
                .join("");
        }

        if (wasAtBottom) {
            el.scrollTop = el.scrollHeight;
        }
    }
}

async function copyLogsToClipboard() {
    let textToCopy = "";
    if (cachedLogs && cachedLogs.length > 0) {
        textToCopy = cachedLogs.map(l => `[${l.time}] [${l.level.toUpperCase()}] ${l.msg}`).join("\n");
    } else if (dom.consoleBody) {
        textToCopy = dom.consoleBody.innerText.trim();
    }

    if (!textToCopy) {
        showToast("No hay registros en el terminal para copiar", "warning");
        return;
    }

    let copied = false;
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(textToCopy);
            copied = true;
        }
    } catch {
        copied = false;
    }

    if (!copied) {
        try {
            const tempArea = document.createElement("textarea");
            tempArea.value = textToCopy;
            tempArea.style.position = "fixed";
            tempArea.style.left = "-9999px";
            document.body.appendChild(tempArea);
            tempArea.select();
            copied = document.execCommand("copy");
            document.body.removeChild(tempArea);
        } catch {
            copied = false;
        }
    }

    if (copied) {
        showToast("¡Registros copiados al portapapeles!", "success");
        if (dom.btnCopyLogs && dom.copyLogsLabel) {
            dom.btnCopyLogs.classList.add("copied");
            dom.copyLogsLabel.textContent = "¡Copiado!";
            setTimeout(() => {
                dom.btnCopyLogs.classList.remove("copied");
                dom.copyLogsLabel.textContent = "Copiar";
            }, 2000);
        }
    } else {
        showToast("No se pudo copiar automáticamente al portapapeles", "error");
    }
}

function setupConsoleDrawer() {
    dom.btnToggleConsole.addEventListener("click", () => {
        const isOpen = dom.consolePanel.classList.toggle("open");
        dom.btnToggleConsole.classList.toggle("open", isOpen);
        if (isOpen) {
            dom.consoleBody.scrollTop = dom.consoleBody.scrollHeight;
        }
    });

    dom.btnClearLogs.addEventListener("click", async () => {
        try {
            await apiPost("/api/clear-logs");
        } catch {}
        cachedLogs = [];
        state.lastLogSeq = -1;
        dom.consoleBody.innerHTML = `<div class="log-line info"><span class="log-t">--:--:--</span> [CORE] Terminal limpiado.</div>`;
        showToast("Terminal limpiado", "info");
    });

    if (dom.btnCopyLogs) {
        dom.btnCopyLogs.addEventListener("click", copyLogsToClipboard);
    }
}
