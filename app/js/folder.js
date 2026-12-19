// JOSFER PRO — iOS Files / Finder Destination Navigator (Unlimited Nesting, Zero Confusion)
import { state } from "./state.js";
import { dom } from "./dom.js";
import { apiPost, persistSettings } from "./api.js";
import { showToast, escapeHtml } from "./toast.js";

export function initFolderManager() {
    navigateToFolder(state.destination || "Videos Grabados", false);
    setupFolderControls();
}

async function navigateToFolder(targetPath, shouldPersist = true) {
    try {
        const { ok, data } = await apiPost("/api/folder-info", { path: targetPath });
        if (ok && data.path) {
            renderFolderView(data, shouldPersist);
            return;
        }
    } catch {}
    // Fallback display if server unreachable
    dom.folderFullPath.textContent = targetPath || "Videos Grabados";
}

function renderFolderView(info, shouldPersist) {
    state.destination = info.path;
    state.folderName = info.name || "Carpeta";
    state.folderParent = info.parent || "";

    if (shouldPersist) {
        persistSettings({ destination: info.path, category: "_ROOT_" });
    }

    // 1. Update full path caption
    dom.folderFullPath.textContent = info.path;
    dom.folderFullPath.title = info.path;

    // 2. Update "Up" back button visibility
    const crumbs = Array.isArray(info.breadcrumbs) ? info.breadcrumbs : [];
    const canGoUp = Boolean(info.parent && crumbs.length > 1);
    dom.btnFolderUp.style.display = canGoUp ? "inline-flex" : "none";

    // 3. Render clickable iOS breadcrumbs
    dom.folderBreadcrumbs.innerHTML = crumbs.map((crumb, idx) => {
        const isLast = idx === crumbs.length - 1;
        const sep = idx > 0 ? `<span class="crumb-sep" aria-hidden="true">›</span>` : "";
        return `${sep}<button class="crumb-btn${isLast ? " current" : ""}" data-path="${escapeHtml(crumb.path)}" type="button" title="${escapeHtml(crumb.path)}">${idx === 0 ? "📁 " : ""}${escapeHtml(crumb.name)}</button>`;
    }).join("");

    dom.folderBreadcrumbs.querySelectorAll(".crumb-btn:not(.current)").forEach(btn => {
        btn.addEventListener("click", () => {
            closeNewFolderBox();
            navigateToFolder(btn.dataset.path, true);
        });
    });

    // 4. Update inline creator prompt with exact active folder name
    dom.subcatPrompt.textContent = `Nueva carpeta dentro de "${state.folderName}":`;

    // 5. Render subfolder chips (only when subfolders exist inside current folder)
    const subs = Array.isArray(info.subfolders) ? info.subfolders : [];
    if (subs.length > 0) {
        dom.subfoldersChips.innerHTML = subs.map(sf => `
            <button class="folder-chip" data-path="${escapeHtml(sf.path)}" title="Entrar a ${escapeHtml(sf.name)}" type="button">
                <span class="chip-icon">📁</span>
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
}

async function createAndEnterFolder() {
    const name = dom.txtNewCat.value.trim();
    if (!name) {
        showToast("Escribe un nombre para la carpeta nueva", "warning");
        dom.txtNewCat.focus();
        return;
    }

    dom.btnConfirmCat.disabled = true;
    try {
        const { data } = await apiPost("/api/folder-create", {
            path: state.destination,
            name
        });
        if (data.success && data.folder) {
            closeNewFolderBox();
            renderFolderView(data.folder, true);
            showToast(`Carpeta "${data.category}" creada y seleccionada`, "success");
        } else {
            showToast(data.message || "No se pudo crear la carpeta", "error");
        }
    } catch {
        showToast("Error de conexión al crear la carpeta", "error");
    } finally {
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
