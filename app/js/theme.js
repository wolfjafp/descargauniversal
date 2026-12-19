// JOSFER PRO — Apple Theme System (Auto / Light / Dark, SQLite-Persisted)
import { state } from "./state.js";
import { dom } from "./dom.js";
import { persistSettings } from "./api.js";
import { showToast } from "./toast.js";

export function initTheme() {
    applyTheme();

    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
        if (state.themeMode === "auto") {
            applyTheme();
        }
    });

    dom.btnThemeToggle.addEventListener("click", () => {
        if (state.themeMode === "auto") state.themeMode = "light";
        else if (state.themeMode === "light") state.themeMode = "dark";
        else state.themeMode = "auto";

        persistSettings({ theme_mode: state.themeMode });
        applyTheme();
        showToast(`Tema configurado en: ${dom.themeLabel.textContent}`, "info");
    });
}

function applyTheme() {
    let resolvedTheme = state.themeMode;
    if (state.themeMode === "auto") {
        const isSystemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
        resolvedTheme = isSystemDark ? "dark" : "light";
        dom.themeIcon.textContent = "⚙️";
        dom.themeLabel.textContent = `Auto (${isSystemDark ? "Oscuro" : "Claro"})`;
    } else if (state.themeMode === "light") {
        dom.themeIcon.textContent = "☀️";
        dom.themeLabel.textContent = "Claro";
    } else {
        dom.themeIcon.textContent = "🌙";
        dom.themeLabel.textContent = "Oscuro";
    }

    document.documentElement.setAttribute("data-theme", resolvedTheme);
}
