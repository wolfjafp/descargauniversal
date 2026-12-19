"""
Security-hardened local multithreaded HTTP/REST server for JOSFER PRO.
Enforces:
- Exclusive loopback bind (SO_EXCLUSIVEADDRUSE on Windows, zero port-hijack race)
- Per-launch 256-bit cryptographic session token (`X-Josfer-Token` + `HttpOnly; SameSite=Strict` bootstrap cookie)
- Fail-closed Host / Origin / Sec-Fetch-Site / Content-Type validation
- Strict CSP without `'unsafe-inline'`, SVG sandboxing, zero LFI & zero UNC/NTLMv2 leaks
- Bounded socket timeouts, connection concurrency cap, and dialog/action locks
"""

import os
import sys
import hmac
import time
import json
import socket
import secrets
import mimetypes
import threading
import webbrowser
import urllib.parse
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from typing import Optional

from picker import pick_folder, open_in_explorer, create_desktop_shortcut, export_clean_portable_zip
from storage import StorageManager
from vault import VaultManager
from categories import CategoryManager


_MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB safety limit
_MAX_CONCURRENT_REQUESTS = 32
_ALLOWED_EXTERNAL_URLS = frozenset({"https://josfer.com", "https://josfer.com/"})
_SESSION_COOKIE_NAME = "josfer_auth"
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' https: http:; "
    "connect-src 'self'; "
    "form-action 'none'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)
