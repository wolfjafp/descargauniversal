// JOSFER PRO — Toast Notifications & HTML Sanitization
import { dom } from "./dom.js";

let toastTimer = null;

export function showToast(msg, type = "info") {
    if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
    }

    dom.toast.className = `toast-capsule ${type}`;
    dom.toastMsg.textContent = msg;

    if (type === "success") dom.toastIcon.textContent = "✓";
    else if (type === "error") dom.toastIcon.textContent = "✕";
    else if (type === "warning") dom.toastIcon.textContent = "!";
    else dom.toastIcon.textContent = "ℹ";

    dom.toast.classList.add("show");
    toastTimer = setTimeout(() => {
        dom.toast.classList.remove("show");
        toastTimer = null;
    }, 3200);
}

export function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}
