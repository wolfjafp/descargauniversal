// JOSFER PRO — Extraction Controller, Smart URL/Zoom Parser, Safe Drag & Drop & Inspector
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiGet, apiPost, persistSettings } from "./api.js";
import { showToast } from "./toast.js";

const URL_RE = /https?:\/\/[^\s<>'"`\]\)]+/gi;
const CONCAT_URL_RE = /(?<=[^\s=/?&'"(\[<])(https?:\/\/)/gi;
const ZOOM_HOST_RE = /(?:^|\.)(?:zoom\.(?:us|com|com\.cn)|zoomgov\.com)$/i;
const PASSCODE_RE = /(?:access\s+passcode|passcode|c[oó]digo\s+de\s+acceso|clave\s+de\s+acceso|contrase[nñ]a|password|clave|pwd)\s*[:=]\s*([^\s,;]+)/i;

const MAX_URLS_DROP_BYTES = 2 * 1024 * 1024; // 2 MB safety cap
const ALLOWED_URL_DROP_EXT_RE = /\.(?:txt|csv|list|md|urls)$/i;

let cachedAnalysisRaw = null;
let cachedAnalysisStats = null;
let inspectSeq = 0;

export function initDownloader() {
    applyHydratedOptions();
    setupInputEvents();
    setupUrlsDragDrop();
    setupOptionEvents();
    setupActionButtons();
    updatePrimaryButtonLabel();
    refreshTranscriptStatus();
}

function toSafeThumbnailUrl(raw) {
    if (typeof raw !== "string" || !raw.trim()) return "";
    try {
        const u = new URL(raw.trim());
        if (u.protocol !== "https:" && u.protocol !== "http:") return "";
        const h = u.hostname.toLowerCase();
        if (
            h === "localhost" || h === "0.0.0.0" || h === "::1" || h === "[::1]" ||
            /^127\./.test(h) || /^10\./.test(h) || /^192\.168\./.test(h) ||
            /^169\.254\./.test(h) || /^172\.(1[6-9]|2\d|3[01])\./.test(h)
        ) {
            return "";
        }
        return u.href;
    } catch {
        return "";
    }
}

export async function refreshTranscriptStatus() {
    if (!dom.transcriptEngineStatus) return;
    try {
        const { ok, data } = await apiGet("/api/transcript-status");
        if (!ok) return;
        if (data.installed) {
            const strong = document.createElement("strong");
            const sizeVal = Number.isFinite(Number(data.size_mb)) ? Number(data.size_mb) : 0;
            strong.textContent = `IA local lista (${sizeVal} MB)`;
            const suffix = document.createTextNode(
                " · Subtítulos nativos primero, Whisper local si faltan (0% nube)"
            );
            dom.transcriptEngineStatus.replaceChildren(strong, suffix);
        } else {
            dom.transcriptEngineStatus.textContent =
                "Subtítulos nativos (0 MB) · Si faltan (TikTok/Instagram), IA local Equilibrado se instala bajo demanda";
        }
        if (dom.btnPurgeWhisper) {
            dom.btnPurgeWhisper.style.display = data.has_files ? "inline-flex" : "none";
        }
    } catch {}
}

function syncModeUI() {
    const mode = state.downloadMode;
    const isVideo = mode === "video";
    const isTranscript = mode === "transcript";

    if (dom.modeSelector) {
        dom.modeSelector.querySelectorAll(".mode-btn").forEach(btn => {
            const active = btn.dataset.mode === mode;
            btn.classList.toggle("active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
        });
    }

    dom.qualitySelector.style.opacity = isVideo ? "1" : "0.35";
    dom.qualitySelector.style.pointerEvents = isVideo ? "auto" : "none";
    dom.qualitySelector.querySelectorAll(".quality-btn").forEach(btn => {
        btn.disabled = !isVideo;
    });

    if (dom.mediaOptionsGrid) {
        dom.mediaOptionsGrid.style.display = isTranscript ? "none" : "grid";
    }
    if (dom.transcriptOptionsPanel) {
        dom.transcriptOptionsPanel.style.display = isTranscript ? "flex" : "none";
    }
    if (dom.tileSubtitles) {
        const disableSubs = mode === "audio";
        dom.tileSubtitles.classList.toggle("disabled", disableSubs);
        dom.chkSubtitles.disabled = disableSubs;
    }
}

function applyHydratedOptions() {
    dom.qualitySelector.querySelectorAll(".quality-btn").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.quality === state.selectedQuality);
    });

    if (dom.transcriptLangSelector) {
        dom.transcriptLangSelector.querySelectorAll(".lang-btn").forEach(btn => {
            btn.classList.toggle("active", btn.dataset.lang === state.transcriptLang);
        });
    }
    if (dom.chkTranscriptTimestamps) {
        dom.chkTranscriptTimestamps.checked = state.transcriptTimestamps;
    }

    dom.chkPlaylist.checked = state.isPlaylist;
    dom.chkSubtitles.checked = state.isSubtitles;
    dom.chkMetadata.checked = state.isEmbedMetadata;
    syncModeUI();
}

function isZoomUrl(rawUrl) {
    try {
        const host = new URL(rawUrl).hostname.toLowerCase();
        return ZOOM_HOST_RE.test(host);
    } catch {
        return false;
    }
}

function cleanUrlToken(raw) {
    let url = raw.trim();
    const trailing = ".,;:!?)>]}\"'";
    while (url.length > 0 && trailing.includes(url[url.length - 1])) {
        if (url[url.length - 1] === ")" && (url.split("(").length - 1) >= (url.split(")").length - 1)) {
            break;
        }
        url = url.slice(0, -1);
    }
    return url;
}

function analyzeUrlsInput(rawText) {
    const normalized = rawText || "";
    if (cachedAnalysisRaw === normalized && cachedAnalysisStats) {
        return cachedAnalysisStats;
    }

    const lines = normalized.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    const seen = new Set();
    let uniqueCount = 0;
    let duplicateCount = 0;
    let zoomCount = 0;
    let passcodeCount = 0;
    let lastWasZoom = false;
    let lastHadPasscode = false;

    for (const rawLine of lines) {
        const line = rawLine.replace(CONCAT_URL_RE, " $1");
        const matches = [...line.matchAll(URL_RE)];
        if (matches.length > 0) {
            matches.forEach((m, idx) => {
                const url = cleanUrlToken(m[0]);
                if (!url) return;
                const zoom = isZoomUrl(url);
                const segStart = m.index + m[0].length;
                const segEnd = idx + 1 < matches.length ? matches[idx + 1].index : line.length;
                const trailing = line.slice(segStart, segEnd);
                const hasPass = PASSCODE_RE.test(trailing) || (zoom && /\|\s*[^\s|]+\s*$/.test(trailing));

                if (seen.has(url)) {
                    duplicateCount++;
                } else {
                    seen.add(url);
                    uniqueCount++;
                    if (zoom) zoomCount++;
                    if (hasPass) passcodeCount++;
                }
                lastWasZoom = zoom;
                lastHadPasscode = hasPass;
            });
        } else if (lastWasZoom && !lastHadPasscode && PASSCODE_RE.test(line)) {
            passcodeCount++;
            lastHadPasscode = true;
        }
    }

    cachedAnalysisRaw = normalized;
    cachedAnalysisStats = { uniqueCount, duplicateCount, zoomCount, passcodeCount, lines };
    return cachedAnalysisStats;
}

export function getIdleButtonLabel(precomputedStats = null) {
    const stats = precomputedStats || analyzeUrlsInput(dom.txtUrls.value);
    const mode = state.downloadMode;

    if (mode === "transcript") {
        if (stats.uniqueCount === 0) return "Extraer Transcripción (.txt)";
        if (stats.uniqueCount === 1) return "Transcribir 1 Video (.txt)";
        return `Transcribir ${stats.uniqueCount} Videos (.txt)`;
    }

    const isAudio = mode === "audio";
    const noun = isAudio ? "Audio" : "Video";
    const plural = isAudio ? "Audios MP3" : "Videos";

    if (stats.uniqueCount === 0) {
        return isAudio ? "Descargar Audio (MP3)" : "Descargar Videos";
    }
    if (stats.uniqueCount === 1) {
        return stats.zoomCount === 1 && !isAudio
            ? "Descargar 1 Clase de Zoom"
            : `Descargar 1 ${noun}`;
    }
    if (stats.zoomCount === stats.uniqueCount && !isAudio) {
        return `Descargar ${stats.uniqueCount} Clases de Zoom`;
    }
    return `Descargar ${stats.uniqueCount} ${plural}`;
}

function updatePrimaryButtonLabel(precomputedStats = null) {
    if (!state.isDownloading && !state.isStarting) {
        const nextLabel = getIdleButtonLabel(precomputedStats);
        if (dom.btnStartLabel.textContent !== nextLabel) {
            dom.btnStartLabel.textContent = nextLabel;
        }
    }
}

export function appendUrlsToBox(text) {
    const clean = (text || "").trim();
    if (!clean) return;
    const current = dom.txtUrls.value.trim();
    dom.txtUrls.value = current ? `${current}\n${clean}` : clean;
    handleUrlsInput();
}

function setupUrlsDragDrop() {
    const shell = dom.txtUrls;
    ["dragenter", "dragover"].forEach(ev => {
        shell.addEventListener(ev, (e) => {
            e.preventDefault();
            shell.classList.add("drag-over");
        });
    });

    ["dragleave", "drop"].forEach(ev => {
        shell.addEventListener(ev, (e) => {
            e.preventDefault();
            shell.classList.remove("drag-over");
        });
    });

    shell.addEventListener("drop", async (e) => {
        const file = e.dataTransfer?.files?.[0];
        if (file) {
            if (file.size > MAX_URLS_DROP_BYTES) {
                showToast("El archivo de enlaces supera el límite permitido (2 MB)", "error");
                return;
            }
            if (file.name && !ALLOWED_URL_DROP_EXT_RE.test(file.name) && file.type && !file.type.startsWith("text/")) {
                showToast("Arrastra un archivo de texto (.txt) con enlaces", "warning");
                return;
            }
            try {
                const text = await file.text();
                appendUrlsToBox(text);
                showToast(`Lista cargada desde ${file.name}`, "success");
            } catch {
                showToast("No se pudo leer el archivo", "error");
            }
            return;
        }
        const droppedText = e.dataTransfer?.getData("text/plain");
        if (droppedText) {
            appendUrlsToBox(droppedText);
        }
    });
}

function setupInputEvents() {
    dom.txtUrls.addEventListener("input", handleUrlsInput);
    dom.txtUrls.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
            e.preventDefault();
            startDownload();
        }
    });

    if (dom.previewThumb) {
        dom.previewThumb.addEventListener("error", () => {
            dom.previewThumb.style.display = "none";
            dom.previewThumb.removeAttribute("src");
        });
    }

    dom.btnClearUrls.addEventListener("click", async () => {
        inspectSeq++;
        dom.txtUrls.value = "";
        dom.previewCard.style.display = "none";
        dom.previewThumb.removeAttribute("src");
        handleUrlsInput();

        if (!state.isDownloading && !state.isStarting) {
            try {
                state.statusEpoch++;
                state.progressDismissed = false;
                await apiPost("/api/reset");
                dom.progressCard.classList.remove("active");
                dom.btnStartDownload.disabled = false;
                updatePrimaryButtonLabel();
            } catch {}
        }
    });

    dom.btnPasteClipboard.addEventListener("click", async () => {
        try {
            const text = await navigator.clipboard.readText();
            if (!text || !text.trim()) {
                showToast("No hay nada copiado en el portapapeles", "warning");
                return;
            }
            appendUrlsToBox(text);
            showToast("Enlaces pegados", "success");
        } catch {
            dom.txtUrls.focus();
            showToast("Permiso de portapapeles bloqueado — usa Ctrl+V en el cuadro", "warning");
        }
    });

    if (dom.btnReverseUrls) {
        dom.btnReverseUrls.addEventListener("click", reverseUrlsOrder);
    }

    dom.btnInspectUrl.addEventListener("click", inspectUrl);
    dom.btnClosePreview.addEventListener("click", () => {
        inspectSeq++;
        dom.previewCard.style.display = "none";
        dom.previewThumb.removeAttribute("src");
    });
}

