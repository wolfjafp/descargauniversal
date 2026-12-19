// JOSFER PRO — Cookie & Authentication Vault Controller (Race-Safe & Accessible)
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

const MAX_COOKIE_DROP_BYTES = 1 * 1024 * 1024; // 1 MB safety cap for drag & drop
const ALLOWED_DROP_EXT_RE = /\.(?:txt|cookies)$/i;

let vaultSeq = 0;
let previousFocusEl = null;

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
    const mySeq = ++vaultSeq;
    try {
        const { ok, data } = await apiGet("/api/vault-status");
        if (!ok || mySeq !== vaultSeq) return;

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

function trapModalTab(modalEl, e) {
    if (e.key !== "Tab" || !modalEl.classList.contains("active")) return;
    const focusables = [...modalEl.querySelectorAll('button:not([disabled]), input:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
        .filter(el => el.offsetParent !== null);
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
    }
}

function openVaultModal() {
    previousFocusEl = document.activeElement;
    updateVaultStatus();
    dom.vaultModal.classList.add("active");
    dom.btnCloseVaultModal.focus();
}

export function closeVaultModal() {
    if (!dom.vaultModal.classList.contains("active")) return;
    dom.vaultModal.classList.remove("active");
    if (previousFocusEl && typeof previousFocusEl.focus === "function") {
        previousFocusEl.focus();
        previousFocusEl = null;
    }
}

async function saveRawCookieContent(content) {
    dom.btnSavePastedCookies.disabled = true;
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
    } finally {
        dom.btnSavePastedCookies.disabled = false;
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
        if (file.size > MAX_COOKIE_DROP_BYTES) {
            showToast("El archivo de cookies supera el límite permitido (1 MB)", "error");
            return;
        }
        if (file.name && !ALLOWED_DROP_EXT_RE.test(file.name) && file.type && !file.type.startsWith("text/")) {
            showToast("Solo se aceptan archivos de texto (.txt) con cookies Netscape", "warning");
            return;
        }
        try {
            const text = await file.text();
            await saveRawCookieContent(text);
        } catch {
            showToast("No se pudo leer el archivo soltado", "error");
        }
    });
}

function setupVaultEvents() {
    dom.vaultPill.addEventListener("click", (e) => {
        if (e.target.closest("button")) return;
        openVaultModal();
    });
    dom.btnImportVault.addEventListener("click", (e) => {
        e.stopPropagation();
        openVaultModal();
    });
    dom.btnCloseVaultModal.addEventListener("click", closeVaultModal);
    dom.vaultModal.addEventListener("click", (e) => {
        if (e.target === dom.vaultModal) closeVaultModal();
    });
    dom.vaultModal.addEventListener("keydown", (e) => trapModalTab(dom.vaultModal, e));

    dom.cookieSourceRadios.forEach(radio => {
        radio.addEventListener("change", (e) => {
            state.cookieSource = e.target.value;
            persistSettings({ cookie_source: state.cookieSource });
            updateVaultStatus();
            showToast(`Autenticación: ${SOURCE_LABELS[state.cookieSource] || state.cookieSource}`, "info");
        });
    });

    let isImporting = false;
    dom.btnModalImportFile.addEventListener("click", async () => {
        if (isImporting) return;
        isImporting = true;
        dom.btnModalImportFile.disabled = true;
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
        } finally {
            isImporting = false;
            dom.btnModalImportFile.disabled = false;
        }
    });

    dom.btnModalTogglePaste.addEventListener("click", () => {
        const isHidden = (getComputedStyle(dom.vaultPasteBox).display === "none");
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

    let isClearing = false;
    async function clearVaultAction() {
        if (isClearing) return;
        if (!confirm("¿Deseas eliminar las cookies de la bóveda local?")) return;
        isClearing = true;
        dom.btnModalClearVault.disabled = true;
        dom.btnClearVault.disabled = true;
        try {
            await apiPost("/api/vault-clear");
            showToast("Bóveda purgada", "info");
            updateVaultStatus();
        } catch {
            showToast("Error al vaciar bóveda", "error");
        } finally {
            isClearing = false;
            dom.btnModalClearVault.disabled = false;
            dom.btnClearVault.disabled = false;
        }
    }

    dom.btnClearVault.addEventListener("click", (e) => {
        e.stopPropagation();
        clearVaultAction();
    });
    dom.btnModalClearVault.addEventListener("click", clearVaultAction);
}
