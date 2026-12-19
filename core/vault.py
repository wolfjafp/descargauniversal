import os
import time
import uuid
import shutil
import threading
from contextlib import contextmanager
from typing import Dict, Any, Tuple
from picker import pick_file


_VALID_SOURCES = ("file", "firefox", "edge", "chrome", "none")
_MAX_COOKIE_FILE_BYTES = 5 * 1024 * 1024  # 5 MB hard cap


class VaultManager:
    """
    Manages local authentication cookies safely.

    CRITICAL DESIGN INVARIANT:
    yt-dlp writes its updated/mutated cookie jar back into the file passed to `--cookies`.
    To keep the user's master `vault/cookies.txt` pristine across multi-URL batches
    (especially Zoom / Cloudflare sessions), `prepare_cookie_args` ALWAYS supplies an
    ephemeral per-invocation copy inside `_temp/` and removes it upon exit.
    """

    def __init__(self, app_dir: str):
        self.app_dir = app_dir
        self.vault_dir = os.path.join(app_dir, "vault")
        self.vault_file = os.path.join(self.vault_dir, "cookies.txt")
        self._lock = threading.RLock()
        os.makedirs(self.vault_dir, exist_ok=True)

    def _write_vault_atomic(self, content: str) -> None:
        tmp_path = os.path.join(self.vault_dir, f"cookies_{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as df:
                df.write(content.strip() + "\n")
            os.replace(tmp_path, self.vault_file)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def _analyze_cookie_file(self) -> Dict[str, Any]:
        """Inspect Netscape cookie file metadata without ever returning secret values or OS paths."""
        info: Dict[str, Any] = {
            "has_vault": False,
            "size_bytes": 0,
            "cookie_count": 0,
            "active_count": 0,
            "expired_count": 0,
            "domains": [],
            "has_zoom": False,
            "zoom_expired": False,
        }
        with self._lock:
            if not os.path.isfile(self.vault_file):
                return info

            size_bytes = os.path.getsize(self.vault_file)
            if size_bytes <= 0:
                return info

            info["has_vault"] = True
            info["size_bytes"] = size_bytes

            now = int(time.time())
            domains_set = set()
            zoom_total = 0
            zoom_active = 0

            try:
                with open(self.vault_file, "r", encoding="utf-8", errors="replace") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line or line.startswith("#"):
                            if line.startswith("#HttpOnly_"):
                                line = line[len("#HttpOnly_"):]
                            else:
                                continue
                        parts = line.split("\t")
                        if len(parts) < 7:
                            continue
                        domain = parts[0].lstrip(".").lower()
                        try:
                            expiry = int(parts[4])
                        except ValueError:
                            expiry = 0

                        info["cookie_count"] += 1
                        is_expired = expiry > 0 and expiry < now
                        if is_expired:
                            info["expired_count"] += 1
                        else:
                            info["active_count"] += 1

                        if domain:
                            domains_set.add(domain)
                            if domain == "zoom.us" or domain.endswith(".zoom.us") or domain.endswith(".zoom.com"):
                                zoom_total += 1
                                if not is_expired:
                                    zoom_active += 1
            except Exception:
                pass

        info["domains"] = sorted(domains_set)[:8]
        info["has_zoom"] = zoom_total > 0
        info["zoom_expired"] = zoom_total > 0 and zoom_active == 0
        return info

    def get_status(self) -> Dict[str, Any]:
        return self._analyze_cookie_file()

    def _validate_netscape_content(self, content: str) -> Tuple[bool, str]:
        clean = (content or "").strip()
        if not clean:
            return False, "El contenido de cookies está vacío."
        if clean.startswith("{") or clean.startswith("["):
            return False, "Formato JSON detectado. Exporta en formato Netscape (.txt) con 'Get cookies.txt LOCALLY'."

        valid_rows = 0
        for raw_line in clean.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            if len(line.split("\t")) >= 7:
                valid_rows += 1

        if valid_rows == 0:
            return False, "No se detectaron filas de cookies válidas en formato Netscape (separadas por tabulación)."

        return True, f"{valid_rows} cookie(s) válidas detectadas."

    def import_from_picker(self) -> Tuple[bool, str]:
        picked_file = pick_file(title="Importar archivo de cookies (.txt)", initial_path=self.app_dir)
        if not picked_file or not os.path.isfile(picked_file):
            return False, "Selección cancelada."
        try:
            if os.path.getsize(picked_file) > _MAX_COOKIE_FILE_BYTES:
                return False, "El archivo de cookies supera el límite permitido (5 MB)."
            with open(picked_file, "r", encoding="utf-8", errors="replace") as sf:
                content = sf.read(_MAX_COOKIE_FILE_BYTES + 1)
            ok, validation_msg = self._validate_netscape_content(content)
            if not ok:
                return False, validation_msg
            with self._lock:
                self._write_vault_atomic(content)
            return True, f"Llaves importadas a la bóveda ({validation_msg})."
        except Exception as e:
            return False, f"Error importando archivo: {e}"

    def save_pasted(self, content: str) -> Tuple[bool, str]:
        if len((content or "").encode("utf-8", errors="ignore")) > _MAX_COOKIE_FILE_BYTES:
            return False, "El contenido de cookies supera el límite permitido (5 MB)."
        ok, validation_msg = self._validate_netscape_content(content)
        if not ok:
            return False, validation_msg
        try:
            with self._lock:
                self._write_vault_atomic(content)
            return True, f"Cookies guardadas en la bóveda ({validation_msg})."
        except Exception as e:
            return False, f"Error guardando cookies: {e}"

    def clear(self) -> Tuple[bool, str]:
        with self._lock:
            if os.path.exists(self.vault_file):
                try:
                    os.remove(self.vault_file)
                    return True, "Bóveda purgada correctamente."
                except Exception as e:
                    return False, f"Error al purgar bóveda: {e}"
            return True, "Bóveda ya estaba vacía."

    @staticmethod
    def normalize_source(cookie_source: str) -> str:
        src = (cookie_source or "file").strip().lower()
        return src if src in _VALID_SOURCES else "file"

    @contextmanager
    def prepare_cookie_args(self, cookie_source: str = "file", temp_dir: str = ""):
        """
        Context manager yielding yt-dlp CLI arguments for authentication.
        When using a cookie file, yields an isolated ephemeral copy so yt-dlp
        cannot overwrite or corrupt the master `vault/cookies.txt`.
        """
        src = self.normalize_source(cookie_source)
        ephemeral_path = None

        try:
            if src == "none":
                yield []
                return

            if src in ("firefox", "edge", "chrome"):
                yield ["--cookies-from-browser", src]
                return

            # src == "file"
            with self._lock:
                has_cookies = os.path.isfile(self.vault_file) and os.path.getsize(self.vault_file) > 0
                if has_cookies:
                    target_dir = temp_dir if temp_dir else os.path.join(self.app_dir, "_temp")
                    os.makedirs(target_dir, exist_ok=True)
                    ephemeral_path = os.path.join(target_dir, f"cookies_{uuid.uuid4().hex[:10]}.txt")
                    shutil.copyfile(self.vault_file, ephemeral_path)
            if ephemeral_path:
                yield ["--cookies", ephemeral_path]
                return

            yield []
        finally:
            if ephemeral_path and os.path.exists(ephemeral_path):
                try:
                    os.remove(ephemeral_path)
                except Exception:
                    pass