function reverseUrlsOrder() {
    const rawLines = (dom.txtUrls.value || "").split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    if (rawLines.length < 2) {
        showToast("Agrega al menos 2 enlaces para invertir el orden", "warning");
        return;
    }

    const blocks = [];
    for (const rawLine of rawLines) {
        const splitLine = rawLine.replace(CONCAT_URL_RE, "\n$1").split("\n").map(s => s.trim()).filter(Boolean);
        for (const line of splitLine) {
            const hasUrl = URL_RE.test(line);
            URL_RE.lastIndex = 0;
            if (hasUrl) {
                blocks.push([line]);
            } else if (blocks.length > 0 && PASSCODE_RE.test(line)) {
                blocks[blocks.length - 1].push(line);
            } else {
                blocks.push([line]);
            }
        }
    }

    if (blocks.length < 2) {
        showToast("Agrega al menos 2 enlaces para invertir el orden", "warning");
        return;
    }

    blocks.reverse();
    dom.txtUrls.value = blocks.map(b => b.join("\n")).join("\n");
    handleUrlsInput();
    showToast(`Orden invertido (${blocks.length} elementos)`, "success");
}

function handleUrlsInput() {
    inspectSeq++;
    const stats = analyzeUrlsInput(dom.txtUrls.value);
    const parts = [`${stats.uniqueCount} enlace${stats.uniqueCount === 1 ? "" : "s"}`];

    if (stats.zoomCount > 0) parts.push(`${stats.zoomCount} Zoom`);
    if (stats.passcodeCount > 0) parts.push(`${stats.passcodeCount} con clave`);
    if (stats.duplicateCount > 0) {
        parts.push(`${stats.duplicateCount} repetido${stats.duplicateCount === 1 ? "" : "s"}`);
    }

    dom.urlCounter.textContent = parts.join(" · ");

    if (stats.zoomCount > 0) {
        dom.urlCounter.style.background = "rgba(48, 209, 88, 0.16)";
        dom.urlCounter.style.color = "var(--text-green)";
    } else if (stats.duplicateCount > 0) {
        dom.urlCounter.style.background = "rgba(255, 159, 10, 0.16)";
        dom.urlCounter.style.color = "var(--text-orange)";
    } else {
        dom.urlCounter.style.background = "rgba(10, 132, 255, 0.14)";
        dom.urlCounter.style.color = "var(--text-blue)";
    }

    updatePrimaryButtonLabel(stats);

    if (!state.isDownloading && !state.isStarting && dom.progressCard.classList.contains("active")) {
        state.progressDismissed = true;
        dom.progressCard.classList.remove("active");
    }
}

