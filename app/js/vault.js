// JOSFER PRO — Cookie & Authentication Vault Controller (with Drag & Drop .txt)
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiGet, apiPost, persistSettings } from "./api.js";
import { showToast } from "./toast.js";

const SOURCE_LABELS = {
    file: "Archivo Local",
    firefox: "Mozilla Firefox",
    edge: "Microsoft Edge",
    chrome: "Google Chrome",
    none: "Sin Cookies (Público)"
};

export function initVault() {
    updateVaultStatus();
    setupVaultEvents();
    setupVaultDragDrop();
}

function renderHealthBanner(data) {
    if (!dom.vaultHealthBanner) return;

    if (state.cookieSource === "none") {
        dom.vaultHealthBanner.className = "vault-health-banner info";
        dom.vaultHealthBanner.textContent = "Modo público activo: no se enviarán cookies de sesión.";
        dom.vaultHealthBanner.style.display = "block";
        return;
    }

    if (state.cookieSource === "firefox") {
        dom.vaultHealthBanner.className = "vault-health-banner";
        dom.vaultHealthBanner.textContent = "✓ Firefox en vivo: compatible con Windows sin bloqueo App-Bound Encryption.";
        dom.vaultHealthBanner.style.display = "block";
        return;
    }

    if (state.cookieSource === "edge" || state.cookieSource === "chrome") {
        dom.vaultHealthBanner.className = "vault-health-banner warning";
        dom.vaultHealthBanner.textContent = "⚠️ Chrome/Edge en Windows 11 cifran cookies con ABE y bloquean su base si están abiertos. Para Zoom/ISIL recomendamos cookies.txt o Firefox.";
        dom.vaultHealthBanner.style.display = "block";
        return;
    }

    if (!data.has_vault) {
        dom.vaultHealthBanner.style.display = "none";
        return;
    }

    const domainsText = (data.domains || []).slice(0, 3).join(", ");
    if (data.has_zoom && data.zoom_expired) {
        dom.vaultHealthBanner.className = "vault-health-banner warning";
        dom.vaultHealthBanner.textContent = `⚠️ Cookies de Zoom expiradas (${data.expired_count}/${data.cookie_count}). Renueva y re-exporta cookies.txt desde tu navegador.`;
    } else if (data.has_zoom) {
        dom.vaultHealthBanner.className = "vault-health-banner";
        dom.vaultHealthBanner.textContent = `✓ Zoom listo (${data.active_count} activas · ${domainsText}). Se ejecutan en copias aisladas de solo lectura.`;
    } else {
        dom.vaultHealthBanner.className = "vault-health-banner info";
        dom.vaultHealthBanner.textContent = `Archivo activo: ${data.active_count} cookies vigentes (${domainsText || "dominios cargados"}).`;
    }
    dom.vaultHealthBanner.style.display = "block";
}

async function updateVaultStatus() {
    try {
        const { ok, data } = await apiGet("/api/vault-status");
        if (!ok) return;

        if (data.has_vault) {
            const kb = Math.max(1, Math.round(data.size_bytes / 1024));
            dom.vaultFileStatus.textContent = `Archivo cargado (${kb} KB · ${data.active_count || 0} activas) en vault/cookies.txt`;
        } else {
            dom.vaultFileStatus.textContent = "Sin archivo cargado en bóveda";
        }

        dom.cookieSourceRadios.forEach(r => {
            r.checked = (r.value === state.cookieSource);
        });

        renderHealthBanner(data);

        if (state.cookieSource === "firefox") {
            dom.vaultPill.classList.add("active");
            dom.vaultStatusText.textContent = "Cookies · Firefox";
            dom.btnImportVault.textContent = "Cambiar";
            dom.btnClearVault.style.display = "none";
        } else if (state.cookieSource === "edge") {
            dom.vaultPill.classList.add("active");
            dom.vaultStatusText.textContent = "Cookies · Edge";
            dom.btnImportVault.textContent = "Cambiar";
            dom.btnClearVault.style.display = "none";
        } else if (state.cookieSource === "chrome") {
            dom.vaultPill.classList.add("active");
            dom.vaultStatusText.textContent = "Cookies · Chrome";
            dom.btnImportVault.textContent = "Cambiar";
            dom.btnClearVault.style.display = "none";
        } else if (state.cookieSource === "none") {
            dom.vaultPill.classList.remove("active");
            dom.vaultStatusText.textContent = "Solo videos públicos";
            dom.btnImportVault.textContent = "Importar cookies";
            dom.btnClearVault.style.display = "none";
        } else {
            if (data.has_vault) {
                const domainCount = Array.isArray(data.domains) ? data.domains.length : 0;
                dom.vaultPill.classList.add("active");
                dom.vaultStatusText.textContent = data.has_zoom && domainCount <= 2
                    ? "Cookies · Zoom"
                    : "Cookies activas";
                dom.btnImportVault.textContent = "Cambiar";
                dom.btnClearVault.style.display = "inline-flex";
            } else {
                dom.vaultPill.classList.remove("active");
                dom.vaultStatusText.textContent = "Sin cookies";
                dom.btnImportVault.textContent = "Importar cookies";
                dom.btnClearVault.style.display = "none";
            }
        }
    } catch {}
}

