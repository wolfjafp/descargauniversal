// JOSFER PRO — iOS Files / Finder Destination Navigator (Unlimited Nesting, Race-Safe)
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiPost, persistSettings } from "./api.js";
import { showToast, escapeHtml } from "./toast.js";

let navSeq = 0;
let isCreatingFolder = false;

export function initFolderManager() {
    setupFolderControls();
    return navigateToFolder(state.destination || "Videos Grabados", false);
}

async function navigateToFolder(targetPath, shouldPersist = true) {
    const mySeq = ++navSeq;
    try {
        const { ok, data } = await apiPost("/api/folder-info", { path: targetPath });
        if (mySeq !== navSeq) return;
        if (ok && data.path) {
            renderFolderView(data, shouldPersist);
            return;
        }
    } catch {}
    if (mySeq === navSeq) {
        dom.folderFullPath.textContent = targetPath || "Videos Grabados";
    }
}

function renderFolderView(info, shouldPersist) {
    state.destination = info.path;
    state.folderName = info.name || "Carpeta";
    state.folderParent = info.parent || "";

    if (shouldPersist) {
        persistSettings({ destination: info.path, category: "_ROOT_" });
    }

    dom.folderFullPath.textContent = info.path;
    dom.folderFullPath.title = info.path;

    const crumbs = Array.isArray(info.breadcrumbs) ? info.breadcrumbs : [];
    const canGoUp = Boolean(info.parent && crumbs.length > 1);
    dom.btnFolderUp.style.display = canGoUp ? "inline-flex" : "none";

    dom.folderBreadcrumbs.innerHTML = crumbs.map((crumb, idx) => {
        const isLast = idx === crumbs.length - 1;
        const sep = idx > 0 ? `<span class="crumb-sep" aria-hidden="true">›</span>` : "";
        const prefix = idx === 0 ? "📁 " : "";
        if (isLast) {
            return `${sep}<span class="crumb-btn current" aria-current="location" title="${escapeHtml(crumb.path)}">${prefix}${escapeHtml(crumb.name)}</span>`;
        }
        return `${sep}<button class="crumb-btn" data-path="${escapeHtml(crumb.path)}" type="button" title="${escapeHtml(crumb.path)}">${prefix}${escapeHtml(crumb.name)}</button>`;
    }).join("");

    dom.folderBreadcrumbs.querySelectorAll("button.crumb-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            closeNewFolderBox();
            navigateToFolder(btn.dataset.path, true);
        });
    });

    dom.subcatPrompt.textContent = `Nueva carpeta dentro de "${state.folderName}":`;

    const subs = Array.isArray(info.subfolders) ? info.subfolders : [];
    if (subs.length > 0) {
        dom.subfoldersChips.innerHTML = subs.map(sf => `
            <button class="folder-chip" data-path="${escapeHtml(sf.path)}" title="Entrar a ${escapeHtml(sf.name)}" type="button">
                <span class="chip-icon" aria-hidden="true">📁</span>
                <span class="chip-label">${escapeHtml(sf.name)}</span>
            </button>
        `).join("");

        dom.subfoldersChips.querySelectorAll(".folder-chip").forEach(chip => {
            chip.addEventListener("click", () => {
                closeNewFolderBox();
                navigateToFolder(chip.dataset.path, true);
            });
        });
        dom.subfoldersStrip.style.display = "flex";
    } else {
        dom.subfoldersStrip.style.display = "none";
        dom.subfoldersChips.innerHTML = "";
    }
}

export function closeNewFolderBox() {
    dom.subcatBox.classList.remove("active");
    dom.txtNewCat.value = "";
    if (dom.btnNewFolder) {
        dom.btnNewFolder.setAttribute("aria-expanded", "false");
    }
}

async function createAndEnterFolder() {
    if (isCreatingFolder) return;
    const name = dom.txtNewCat.value.trim();
    if (!name) {
        showToast("Escribe un nombre para la carpeta nueva", "warning");
        dom.txtNewCat.focus();
        return;
    }

    isCreatingFolder = true;
    dom.btnConfirmCat.disabled = true;
    try {
        const { data } = await apiPost("/api/folder-create", {
            path: state.destination,
            name
        });
        if (data.success && data.folder) {
            navSeq++;
            closeNewFolderBox();
            renderFolderView(data.folder, true);
            showToast(`Carpeta "${data.category}" creada y seleccionada`, "success");
        } else {
            showToast(data.message || "No se pudo crear la carpeta", "error");
        }
    } catch {
        showToast("Error de conexión al crear la carpeta", "error");
    } finally {
        isCreatingFolder = false;
        dom.btnConfirmCat.disabled = false;
    }
}

function setupFolderControls() {
    dom.btnFolderUp.addEventListener("click", () => {
        if (state.folderParent) {
            closeNewFolderBox();
            navigateToFolder(state.folderParent, true);
        }
    });

    dom.btnNewFolder.addEventListener("click", () => {
        const isOpen = dom.subcatBox.classList.toggle("active");
        dom.btnNewFolder.setAttribute("aria-expanded", isOpen ? "true" : "false");
        if (isOpen) {
            dom.subcatPrompt.textContent = `Nueva carpeta dentro de "${state.folderName}":`;
            dom.txtNewCat.focus();
        }
    });

    dom.btnCancelCat.addEventListener("click", closeNewFolderBox);
    dom.btnConfirmCat.addEventListener("click", createAndEnterFolder);

    dom.txtNewCat.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            e.preventDefault();
            createAndEnterFolder();
        } else if (e.key === "Escape") {
            closeNewFolderBox();
        }
    });

    let isBrowsing = false;
    dom.btnBrowseFolder.addEventListener("click", async () => {
        if (isBrowsing) return;
        isBrowsing = true;
        dom.btnBrowseFolder.disabled = true;

        try {
            const { data } = await apiPost("/api/browse-folder", { current: state.destination });
            if (data.folder && data.folder.path) {
                navSeq++;
                closeNewFolderBox();
                renderFolderView(data.folder, true);
                showToast(`Guardando en "${data.folder.name}"`, "success");
            } else if (data.path) {
                closeNewFolderBox();
                await navigateToFolder(data.path, true);
                showToast("Carpeta actualizada", "success");
            }
        } catch {
            showToast("No se pudo abrir el selector de carpetas", "error");
        } finally {
            isBrowsing = false;
            dom.btnBrowseFolder.disabled = false;
        }
    });

    let isOpening = false;
    dom.btnOpenFolder.addEventListener("click", async () => {
        if (isOpening) return;
        isOpening = true;
        dom.btnOpenFolder.disabled = true;

        try {
            const { data } = await apiPost("/api/open-folder", { path: state.destination });
            if (data.success) {
                showToast("Carpeta abierta en Windows", "info");
            } else {
                showToast("No se pudo abrir la carpeta", "error");
            }
        } catch {
            showToast("Error comunicando con el sistema", "error");
        } finally {
            setTimeout(() => {
                isOpening = false;
                dom.btnOpenFolder.disabled = false;
            }, 600);
        }
    });
}