async function inspectUrl() {
    const rawText = dom.txtUrls.value.trim();
    const stats = analyzeUrlsInput(rawText);
    if (stats.uniqueCount === 0) {
        showToast("Pega primero un enlace válido (http/https)", "warning");
        return;
    }

    const mySeq = ++inspectSeq;
    const snippet = stats.lines.slice(0, 2).join("\n");
    dom.btnInspectUrl.disabled = true;
    showToast("Consultando información del video...", "info");
    try {
        const { data } = await apiPost("/api/inspect-url", {
            url: snippet,
            cookie_source: state.cookieSource
        });
        if (mySeq !== inspectSeq) return;
        if (data.success) {
            dom.previewTitle.textContent = data.title;
            dom.previewAuthor.textContent = data.uploader;
            dom.previewDuration.textContent = data.duration;
            const safeThumb = toSafeThumbnailUrl(data.thumbnail);
            if (safeThumb) {
                dom.previewThumb.src = safeThumb;
                dom.previewThumb.style.display = "block";
            } else {
                dom.previewThumb.style.display = "none";
                dom.previewThumb.removeAttribute("src");
            }
            dom.previewCard.style.display = "flex";
            showToast("Información lista", "success");
        } else {
            showToast(data.error || "No se pudo obtener información", "error");
        }
    } catch {
        if (mySeq === inspectSeq) {
            showToast("Error consultando el enlace", "error");
        }
    } finally {
        dom.btnInspectUrl.disabled = false;
    }
}

