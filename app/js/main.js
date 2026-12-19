// JOSFER PRO — Client Main Bootstrap (SQLite Settings Hydration + Modular ES6)
import { dom } from "./dom.js";
import { hydrateState } from "./state.js";
import { loadSettings, apiPost } from "./api.js";
import { initTheme } from "./theme.js";
import { initFolderManager, closeNewFolderBox } from "./folder.js";
import { initVault, closeVaultModal } from "./vault.js";
import { initDownloader } from "./downloader.js";
import { initTelemetry } from "./telemetry.js";
import { initHistory, closeHistoryModal } from "./history.js";
import { showToast } from "./toast.js";

function setupGlobalActions() {
    // Prevent accidental Edge navigation if a user drops a file outside drop zones
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", (e) => e.preventDefault());

    if (dom.btnShortcut) {
        dom.btnShortcut.addEventListener("click", async () => {
            dom.btnShortcut.disabled = true;
            try {
                const { data } = await apiPost("/api/create-shortcut");
                showToast(data.message || "Acceso directo creado", data.success ? "success" : "error");
            } catch {
                showToast("Error creando acceso directo", "error");
            } finally {
                dom.btnShortcut.disabled = false;
            }
        });
    }

    if (dom.btnExportPortable) {
        dom.btnExportPortable.addEventListener("click", async () => {
            dom.btnExportPortable.disabled = true;
            dom.btnExportPortable.classList.add("spinning");
            showToast("Empaquetando copia limpia para compartir...", "info");
            try {
                const { data } = await apiPost("/api/export-portable");
                showToast(data.message || "Copia limpia exportada", data.success ? "success" : "error");
            } catch {
                showToast("Error exportando copia portable", "error");
            } finally {
                dom.btnExportPortable.disabled = false;
                dom.btnExportPortable.classList.remove("spinning");
            }
        });
    }

    if (dom.linkCredit) {
        dom.linkCredit.addEventListener("click", async (e) => {
            e.preventDefault();
            try {
                const { ok, data } = await apiPost("/api/open-external", { url: dom.linkCredit.href });
                if (!ok || !data.success) {
                    window.open(dom.linkCredit.href, "_blank", "noopener,noreferrer");
                }
            } catch {
                window.open(dom.linkCredit.href, "_blank", "noopener,noreferrer");
            }
        });
    }

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            closeVaultModal();
            closeHistoryModal();
            closeNewFolderBox();
        }
    });
}

document.addEventListener("DOMContentLoaded", async () => {
    const saved = await loadSettings();
    hydrateState(saved);

    initTheme();
    await initFolderManager();
    initVault();
    initDownloader();
    initHistory();
    initTelemetry();
    setupGlobalActions();
});

// Resilient non-overlapping heartbeat with timeout
let isPinging = false;
async function sendPing() {
    if (isPinging) return;
    isPinging = true;
    const controller = new AbortController();
    const tid = setTimeout(() => controller.abort(), 1500);
    try {
        await apiPost("/api/ping", null, { signal: controller.signal });
    } catch {
    } finally {
        clearTimeout(tid);
        isPinging = false;
    }
}

setInterval(sendPing, 2000);
window.addEventListener("focus", sendPing);
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
        sendPing();
    }
});
