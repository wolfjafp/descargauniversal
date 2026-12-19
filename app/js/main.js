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
        dom.linkCredit.addEventListener("click", (e) => {
            e.preventDefault();
            apiPost("/api/open-external", { url: dom.linkCredit.href }).catch(() => {});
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
    initFolderManager();
    initVault();
    initDownloader();
    initHistory();
    initTelemetry();
    setupGlobalActions();
});

// Resilient Heartbeat
function sendPing() {
    apiPost("/api/ping").catch(() => {});
}

setInterval(sendPing, 2000);
window.addEventListener("focus", sendPing);
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
        sendPing();
    }
});