function setupOptionEvents() {
    dom.qualitySelector.querySelectorAll(".quality-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            if (btn.disabled) return;
            dom.qualitySelector.querySelectorAll(".quality-btn").forEach(b => b.classList.remove("active"));
            btn.classList.add("active");
            state.selectedQuality = btn.dataset.quality;
            persistSettings({ quality: state.selectedQuality });
        });
    });

    if (dom.modeSelector) {
        dom.modeSelector.querySelectorAll(".mode-btn").forEach(btn => {
            btn.addEventListener("click", () => {
                const nextMode = btn.dataset.mode;
                if (!["video", "audio", "transcript"].includes(nextMode)) return;
                state.downloadMode = nextMode;
                syncModeUI();
                persistSettings({
                    download_mode: nextMode,
                    audio_only: nextMode === "audio"
                });
                updatePrimaryButtonLabel();
                if (nextMode === "transcript") {
                    refreshTranscriptStatus();
                }
            });
        });
    }

    if (dom.transcriptLangSelector) {
        dom.transcriptLangSelector.querySelectorAll(".lang-btn").forEach(btn => {
            btn.addEventListener("click", () => {
                dom.transcriptLangSelector.querySelectorAll(".lang-btn").forEach(b => b.classList.remove("active"));
                btn.classList.add("active");
                state.transcriptLang = btn.dataset.lang;
                persistSettings({ transcript_lang: state.transcriptLang });
            });
        });
    }

    if (dom.chkTranscriptTimestamps) {
        dom.chkTranscriptTimestamps.addEventListener("change", (e) => {
            state.transcriptTimestamps = e.target.checked;
            persistSettings({ transcript_timestamps: state.transcriptTimestamps });
        });
    }

    if (dom.btnPurgeWhisper) {
        dom.btnPurgeWhisper.addEventListener("click", async () => {
            if (!confirm("¿Eliminar el motor IA local (motor/whisper) para liberar espacio? Se volverá a descargar solo si transcribes un video sin subtítulos.")) {
                return;
            }
            dom.btnPurgeWhisper.disabled = true;
            try {
                const { data } = await apiPost("/api/transcript-purge");
                showToast(data.message || "Motor IA eliminado", data.success ? "info" : "warning");
                await refreshTranscriptStatus();
            } catch {
                showToast("Error eliminando motor IA", "error");
            } finally {
                dom.btnPurgeWhisper.disabled = false;
            }
        });
    }

    dom.chkPlaylist.addEventListener("change", (e) => {
        state.isPlaylist = e.target.checked;
        persistSettings({ playlist: state.isPlaylist });
    });
    dom.chkSubtitles.addEventListener("change", (e) => {
        state.isSubtitles = e.target.checked;
        persistSettings({ subtitles: state.isSubtitles });
    });
    dom.chkMetadata.addEventListener("change", (e) => {
        state.isEmbedMetadata = e.target.checked;
        persistSettings({ embed_metadata: state.isEmbedMetadata });
    });
}

