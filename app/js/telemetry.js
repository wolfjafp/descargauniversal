// JOSFER PRO — Telemetry, Live Per-Item Queue, Engine Health & Event Terminal
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiGet, apiPost } from "./api.js";
import { escapeHtml, showToast } from "./toast.js";
import { getIdleButtonLabel, refreshTranscriptStatus } from "./downloader.js";

let isStatusPolling = false;
let cachedLogs = [];
let wasDownloading = false;
let copyLogsTimer = null;

const VALID_LOG_LEVELS = new Set(["info", "success", "warning", "error"]);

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
    setupTranscriptActions();
}

function startStatusPolling() {
    if (state.pollInterval) clearInterval(state.pollInterval);

    const pollOnce = async () => {
        if (isStatusPolling) return;
        isStatusPolling = true;
        const reqEpoch = state.statusEpoch;
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 2500);

        try {
            const { ok, data } = await apiGet("/api/status", { signal: controller.signal });
            clearTimeout(timeoutId);
            if (reqEpoch !== state.statusEpoch) return;
            if (ok) {
                state.offlineFailures = 0;
                handleEngineState(data);
            } else {
                state.offlineFailures += 1;
                if (state.offlineFailures >= 3) {
                    setConnectionStatus(false);
                }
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
    const total = Number(s.total_items) || 0;
    const ok = Number(s.succeeded) || 0;
    const skipped = Number(s.skipped) || 0;
    const failed = Number(s.failed) || 0;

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
        const meta = Object.hasOwn(ITEM_ICONS, it.status)
            ? ITEM_ICONS[it.status]
            : { icon: "•", cls: "" };
        const idxNum = Number(it.index) || 0;
        const zoomBadge = it.is_zoom ? `<span class="queue-badge">ZOOM</span>` : "";
        const errLine = it.error ? `<div class="queue-item-err">${escapeHtml(it.error)}</div>` : "";
        return `
            <div class="queue-item ${meta.cls}">
                <span class="queue-dot ${meta.cls}">${meta.icon}</span>
                <div class="queue-item-body">
                    <div class="queue-item-title-row">
                        <span class="queue-item-idx">#${idxNum}</span>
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

function updateProgressMeter(pct) {
    const safePct = Math.max(0, Math.min(100, Number(pct) || 0));
    dom.progressBarFill.style.width = `${safePct}%`;
    dom.statPercent.textContent = `${Math.round(safePct)}%`;
    const rail = dom.progressBarFill.parentElement;
    if (rail && rail.getAttribute("role") === "progressbar") {
        rail.setAttribute("aria-valuenow", String(Math.round(safePct)));
    }
}

function handleEngineState(s) {
    setConnectionStatus(true, s.engine_version || "");
    if (dom.btnUpdateEngine) {
        dom.btnUpdateEngine.classList.toggle("spinning", Boolean(s.is_updating));
    }

    const nowDownloading = (s.status === "downloading" || s.status === "processing");
    if (nowDownloading) {
        state.progressDismissed = false;
    }
    if (wasDownloading && !nowDownloading && (s.status === "completed" || s.status === "error")) {
        playCompletionChime(s.status === "error" || (s.failed || 0) > 0);
        if (s.mode === "transcript") {
            refreshTranscriptStatus();
        }
    }
    wasDownloading = nowDownloading;
    state.isDownloading = nowDownloading;
    state.lastTranscriptPath = s.last_transcript_path || "";
    renderBatchSummary(s);
    renderQueueItems(s.items);

    const showTranscriptBtns = Boolean(
        !nowDownloading && s.status === "completed" && s.mode === "transcript" && state.lastTranscriptPath
    );
    if (dom.btnCopyTranscript) {
        dom.btnCopyTranscript.style.display = showTranscriptBtns ? "inline-flex" : "none";
    }
    if (dom.btnOpenTranscript) {
        dom.btnOpenTranscript.style.display = showTranscriptBtns ? "inline-flex" : "none";
    }

    if (dom.btnRetryFailed) {
        dom.btnRetryFailed.style.display = s.has_failed_retry ? "flex" : "none";
    }

    if (state.isDownloading) {
        dom.progressCard.classList.add("active");
        dom.btnCancelDownload.style.display = "flex";
        dom.btnStartDownload.disabled = true;
        if (s.mode === "transcript") {
            dom.btnStartLabel.textContent = s.status === "processing" ? "Transcribiendo texto..." : "Preparando transcripción...";
        } else {
            dom.btnStartLabel.textContent = s.status === "processing" ? "Guardando archivo final..." : "Descargando...";
        }

        updateProgressMeter(s.progress || 0);
        dom.statSpeed.textContent = s.speed || "--";
        dom.statEta.textContent = s.eta || "--";
        dom.statSize.textContent = s.size || "--";

        dom.progressTitle.textContent = s.title || `Procesando enlace ${s.current_index} de ${s.total_items}`;
        if (s.mode === "transcript") {
            dom.progressSubtitle.textContent = s.status === "processing"
                ? "Extrayendo texto limpio (sin guardar video ni audio)"
                : `Transcripción ${s.current_index} de ${s.total_items} · Solo se guardará .txt`;
            dom.progressStateIcon.textContent = s.status === "processing" ? "📝" : "⚡";
        } else if (s.mode === "audio") {
            dom.progressSubtitle.textContent = s.status === "processing"
                ? "Extrayendo y guardando audio en formato MP3"
                : `Enlace ${s.current_index} de ${s.total_items}`;
            dom.progressStateIcon.textContent = s.status === "processing" ? "⚙️" : "⚡";
        } else {
            dom.progressSubtitle.textContent = s.status === "processing"
                ? "Combinando video con audio en contenedor final MP4"
                : `Enlace ${s.current_index} de ${s.total_items}`;
            dom.progressStateIcon.textContent = s.status === "processing" ? "⚙️" : "⚡";
        }
    } else {
        if (!state.isStarting) {
            dom.btnStartDownload.disabled = false;
            const idleLabel = getIdleButtonLabel();
            if (dom.btnStartLabel.textContent !== idleLabel) {
                dom.btnStartLabel.textContent = idleLabel;
            }
        }
        dom.btnCancelDownload.style.display = "none";

        if (s.status === "completed") {
            if (!state.progressDismissed) {
                dom.progressCard.classList.add("active");
            }
            const pctFinal = (s.succeeded === 0 && s.skipped === 0 && s.failed > 0) ? 0 : 100;
            updateProgressMeter(pctFinal);
            dom.statSpeed.textContent = "--";
            dom.statEta.textContent = "00:00";
            dom.statSize.textContent = s.size || "--";
            dom.progressTitle.textContent = s.title || "Lote finalizado";

            if (s.failed > 0) {
                dom.progressSubtitle.textContent = s.error || `${s.failed} enlace(s) fallaron. Usa "Reintentar Fallidos" o revisa el Registro técnico.`;
                dom.progressStateIcon.textContent = "⚠️";
            } else if (s.skipped > 0 && s.succeeded === 0) {
                dom.progressSubtitle.textContent = "Todos los archivos ya existían en la carpeta destino";
                dom.progressStateIcon.textContent = "ℹ️";
            } else if (s.mode === "transcript") {
                dom.progressSubtitle.textContent = "Solo se guardó el archivo .txt (cero video y cero audio residual)";
                dom.progressStateIcon.textContent = "✓";
            } else {
                dom.progressSubtitle.textContent = "Todos los archivos han sido transferidos con éxito";
                dom.progressStateIcon.textContent = "✓";
            }
        } else if (s.status === "cancelled") {
            if (!state.progressDismissed) {
                dom.progressCard.classList.add("active");
            }
            updateProgressMeter(0);
            dom.statSpeed.textContent = "--";
            dom.statEta.textContent = "--";
            dom.statSize.textContent = "--";
            dom.progressTitle.textContent = s.mode === "transcript" ? "Transcripción cancelada" : "Descarga cancelada";
            dom.progressSubtitle.textContent = "Proceso detenido y temporales limpiados";
            dom.progressStateIcon.textContent = "✕";
        } else if (s.status === "error") {
            if (!state.progressDismissed) {
                dom.progressCard.classList.add("active");
            }
            updateProgressMeter(0);
            dom.statSpeed.textContent = "--";
            dom.statEta.textContent = "--";
            dom.statSize.textContent = "--";
            dom.progressTitle.textContent = s.title || "Proceso interrumpido";
            dom.progressSubtitle.textContent = s.error || "Ocurrió un error en el proceso. Abre el Registro técnico.";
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
                .map(l => {
                    const lvl = VALID_LOG_LEVELS.has(l.level) ? l.level : "info";
                    return `<div class="log-line ${lvl}"><span class="log-t">${escapeHtml(l.time)}</span> ${escapeHtml(l.msg)}</div>`;
                })
                .join("");
        }

        if (wasAtBottom) {
            el.scrollTop = el.scrollHeight;
        }
    }
}

async function writeTextToClipboard(textToCopy) {
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(textToCopy);
            return true;
        }
    } catch {}

    try {
        const tempArea = document.createElement("textarea");
        tempArea.value = textToCopy;
        tempArea.style.position = "fixed";
        tempArea.style.left = "-9999px";
        document.body.appendChild(tempArea);
        tempArea.select();
        const copied = document.execCommand("copy");
        document.body.removeChild(tempArea);
        return copied;
    } catch {
        return false;
    }
}

async function copyLogsToClipboard() {
    let textToCopy = "";
    if (cachedLogs && cachedLogs.length > 0) {
        textToCopy = cachedLogs.map(l => `[${l.time}] [${String(l.level || "INFO").toUpperCase()}] ${l.msg}`).join("\n");
    } else if (dom.consoleBody) {
        textToCopy = dom.consoleBody.innerText.trim();
    }

    if (!textToCopy) {
        showToast("No hay registros en el terminal para copiar", "warning");
        return;
    }

    const copied = await writeTextToClipboard(textToCopy);
    if (copied) {
        showToast("¡Registros copiados al portapapeles!", "success");
        if (dom.btnCopyLogs && dom.copyLogsLabel) {
            if (copyLogsTimer) clearTimeout(copyLogsTimer);
            dom.btnCopyLogs.classList.add("copied");
            dom.copyLogsLabel.textContent = "¡Copiado!";
            copyLogsTimer = setTimeout(() => {
                dom.btnCopyLogs.classList.remove("copied");
                dom.copyLogsLabel.textContent = "Copiar";
                copyLogsTimer = null;
            }, 2000);
        }
    } else {
        showToast("No se pudo copiar automáticamente al portapapeles", "error");
    }
}

function setupTranscriptActions() {
    if (dom.btnCopyTranscript) {
        dom.btnCopyTranscript.addEventListener("click", async () => {
            if (!state.lastTranscriptPath) return;
            dom.btnCopyTranscript.disabled = true;
            try {
                const { ok, data } = await apiPost("/api/read-transcript", { path: state.lastTranscriptPath });
                if (!ok || !data.success) {
                    showToast(data.message || "No se pudo leer la transcripción", "error");
                    return;
                }
                const copied = await writeTextToClipboard(data.content || "");
                showToast(
                    copied ? `¡Transcripción copiada (${data.name || ".txt"})!` : "No se pudo copiar al portapapeles",
                    copied ? "success" : "warning"
                );
            } catch {
                showToast("Error leyendo el archivo .txt", "error");
            } finally {
                dom.btnCopyTranscript.disabled = false;
            }
        });
    }

    if (dom.btnOpenTranscript) {
        dom.btnOpenTranscript.addEventListener("click", async () => {
            if (!state.lastTranscriptPath) return;
            dom.btnOpenTranscript.disabled = true;
            try {
                const { ok, data } = await apiPost("/api/open-transcript", { path: state.lastTranscriptPath });
                if (ok && data.success) {
                    showToast(`Abriendo ${data.name || "archivo .txt"}`, "info");
                } else {
                    showToast(data.message || "No se pudo abrir el archivo .txt", "error");
                }
            } catch {
                showToast("Error abriendo el archivo .txt", "error");
            } finally {
                setTimeout(() => {
                    dom.btnOpenTranscript.disabled = false;
                }, 400);
            }
        });
    }
}

function setupConsoleDrawer() {
    dom.btnToggleConsole.addEventListener("click", () => {
        const isOpen = dom.consolePanel.classList.toggle("open");
        dom.btnToggleConsole.classList.toggle("open", isOpen);
        dom.btnToggleConsole.setAttribute("aria-expanded", isOpen ? "true" : "false");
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