function openVaultModal() {
    updateVaultStatus();
    dom.vaultModal.classList.add("active");
}

export function closeVaultModal() {
    dom.vaultModal.classList.remove("active");
}

async function saveRawCookieContent(content) {
    try {
        const { data } = await apiPost("/api/vault-paste", { content });
        if (data.success) {
            dom.txtPasteCookies.value = "";
            dom.vaultPasteBox.style.display = "none";
            state.cookieSource = "file";
            persistSettings({ cookie_source: "file" });
            showToast(data.message, "success");
            updateVaultStatus();
        } else {
            showToast(data.message || "Error al guardar", "error");
        }
    } catch {
        showToast("Error al guardar cookies", "error");
    }
}

function setupVaultDragDrop() {
    const card = dom.vaultModal.querySelector(".modal-card");
    if (!card) return;

    ["dragenter", "dragover"].forEach(ev => {
        card.addEventListener(ev, (e) => {
            e.preventDefault();
            card.classList.add("drag-over");
        });
    });

    ["dragleave", "drop"].forEach(ev => {
        card.addEventListener(ev, (e) => {
            e.preventDefault();
            card.classList.remove("drag-over");
        });
    });

    card.addEventListener("drop", async (e) => {
        const file = e.dataTransfer?.files?.[0];
        if (!file) return;
        try {
            const text = await file.text();
            await saveRawCookieContent(text);
        } catch {
            showToast("No se pudo leer el archivo soltado", "error");
        }
    });
}

function setupVaultEvents() {
    dom.vaultPill.addEventListener("click", openVaultModal);
    dom.vaultPill.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            openVaultModal();
        }
    });
    dom.btnImportVault.addEventListener("click", (e) => {
        e.stopPropagation();
        openVaultModal();
    });
    dom.btnCloseVaultModal.addEventListener("click", closeVaultModal);
    dom.vaultModal.addEventListener("click", (e) => {
        if (e.target === dom.vaultModal) closeVaultModal();
    });

    dom.cookieSourceRadios.forEach(radio => {
        radio.addEventListener("change", (e) => {
            state.cookieSource = e.target.value;
            persistSettings({ cookie_source: state.cookieSource });
            updateVaultStatus();
            showToast(`Autenticación: ${SOURCE_LABELS[state.cookieSource] || state.cookieSource}`, "info");
        });
    });

    dom.btnModalImportFile.addEventListener("click", async () => {
        try {
            const { data } = await apiPost("/api/vault-import");
            if (data.success) {
                state.cookieSource = "file";
                persistSettings({ cookie_source: "file" });
                showToast(data.message, "success");
                updateVaultStatus();
            } else {
                showToast(data.message || "Importación cancelada", "warning");
            }
        } catch {
            showToast("Error al importar llaves", "error");
        }
    });

    dom.btnModalTogglePaste.addEventListener("click", () => {
        const isHidden = (dom.vaultPasteBox.style.display === "none" || !dom.vaultPasteBox.style.display);
        dom.vaultPasteBox.style.display = isHidden ? "flex" : "none";
        if (isHidden) dom.txtPasteCookies.focus();
    });

    dom.btnSavePastedCookies.addEventListener("click", async () => {
        const content = dom.txtPasteCookies.value.trim();
        if (!content) {
            showToast("Pega el texto de cookies primero", "warning");
            return;
        }
        await saveRawCookieContent(content);
    });

    async function clearVaultAction() {
        if (!confirm("¿Deseas eliminar las cookies de la bóveda local?")) return;
        try {
            await apiPost("/api/vault-clear");
            showToast("Bóveda purgada", "info");
            updateVaultStatus();
        } catch {
            showToast("Error al vaciar bóveda", "error");
        }
    }

    dom.btnClearVault.addEventListener("click", (e) => {
        e.stopPropagation();
        clearVaultAction();
    });
    dom.btnModalClearVault.addEventListener("click", clearVaultAction);
}
