"""
Security-hardened local multithreaded HTTP/REST server for JOSFER PRO.
Enforces strict loopback origin checks, static path confinement (zero LFI),
and safe bounded JSON parsing.
"""

import os
import sys
import time
import json
import mimetypes
import threading
import webbrowser
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from typing import Optional

from picker import pick_folder, open_in_explorer, create_desktop_shortcut, export_clean_portable_zip
from storage import StorageManager
from vault import VaultManager
from categories import CategoryManager


_MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB safety limit
_ALLOWED_EXTERNAL_URLS = frozenset({"https://josfer.com", "https://josfer.com/"})
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https: http: data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


class AppServer(BaseHTTPRequestHandler):
    engine = None
    vault_mgr: Optional[VaultManager] = None
    category_mgr: Optional[CategoryManager] = None
    storage_mgr: Optional[StorageManager] = None
    app_dir = ""
    static_dir = ""
    img_dir = ""
    bound_port = 0
    _state_lock = threading.Lock()
    _export_lock = threading.Lock()
    has_connected = False
    last_heartbeat = time.time()
    shutdown_requested = False

    def log_message(self, format, *args):
        # Silence default stderr access logs
        pass

    @classmethod
    def touch_heartbeat(cls) -> None:
        with cls._state_lock:
            cls.has_connected = True
            cls.last_heartbeat = time.time()

    @classmethod
    def get_heartbeat_snapshot(cls):
        with cls._state_lock:
            return cls.has_connected, cls.last_heartbeat, cls.shutdown_requested

    def _is_allowed_origin(self) -> bool:
        """Block cross-site requests from external websites targeting 127.0.0.1."""
        allowed_hosts = {f"127.0.0.1:{self.bound_port}", f"localhost:{self.bound_port}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in allowed_hosts:
            return False

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            return False

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            allowed_origins = {f"http://127.0.0.1:{self.bound_port}", f"http://localhost:{self.bound_port}"}
            if origin not in allowed_origins:
                return False

        return True

    def _send_security_headers(self, include_csp: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if include_csp:
            self.send_header("Content-Security-Policy", _CSP_HEADER)

    def _send_json(self, data, code: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text: str, code: int = 200, content_type: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _resolve_safe_static_file(self, raw_path: str) -> Optional[str]:
        """Confine static file resolution strictly inside `app/` or `img/`."""
        decoded = urllib.parse.unquote(raw_path or "/")
        if "\x00" in decoded:
            return None
        if decoded in ("", "/"):
            decoded = "/index.html"

        rel = decoded.lstrip("/").replace("/", os.sep)
        if rel.startswith("img" + os.sep):
            base_root = self.img_dir
            sub_rel = rel[len("img" + os.sep):]
        else:
            base_root = self.static_dir
            sub_rel = rel

        candidate = os.path.realpath(os.path.join(base_root, sub_rel))
        try:
            if os.path.commonpath([base_root, candidate]) != base_root:
                return None
        except ValueError:
            return None

        return candidate if os.path.isfile(candidate) else None

    def do_OPTIONS(self):
        if not self._is_allowed_origin():
            self._send_text("403 Forbidden", 403)
            return
        self.send_response(204)
        self.send_header("Allow", "GET, POST, HEAD, OPTIONS")
        self._send_security_headers()
        self.end_headers()

    def do_HEAD(self):
        self.touch_heartbeat()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._send_security_headers(include_csp=True)
        self.end_headers()

    def do_GET(self):
        self.touch_heartbeat()
        if not self._is_allowed_origin():
            self._send_text("403 Forbidden", 403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/status":
            self._send_json(self.engine.get_state())
            return

        if path == "/api/vault-status":
            self._send_json(self.vault_mgr.get_status())
            return

        if path == "/api/settings":
            self._send_json(self.storage_mgr.get_settings())
            return

        if path == "/api/history":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_limit = qs.get("limit", ["80"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                limit = 80
            self._send_json({"items": self.storage_mgr.list_history(limit=limit)})
            return

        target_file = self._resolve_safe_static_file(path)
        if not target_file:
            self._send_text("404 Not Found", 404)
            return

        ctype, _ = mimetypes.guess_type(target_file)
        if not ctype:
            ctype = "application/octet-stream"
        elif ctype.startswith("text/") or "javascript" in ctype or ctype == "image/svg+xml":
            if "charset" not in ctype:
                ctype += "; charset=utf-8"

        try:
            with open(target_file, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers(include_csp=target_file.endswith(".html"))
            self.end_headers()
            self.wfile.write(content)
        except Exception as e:
            self._send_text(f"Error leyendo archivo: {e}", 500)

    def _read_json_body(self):
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except ValueError:
            return None, "Content-Length inválido."

        if content_length < 0 or content_length > _MAX_BODY_BYTES:
            return None, "Tamaño de solicitud fuera de límites permitidos."

        if content_length == 0:
            return {}, None

        post_data = self.rfile.read(content_length)
        try:
            payload = json.loads(post_data.decode("utf-8"))
            if not isinstance(payload, dict):
                return None, "El cuerpo JSON debe ser un objeto."
            return payload, None
        except Exception:
            return None, "JSON malformado."

    def do_POST(self):
        self.touch_heartbeat()
        if not self._is_allowed_origin():
            self._send_json({"success": False, "message": "Origen no autorizado."}, 403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/ping":
            self._send_json({"ok": True})
            return

        if path == "/api/shutdown":
            with AppServer._state_lock:
                AppServer.shutdown_requested = True
            self._send_json({"ok": True})
            return

        payload, parse_err = self._read_json_body()
        if parse_err is not None:
            self._send_json({"success": False, "message": parse_err}, 400)
            return

        if path == "/api/download":
            urls = payload.get("urls", [])
            if isinstance(urls, str):
                urls = [urls]
            elif not isinstance(urls, list):
                self._send_json({"success": False, "message": "Formato de enlaces inválido."}, 400)
                return

            dest = str(payload.get("destination", "")).strip()
            cat = str(payload.get("category", "")).strip()
            mode = "audio" if payload.get("mode") == "audio" else "video"
            quality = str(payload.get("quality", "best"))
            playlist = bool(payload.get("playlist", False))
            subtitles = bool(payload.get("subtitles", False))
            embed_metadata = bool(payload.get("embed_metadata", True))
            cookie_source = str(payload.get("cookie_source", "file"))

            if not urls:
                self._send_json({"success": False, "message": "No se recibieron enlaces."}, 400)
                return
            if not dest:
                self._send_json({"success": False, "message": "La ruta de destino es obligatoria."}, 400)
                return

            ok, msg = self.engine.start_download(
                urls, dest, cat, mode, quality, playlist, subtitles, embed_metadata, cookie_source
            )
            self._send_json({"success": ok, "message": msg}, 200 if ok else 409)
            return

        if path == "/api/cancel":
            self.engine.cancel()
            self._send_json({"success": True, "message": "Cancelación solicitada."})
            return

        if path == "/api/reset":
            self.engine.reset()
            self._send_json({"success": True, "message": "Motor reiniciado con éxito."})
            return

        if path == "/api/clear-logs":
            self.engine.clear_logs()
            self._send_json({"success": True, "message": "Terminal limpiado."})
            return

        if path == "/api/settings":
            updated = self.storage_mgr.update_settings(payload)
            self._send_json({"success": True, "settings": updated})
            return

        if path == "/api/history-clear":
            self.storage_mgr.clear_history()
            self._send_json({"success": True, "message": "Historial limpiado."})
            return

        if path == "/api/retry-failed":
            cookie_override = payload.get("cookie_source")
            ok, msg = self.engine.retry_failed(
                cookie_source_override=str(cookie_override) if cookie_override else None
            )
            self._send_json({"success": ok, "message": msg}, 200 if ok else 409)
            return

        if path == "/api/create-shortcut":
            ok, msg, shortcut_path = create_desktop_shortcut(self.app_dir)
            if ok:
                self.engine.add_log(msg, "success")
            self._send_json({"success": ok, "message": msg, "path": shortcut_path}, 200 if ok else 500)
            return

        if path == "/api/export-portable":
            if not AppServer._export_lock.acquire(blocking=False):
                self._send_json({"success": False, "message": "Ya se está generando la copia portable..."}, 409)
                return
            try:
                self.engine.add_log("Empaquetando copia portable limpia (sin cookies ni videos)...", "info")
                ok, msg, zip_path, size_mb = export_clean_portable_zip(self.app_dir)
                self.engine.add_log(msg, "success" if ok else "error")
                self._send_json(
                    {"success": ok, "message": msg, "path": zip_path, "size_mb": size_mb},
                    200 if ok else 500,
                )
            finally:
                AppServer._export_lock.release()
                self.touch_heartbeat()
            return

        if path == "/api/update-engine":
            ok, msg = self.engine.update_engine()
            self._send_json({"success": ok, "message": msg}, 200 if ok else 409)
            return

        if path == "/api/categories" or path == "/api/folder-info":
            self._send_json(self.category_mgr.inspect_folder(str(payload.get("destination", payload.get("path", "")))))
            return

        if path == "/api/create-category" or path == "/api/folder-create":
            base_dest = str(payload.get("destination", payload.get("path", "")))
            folder_name = str(payload.get("name", ""))
            ok, msg, cat = self.category_mgr.create_category(base_dest, folder_name)
            if ok:
                new_path = self.category_mgr.resolve_output_dir(base_dest, cat)
                folder_info = self.category_mgr.inspect_folder(new_path)
                self._send_json({"success": True, "message": msg, "category": cat, "folder": folder_info}, 200)
            else:
                self._send_json({"success": False, "message": msg, "category": ""}, 400)
            return

        if path == "/api/browse-folder":
            current_path = str(payload.get("current", "")).strip()
            current_path = self.category_mgr.resolve_path(current_path)
            if current_path == os.path.abspath(self.category_mgr.default_root):
                os.makedirs(current_path, exist_ok=True)
            selected_folder = pick_folder(initial_path=current_path)
            self.touch_heartbeat()
            if selected_folder:
                self._send_json({"path": selected_folder, "folder": self.category_mgr.inspect_folder(selected_folder)})
            else:
                self._send_json({"path": ""})
            return

        if path == "/api/open-folder":
            raw_path = str(payload.get("path", "")).strip()
            raw_cat = str(payload.get("category", "")).strip()
            target_path = self.category_mgr.resolve_output_dir(raw_path, raw_cat)
            os.makedirs(target_path, exist_ok=True)
            ok = open_in_explorer(target_path)
            self._send_json({"success": ok, "path": target_path})
            return

        if path == "/api/inspect-url":
            url = str(payload.get("url", "")).strip()
            cookie_source = str(payload.get("cookie_source", "file"))
            info = self.engine.inspect_url(url, cookie_source=cookie_source)
            self._send_json(info)
            return

        if path == "/api/vault-import":
            ok, msg = self.vault_mgr.import_from_picker()
            self.touch_heartbeat()
            if ok:
                self.engine.add_log(msg, "success")
            self._send_json({"success": ok, "message": msg})
            return

        if path == "/api/vault-paste":
            ok, msg = self.vault_mgr.save_pasted(str(payload.get("content", "")))
            if ok:
                self.engine.add_log(msg, "success")
            self._send_json({"success": ok, "message": msg}, 200 if ok else 400)
            return

        if path == "/api/vault-clear":
            ok, msg = self.vault_mgr.clear()
            if ok:
                self.engine.add_log("Bóveda de llaves purgada.", "warning")
            self._send_json({"success": ok, "message": msg})
            return

        if path == "/api/open-external":
            url = str(payload.get("url", "")).strip()
            if url not in _ALLOWED_EXTERNAL_URLS:
                self._send_json({"success": False, "message": "Enlace externo no permitido."}, 400)
                return
            try:
                if sys.platform == "win32":
                    os.startfile(url)
                else:
                    webbrowser.open(url, new=2)
                self._send_json({"success": True})
            except Exception as exc:
                self._send_json({"success": False, "message": str(exc)}, 500)
            return

        self._send_text("404 Not Found", 404)


def create_server(port: int, engine, app_dir: str) -> ThreadingHTTPServer:
    abs_app = os.path.realpath(app_dir)
    AppServer.engine = engine
    AppServer.vault_mgr = engine.vault_mgr
    AppServer.category_mgr = engine.category_mgr
    AppServer.storage_mgr = engine.storage
    AppServer.app_dir = abs_app
    AppServer.static_dir = os.path.realpath(os.path.join(abs_app, "app"))
    AppServer.img_dir = os.path.realpath(os.path.join(abs_app, "img"))
    AppServer.bound_port = port
    with AppServer._state_lock:
        AppServer.has_connected = False
        AppServer.last_heartbeat = time.time()
        AppServer.shutdown_requested = False

    server = ThreadingHTTPServer(("127.0.0.1", port), AppServer)
    server.daemon_threads = True
    return server