function setupActionButtons() {
    dom.btnStartDownload.addEventListener("click", startDownload);
    dom.btnCancelDownload.addEventListener("click", cancelDownload);

    if (dom.btnRetryFailed) {
        dom.btnRetryFailed.addEventListener("click", retryFailedDownloads);
    }

    let isRequestingUpdate = false;
    dom.btnUpdateEngine.addEventListener("click", async () => {
        if (isRequestingUpdate) return;
        isRequestingUpdate = true;
        dom.btnUpdateEngine.disabled = true;
        try {
            showToast("Buscando actualización de yt-dlp...", "info");
            const { data } = await apiPost("/api/update-engine");
            showToast(data.message, data.success ? "info" : "warning");
        } catch {
            showToast("Error comunicando con el servidor", "error");
        } finally {
            setTimeout(() => {
                isRequestingUpdate = false;
                dom.btnUpdateEngine.disabled = false;
            }, 800);
        }
    });
}

async function startDownload() {
    if (state.isDownloading || state.isStarting) return;

    const rawText = dom.txtUrls.value.trim();
    const stats = analyzeUrlsInput(rawText);
    const dest = (state.destination || "").trim();

    if (!dest) {
        showToast("Elige una carpeta donde guardar los archivos", "error");
        return;
    }
    if (stats.uniqueCount === 0) {
        showToast("Pega al menos un enlace válido (http:// o https://)", "error");
        return;
    }

    if (state.cancelResetTimer) {
        clearTimeout(state.cancelResetTimer);
        state.cancelResetTimer = null;
    }

    state.statusEpoch++;
    state.progressDismissed = false;
    state.isStarting = true;
    dom.btnStartDownload.disabled = true;
    dom.btnStartLabel.textContent =
        state.downloadMode === "transcript" ? "Preparando transcripción..." : "Preparando descarga...";

    try {
        const { data } = await apiPost("/api/download", {
            urls: stats.lines,
            destination: dest,
            category: "",
            mode: state.downloadMode,
            quality: state.selectedQuality,
            playlist: state.downloadMode === "transcript" ? false : state.isPlaylist,
            subtitles: state.downloadMode === "video" ? state.isSubtitles : false,
            embed_metadata: state.downloadMode === "transcript" ? false : state.isEmbedMetadata,
            cookie_source: state.cookieSource,
            transcript_lang: state.transcriptLang,
            transcript_timestamps: state.transcriptTimestamps
        });

        if (data.success) {
            state.isDownloading = true;
            showToast(data.message || "Proceso iniciado", "success");
            dom.progressCard.classList.add("active");
            dom.btnCancelDownload.style.display = "flex";
            dom.btnStartLabel.textContent =
                state.downloadMode === "transcript" ? "Transcribiendo..." : "Descargando...";
        } else {
            showToast(data.message || "Error al iniciar", "error");
            dom.btnStartDownload.disabled = false;
            updatePrimaryButtonLabel(stats);
        }
    } catch {
        showToast("Error comunicando con el motor", "error");
        dom.btnStartDownload.disabled = false;
        updatePrimaryButtonLabel(stats);
    } finally {
        state.isStarting = false;
    }
}

