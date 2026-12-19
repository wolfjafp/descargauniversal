// JOSFER PRO — Extraction Controller, Smart URL/Zoom Parser, Drag & Drop & Inspector
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiPost, persistSettings } from "./api.js";
import { showToast } from "./toast.js";

const URL_RE = /https?:\/\/[^\s<>'"`\]\)]+/gi;
const CONCAT_URL_RE = /(?<=[^\s=/?&'"(\[<])(https?:\/\/)/gi;
const ZOOM_HOST_RE = /(?:^|\.)(?:zoom\.(?:us|com|com\.cn)|zoomgov\.com)$/i;
const PASSCODE_RE = /(?:access\s+passcode|passcode|c[oó]digo\s+de\s+acceso|clave\s+de\s+acceso|contrase[nñ]a|password|clave|pwd)\s*[:=]\s*([^\s,;]+)/i;

export function initDownloader() {
    applyHydratedOptions();
    setupInputEvents();
    setupUrlsDragDrop();
    setupOptionEvents();
    setupActionButtons();
    updatePrimaryButtonLabel();
}

function applyHydratedOptions() {
    dom.qualitySelector.querySelectorAll(".quality-btn").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.quality === state.selectedQuality);
    });

    dom.chkAudioOnly.checked = state.isAudioOnly;
    dom.qualitySelector.style.opacity = state.isAudioOnly ? "0.35" : "1";
    dom.qualitySelector.style.pointerEvents = state.isAudioOnly ? "none" : "auto";

    dom.chkPlaylist.checked = state.isPlaylist;
    dom.chkSubtitles.checked = state.isSubtitles;
    dom.chkMetadata.checked = state.isEmbedMetadata;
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
    const lines = (rawText || "").split(/\r?\n/).map(l => l.trim()).filter(Boolean);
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

    return { uniqueCount, duplicateCount, zoomCount, passcodeCount, lines };
}

export function getIdleButtonLabel() {
    const stats = analyzeUrlsInput(dom.txtUrls.value);
    const noun = state.isAudioOnly ? "Audio" : "Video";
    const plural = state.isAudioOnly ? "Audios MP3" : "Videos";

    if (stats.uniqueCount === 0) {
        return state.isAudioOnly ? "Descargar Audio (MP3)" : "Descargar Videos";
    }
    if (stats.uniqueCount === 1) {
        return stats.zoomCount === 1 && !state.isAudioOnly
            ? "Descargar 1 Clase de Zoom"
            : `Descargar 1 ${noun}`;
    }
    if (stats.zoomCount === stats.uniqueCount && !state.isAudioOnly) {
        return `Descargar ${stats.uniqueCount} Clases de Zoom`;
    }
    return `Descargar ${stats.uniqueCount} ${plural}`;
}