_SVG_CSP_HEADER = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Loopback server with Windows SO_EXCLUSIVEADDRUSE and bounded worker concurrency."""

    allow_reuse_address = False
    request_queue_size = _MAX_CONCURRENT_REQUESTS
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass):
        self._conn_sem = threading.Semaphore(_MAX_CONCURRENT_REQUESTS)
        self.session_token = secrets.token_urlsafe(32)
        self.bound_port = 0
        super().__init__(server_address, RequestHandlerClass)
        self.bound_port = self.server_address[1]

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request_thread(self, request, client_address):
        if not self._conn_sem.acquire(timeout=5.0):
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


class AppServer(BaseHTTPRequestHandler):
    timeout = 15.0  # Anti-Slowloris socket read timeout
    engine = None
    vault_mgr: Optional[VaultManager] = None
    category_mgr: Optional[CategoryManager] = None
    storage_mgr: Optional[StorageManager] = None
    app_dir = ""
    static_dir = ""
    img_dir = ""
    bound_port = 0
    session_token = ""
    _state_lock = threading.Lock()
    _export_lock = threading.Lock()
    _dialog_lock = threading.Lock()
    _shortcut_lock = threading.Lock()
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

    def _is_allowed_origin(self, require_same_origin_post: bool = False) -> bool:
        """Fail-closed loopback origin, Host, and Sec-Fetch-Site validation."""
        allowed_hosts = {f"127.0.0.1:{self.bound_port}", f"localhost:{self.bound_port}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in allowed_hosts:
            return False

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False

        origin = (self.headers.get("Origin") or "").strip().lower()
        allowed_origins = {f"http://127.0.0.1:{self.bound_port}", f"http://localhost:{self.bound_port}"}
        if origin and origin not in allowed_origins:
            return False

        if require_same_origin_post and sec_fetch_site and sec_fetch_site != "same-origin":
            return False

        return True

    def _has_valid_session_cookie(self) -> bool:
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie or not self.session_token:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(_SESSION_COOKIE_NAME)
        if not morsel or not morsel.value:
            return False
        return hmac.compare_digest(morsel.value, self.session_token)

    def _has_valid_api_token(self) -> bool:
        provided = (self.headers.get("X-Josfer-Token") or "").strip()
        if not provided or not self.session_token:
            return False
        return hmac.compare_digest(provided, self.session_token)

    def _send_security_headers(self, csp_value: str = "") -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp_value:
            self.send_header("Content-Security-Policy", csp_value)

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
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _resolve_safe_static_file(self, raw_path: str) -> Optional[str]:
        """Confine static file resolution strictly inside `app/` or `img/` (zero LFI & zero UNC SMB leak)."""
        decoded = urllib.parse.unquote(raw_path or "/")
        if "\x00" in decoded or "\\" in decoded or ":" in decoded:
            return None
        if decoded in ("", "/"):
            decoded = "/index.html"

        parts = [p for p in decoded.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            return None

        if parts[0] == "img":
            if len(parts) < 2:
                return None
            base_root = self.img_dir
            sub_rel = os.path.join(*parts[1:])
        else:
            base_root = self.static_dir
            sub_rel = os.path.join(*parts)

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
        if not self._is_allowed_origin() or not self._has_valid_session_cookie():
            self._send_text("403 Forbidden", 403)
            return
        self.touch_heartbeat()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._send_security_headers(csp_value=_CSP_HEADER)
        self.end_headers()

    def do_GET(self):
        if not self._is_allowed_origin():
            self._send_text("403 Forbidden", 403)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # Session bootstrap: /?t=<session_token> -> HttpOnly SameSite=Strict cookie + 302 to /
        if path in ("", "/"):
            qs = urllib.parse.parse_qs(parsed.query)
            boot_t = (qs.get("t") or [""])[0]
            if boot_t:
                if not hmac.compare_digest(boot_t, self.session_token):
                    self._send_text("403 Forbidden", 403)
                    return
                self.touch_heartbeat()
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"{_SESSION_COOKIE_NAME}={self.session_token}; Path=/; HttpOnly; SameSite=Strict",
                )
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.end_headers()
                return

        if path.startswith("/api/"):
            if not self._has_valid_api_token():
                self._send_json({"success": False, "message": "Sesión no autorizada."}, 403)
                return
            self.touch_heartbeat()

            if path == "/api/status":
                self._send_json(self.engine.get_state())
                return

            if path == "/api/vault-status":
                self._send_json(self.vault_mgr.get_status())
                return

            if path == "/api/settings":
                self._send_json(self.storage_mgr.get_settings())
                return

            if path == "/api/transcript-status":
                self._send_json(self.engine.get_transcript_status())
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

            self._send_text("404 Not Found", 404)
            return

        # Protected static UI shell: require session cookie so unauthorized local processes cannot scrape token
        if not self._has_valid_session_cookie():
            self._send_text("403 Forbidden", 403)
            return

        self.touch_heartbeat()
        target_file = self._resolve_safe_static_file(path)
        if not target_file:
            self._send_text("404 Not Found", 404)
            return

        low_file = target_file.lower()
        ctype, _ = mimetypes.guess_type(target_file)
        if not ctype:
            ctype = "application/octet-stream"
        elif ctype.startswith("text/") or "javascript" in ctype or ctype == "image/svg+xml":
            if "charset" not in ctype:
                ctype += "; charset=utf-8"

        try:
            with open(target_file, "rb") as f:
                content = f.read()

            csp_value = ""
            cache_hdr = "no-cache"
            if low_file.endswith(".html"):
                html_text = content.decode("utf-8", errors="replace")
                token_meta = f'<meta name="josfer-token" content="{self.session_token}">'
                if '<meta charset="UTF-8">' in html_text:
                    html_text = html_text.replace('<meta charset="UTF-8">', f'<meta charset="UTF-8">\n    {token_meta}', 1)
                else:
                    html_text = html_text.replace("<head>", f"<head>\n    {token_meta}", 1)
                content = html_text.encode("utf-8")
                csp_value = _CSP_HEADER
                cache_hdr = "no-store, no-cache, must-revalidate"
            elif low_file.endswith(".svg"):
                csp_value = _SVG_CSP_HEADER

            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", cache_hdr)
            self._send_security_headers(csp_value=csp_value)
            self.end_headers()
            self.wfile.write(content)
        except Exception:
            self._send_text("Error interno leyendo recurso.", 500)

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

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            if content_length <= 65536:
                try:
                    self.rfile.read(content_length)
                except Exception:
                    pass
            return None, "Content-Type debe ser application/json."

        post_data = self.rfile.read(content_length)
        try:
            payload = json.loads(post_data.decode("utf-8"))
            if not isinstance(payload, dict):
                return None, "El cuerpo JSON debe ser un objeto."
            return payload, None
        except Exception:
            return None, "JSON malformado."

    def do_POST(self):
        if not self._is_allowed_origin(require_same_origin_post=True) or not self._has_valid_api_token():
            self._send_json({"success": False, "message": "Origen o sesión no autorizados."}, 403)
            return

        self.touch_heartbeat()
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
            raw_mode = str(payload.get("mode", "video")).strip().lower()
            mode = raw_mode if raw_mode in ("video", "audio", "transcript") else "video"
            quality = str(payload.get("quality", "best"))
            playlist = bool(payload.get("playlist", False))
            subtitles = bool(payload.get("subtitles", False))
            embed_metadata = bool(payload.get("embed_metadata", True))
            cookie_source = str(payload.get("cookie_source", "file"))
            transcript_lang = str(payload.get("transcript_lang", "auto"))
            transcript_timestamps = bool(payload.get("transcript_timestamps", False))

            if not urls:
                self._send_json({"success": False, "message": "No se recibieron enlaces."}, 400)
                return
            if not dest:
                self._send_json({"success": False, "message": "La ruta de destino es obligatoria."}, 400)
                return

            ok, msg = self.engine.start_download(
                urls,
                dest,
                cat,
                mode,
                quality,
                playlist,
                subtitles,
                embed_metadata,
                cookie_source,
                transcript_lang=transcript_lang,
                transcript_timestamps=transcript_timestamps,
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
            if not AppServer._shortcut_lock.acquire(blocking=False):
                self._send_json({"success": False, "message": "Ya se está creando el acceso directo..."}, 409)
                return
            try:
                ok, msg, shortcut_path = create_desktop_shortcut(self.app_dir)
                if ok:
                    self.engine.add_log(msg, "success")
                self._send_json({"success": ok, "message": msg, "path": shortcut_path}, 200 if ok else 500)
            finally:
                AppServer._shortcut_lock.release()
            return

        if path == "/api/export-portable":
            if self.engine.is_updating:
                self._send_json({"success": False, "message": "Espera a que finalice la actualización de yt-dlp."}, 409)
                return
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

        if path == "/api/transcript-purge":
            ok, msg = self.engine.purge_transcript_engine()
            self._send_json(
                {"success": ok, "message": msg, "status": self.engine.get_transcript_status()},
                200 if ok else 409,
            )
            return

        if path == "/api/read-transcript":
            raw_path = str(payload.get("path", "")).strip()
            safe_path = self.engine.is_allowed_transcript(raw_path)
            if not safe_path:
                self._send_json({"success": False, "message": "Archivo no autorizado o no disponible."}, 403)
                return
            try:
                if os.path.getsize(safe_path) > _MAX_BODY_BYTES:
                    self._send_json({"success": False, "message": "El archivo .txt supera el límite de copia rápida (5 MB)."}, 413)
                    return
                with open(safe_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                self._send_json({"success": True, "name": os.path.basename(safe_path), "content": content})
            except Exception:
                self._send_json({"success": False, "message": "No se pudo leer el archivo de transcripción."}, 500)
            return

        if path == "/api/open-transcript":
            raw_path = str(payload.get("path", "")).strip()
            safe_path = self.engine.is_allowed_transcript(raw_path)
            if not safe_path:
                self._send_json({"success": False, "message": "Archivo no autorizado o no disponible."}, 403)
                return
            try:
                if sys.platform == "win32":
                    os.startfile(safe_path)
                else:
                    webbrowser.open(f"file://{safe_path}")
                self._send_json({"success": True, "name": os.path.basename(safe_path)})
            except Exception:
                self._send_json({"success": False, "message": "No se pudo abrir el archivo de transcripción."}, 500)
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
            if not AppServer._dialog_lock.acquire(blocking=False):
                self._send_json({"success": False, "message": "Ya hay una ventana de selección abierta."}, 409)
                return
            try:
                current_path = str(payload.get("current", "")).strip()
                current_path = self.category_mgr.resolve_path(current_path)
                if current_path == os.path.abspath(self.category_mgr.default_root):
                    os.makedirs(current_path, exist_ok=True)
                selected_folder = pick_folder(initial_path=current_path)
                self.touch_heartbeat()
                if selected_folder:
                    safe_sel = self.category_mgr.resolve_path(selected_folder)
                    self._send_json({"path": safe_sel, "folder": self.category_mgr.inspect_folder(safe_sel)})
                else:
                    self._send_json({"path": ""})
            finally:
                AppServer._dialog_lock.release()
            return

        if path == "/api/open-folder":
            raw_path = str(payload.get("path", "")).strip()
            raw_cat = str(payload.get("category", "")).strip()
            target_path = self.category_mgr.resolve_output_dir(raw_path, raw_cat)
            try:
                if os.path.abspath(target_path) == os.path.abspath(self.category_mgr.default_root):
                    os.makedirs(target_path, exist_ok=True)
            except OSError:
                self._send_json({"success": False, "message": "No se pudo preparar la carpeta destino."}, 400)
                return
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
            if not AppServer._dialog_lock.acquire(blocking=False):
                self._send_json({"success": False, "message": "Ya hay una ventana de selección abierta."}, 409)
                return
            try:
                ok, msg = self.vault_mgr.import_from_picker()
                self.touch_heartbeat()
                if ok:
                    self.engine.add_log(msg, "success")
                self._send_json({"success": ok, "message": msg})
            finally:
                AppServer._dialog_lock.release()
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
            except Exception:
                self._send_json({"success": False, "message": "No se pudo abrir el enlace externo."}, 500)
            return

        self._send_text("404 Not Found", 404)


def create_server(port: int, engine, app_dir: str) -> _ExclusiveThreadingHTTPServer:
    abs_app = os.path.realpath(app_dir)
    server = _ExclusiveThreadingHTTPServer(("127.0.0.1", port), AppServer)

    AppServer.engine = engine
    AppServer.vault_mgr = engine.vault_mgr
    AppServer.category_mgr = engine.category_mgr
    AppServer.storage_mgr = engine.storage
    AppServer.app_dir = abs_app
    AppServer.static_dir = os.path.realpath(os.path.join(abs_app, "app"))
    AppServer.img_dir = os.path.realpath(os.path.join(abs_app, "img"))
    AppServer.bound_port = server.bound_port
    AppServer.session_token = server.session_token
    with AppServer._state_lock:
        AppServer.has_connected = False
        AppServer.last_heartbeat = time.time()
        AppServer.shutdown_requested = False

    return server