async function retryFailedDownloads() {
    if (state.isDownloading || state.isStarting) return;
    if (state.cancelResetTimer) {
        clearTimeout(state.cancelResetTimer);
        state.cancelResetTimer = null;
    }

    state.statusEpoch++;
    state.progressDismissed = false;
    state.isStarting = true;
    dom.btnStartDownload.disabled = true;
    dom.btnStartLabel.textContent = "Reintentando fallidos...";

    try {
        const { data } = await apiPost("/api/retry-failed", {
            cookie_source: state.cookieSource
        });
        if (data.success) {
            state.isDownloading = true;
            showToast(data.message || "Reintentando enlaces fallidos", "success");
            dom.progressCard.classList.add("active");
            dom.btnCancelDownload.style.display = "flex";
            if (dom.btnRetryFailed) dom.btnRetryFailed.style.display = "none";
        } else {
            showToast(data.message || "No hay enlaces fallidos para reintentar", "warning");
            dom.btnStartDownload.disabled = false;
            updatePrimaryButtonLabel();
        }
    } catch {
        showToast("Error al reintentar enlaces fallidos", "error");
        dom.btnStartDownload.disabled = false;
        updatePrimaryButtonLabel();
    } finally {
        state.isStarting = false;
    }
}

let isCancelling = false;
async function cancelDownload() {
    if (isCancelling) return;
    isCancelling = true;
    dom.btnCancelDownload.disabled = true;
    state.statusEpoch++;
    try {
        await apiPost("/api/cancel");
        showToast("Deteniendo proceso...", "warning");
        if (state.cancelResetTimer) {
            clearTimeout(state.cancelResetTimer);
        }
        state.cancelResetTimer = setTimeout(() => {
            state.cancelResetTimer = null;
            if (!state.isDownloading && !state.isStarting) {
                dom.btnStartDownload.disabled = false;
                updatePrimaryButtonLabel();
            }
        }, 1200);
    } catch {
    } finally {
        setTimeout(() => {
            isCancelling = false;
            dom.btnCancelDownload.disabled = false;
        }, 500);
    }
}