function updatePrimaryButtonLabel() {
    if (!state.isDownloading && !state.isStarting) {
        dom.btnStartLabel.textContent = getIdleButtonLabel();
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

    dom.btnClearUrls.addEventListener("click", async () => {
        dom.txtUrls.value = "";
        dom.previewCard.style.display = "none";
        handleUrlsInput();

        if (!state.isDownloading) {
            try {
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
            showToast("Permiso de portapapeles no disponible", "warning");
        }
    });

    if (dom.btnReverseUrls) {
        dom.btnReverseUrls.addEventListener("click", reverseUrlsOrder);
    }

    dom.btnInspectUrl.addEventListener("click", inspectUrl);
    dom.btnClosePreview.addEventListener("click", () => {
        dom.previewCard.style.display = "none";
    });
}

function reverseUrlsOrder() {
    const rawLines = (dom.txtUrls.value || "").split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    if (rawLines.length < 2) {
        showToast("Agrega al menos 2 enlaces para invertir el orden", "warning");
        return;
    }

    // Group each URL line with any immediately following passcode line so passcodes stay attached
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
        dom.urlCounter.style.color = "var(--accent-blue)";
    }

    updatePrimaryButtonLabel();

    if (!state.isDownloading && dom.progressCard.classList.contains("active")) {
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

    const snippet = stats.lines.slice(0, 2).join("\n");
    dom.btnInspectUrl.disabled = true;
    showToast("Consultando información del video...", "info");
    try {
        const { data } = await apiPost("/api/inspect-url", {
            url: snippet,
            cookie_source: state.cookieSource
        });
        if (data.success) {
            dom.previewTitle.textContent = data.title;
            dom.previewAuthor.textContent = data.uploader;
            dom.previewDuration.textContent = data.duration;
            if (data.thumbnail) {
                dom.previewThumb.src = data.thumbnail;
                dom.previewThumb.style.display = "block";
            } else {
                dom.previewThumb.style.display = "none";
            }
            dom.previewCard.style.display = "flex";
            showToast("Información lista", "success");
        } else {
            showToast(data.error || "No se pudo obtener información", "error");
        }
    } catch {
        showToast("Error consultando el enlace", "error");
    } finally {
        dom.btnInspectUrl.disabled = false;
    }
}

function setupOptionEvents() {
    dom.qualitySelector.querySelectorAll(".quality-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            dom.qualitySelector.querySelectorAll(".quality-btn").forEach(b => b.classList.remove("active"));
            btn.classList.add("active");
            state.selectedQuality = btn.dataset.quality;
            persistSettings({ quality: state.selectedQuality });
        });
    });

    dom.chkAudioOnly.addEventListener("change", (e) => {
        state.isAudioOnly = e.target.checked;
        dom.qualitySelector.style.opacity = state.isAudioOnly ? "0.35" : "1";
        dom.qualitySelector.style.pointerEvents = state.isAudioOnly ? "none" : "auto";
        persistSettings({ audio_only: state.isAudioOnly });
        updatePrimaryButtonLabel();
    });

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

    dom.btnUpdateEngine.addEventListener("click", async () => {
        try {
            showToast("Buscando actualización de yt-dlp...", "info");
            const { data } = await apiPost("/api/update-engine");
            showToast(data.message, data.success ? "info" : "warning");
        } catch {
            showToast("Error comunicando con el servidor", "error");
        }
    });
}

async function startDownload() {
    if (state.isDownloading || state.isStarting) return;

    const rawText = dom.txtUrls.value.trim();
    const stats = analyzeUrlsInput(rawText);
    const dest = (state.destination || "").trim();

    if (!dest) {
        showToast("Elige una carpeta donde guardar los videos", "error");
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

    state.isStarting = true;
    dom.btnStartDownload.disabled = true;
    dom.btnStartLabel.textContent = "Preparando descarga...";

    try {
        const { data } = await apiPost("/api/download", {
            urls: stats.lines,
            destination: dest,
            category: "",
            mode: state.isAudioOnly ? "audio" : "video",
            quality: state.selectedQuality,
            playlist: state.isPlaylist,
            subtitles: state.isSubtitles,
            embed_metadata: state.isEmbedMetadata,
            cookie_source: state.cookieSource
        });

        if (data.success) {
            showToast(data.message || "Descarga iniciada", "success");
            dom.progressCard.classList.add("active");
            dom.btnCancelDownload.style.display = "flex";
            dom.btnStartLabel.textContent = "Descargando...";
        } else {
            showToast(data.message || "Error al iniciar", "error");
            dom.btnStartDownload.disabled = false;
            updatePrimaryButtonLabel();
        }
    } catch {
        showToast("Error comunicando con el motor", "error");
        dom.btnStartDownload.disabled = false;
        updatePrimaryButtonLabel();
    } finally {
        state.isStarting = false;
    }
}

async function retryFailedDownloads() {
    if (state.isDownloading || state.isStarting) return;
    state.isStarting = true;
    dom.btnStartDownload.disabled = true;
    dom.btnStartLabel.textContent = "Reintentando fallidos...";

    try {
        const { data } = await apiPost("/api/retry-failed", {
            cookie_source: state.cookieSource
        });
        if (data.success) {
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

async function cancelDownload() {
    try {
        await apiPost("/api/cancel");
        showToast("Deteniendo descarga...", "warning");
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
    } catch {}
}
