"""
DownloadEngine — Thread-safe yt-dlp / FFmpeg orchestrator with Zoom batch reliability,
read-only ephemeral cookie isolation, live per-item queue telemetry, automatic transient
retries, 1-click failed-item retry, and persistent SQLite history.
"""

import os
import sys
import json
import time
import uuid
import shutil
import threading
import subprocess
from typing import Dict, Any, List, Optional, Tuple

from categories import CategoryManager
from resolvers import resolve_stream_url, expand_single_url, discover_embedded_stream
from storage import StorageManager
from url_parser import (
    DownloadItem,
    parse_input_urls,
    build_output_template,
    diagnose_ytdlp_error,
    next_sequence_number,
)
from vault import VaultManager


_TRANSIENT_TOKENS = (
    "http error 429",
    "too many requests",
    "http error 502",
    "http error 503",
    "http error 504",
    "timed out",
    "connection reset",
    "remotedisconnected",
    "incomplete read",
)

_ANTIBOT_TOKENS = (
    "http error 403",
    "403: forbidden",
    "cloudflare",
    "impersonate",
    "just a moment",
)

_UNSUPPORTED_TOKENS = (
    "unsupported url",
    "no video formats found",
    "unable to extract",
)

_POSTPROC_TOKENS = (
    "postprocessing:",
    "error opening output files",
    "embedthumbnail",
    "could not embed thumbnail",
    "thumbnail",
)


class DownloadEngine:
    def __init__(self, base_dir: str):
        self.app_dir = os.path.abspath(base_dir)
        self.motor_dir = os.path.join(self.app_dir, "motor")
        self.ytdlp_bin = os.path.join(self.motor_dir, "yt-dlp.exe")
        self.ffmpeg_bin = os.path.join(self.motor_dir, "ffmpeg.exe")
        self.qjs_bin = os.path.join(self.motor_dir, "qjs.exe")
        self.temp_dir = os.path.join(self.app_dir, "_temp")
        self.vault_mgr = VaultManager(self.app_dir)
        self.category_mgr = CategoryManager(self.app_dir)
        self.storage = StorageManager(self.app_dir)

        os.makedirs(self.temp_dir, exist_ok=True)
        self._cleanup_stale_temp()

        self.lock = threading.RLock()
        self.current_process: Optional[subprocess.Popen] = None
        self.is_cancelled = False
        self.is_updating = False
        self._log_seq = 0

        # Preserved snapshot for 1-click retry of failed items (with passcodes intact)
        self._last_failed_items: List[DownloadItem] = []
        self._last_job_opts: Dict[str, Any] = {}

        self.state: Dict[str, Any] = {
            "status": "idle",       # idle, downloading, processing, completed, cancelled, error
            "progress": 0.0,
            "speed": "--",
            "eta": "--",
            "size": "--",
            "title": "",
            "current_index": 0,
            "total_items": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "error": "",
            "engine_version": "",
            "ffmpeg_ok": os.path.isfile(self.ffmpeg_bin),
            "is_updating": False,
            "has_failed_retry": False,
            "items": [],
            "log_seq": 0,
            "logs": [],
        }

        threading.Thread(target=self._refresh_engine_version, daemon=True).start()

    def _refresh_engine_version(self) -> None:
        if not os.path.isfile(self.ytdlp_bin):
            return
        ver_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"ver_{uuid.uuid4().hex[:6]}")
        try:
            creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.run(
                [self.ytdlp_bin, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._ytdlp_env(ver_tmp),
                creationflags=creation_flags,
                timeout=8,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                ver = proc.stdout.strip().splitlines()[0].strip()
                with self.lock:
                    self.state["engine_version"] = ver
        except Exception:
            pass
        finally:
            shutil.rmtree(ver_tmp, ignore_errors=True)

    def _cleanup_stale_temp(self) -> None:
        """Purge any leftover ephemeral cookie copies, staging folders, or PyInstaller temp dirs."""
        for sub in ("dl_stage", "runtime_tmp", "ytdlp_cache"):
            shutil.rmtree(os.path.join(self.temp_dir, sub), ignore_errors=True)
        try:
            for fname in os.listdir(self.temp_dir):
                if fname.startswith("cookies_") and fname.endswith(".txt"):
                    try:
                        os.remove(os.path.join(self.temp_dir, fname))
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _terminate_process(proc: Optional[subprocess.Popen]) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                proc.kill()
        except Exception:
            pass

    def add_log(self, msg: str, level: str = "info") -> None:
        with self.lock:
            if (
                self.state["logs"]
                and self.state["logs"][-1]["msg"] == msg
                and self.state["logs"][-1]["level"] == level
            ):
                return
            ts = time.strftime("%H:%M:%S")
            self._log_seq += 1
            self.state["log_seq"] = self._log_seq
            self.state["logs"].append({"time": ts, "msg": msg, "level": level})
            if len(self.state["logs"]) > 300:
                self.state["logs"].pop(0)

    def clear_logs(self) -> None:
        with self.lock:
            self._log_seq += 1
            self.state["log_seq"] = self._log_seq
            self.state["logs"] = []

    def get_state(self) -> Dict[str, Any]:
        with self.lock:
            snapshot = dict(self.state)
            snapshot["logs"] = list(self.state["logs"])
            snapshot["items"] = [dict(it) for it in self.state["items"]]
            snapshot["is_updating"] = self.is_updating
            snapshot["has_failed_retry"] = len(self._last_failed_items) > 0 and self.state["status"] not in (
                "downloading",
                "processing",
            )
            return snapshot

    def cancel(self) -> None:
        with self.lock:
            self.is_cancelled = True
            proc = self.current_process
            self.current_process = None
            was_running = self.state["status"] in ("downloading", "processing")
            if was_running:
                self.state["status"] = "cancelled"
                self.state["speed"] = "--"
                self.state["eta"] = "--"
                self.state["title"] = "Descarga cancelada"
                for it in self.state["items"]:
                    if it["status"] in ("pending", "downloading", "processing"):
                        it["status"] = "cancelled"
        self._terminate_process(proc)
        if was_running:
            self.add_log("Descarga y procesos secundarios detenidos.", "warning")

    def reset(self) -> bool:
        with self.lock:
            proc = self.current_process
            self.current_process = None
            self.is_cancelled = False
            self._last_failed_items = []
            self.state.update(
                {
                    "status": "idle",
                    "progress": 0.0,
                    "speed": "--",
                    "eta": "--",
                    "size": "--",
                    "title": "",
                    "current_index": 0,
                    "total_items": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "skipped": 0,
                    "error": "",
                    "items": [],
                }
            )
        self._terminate_process(proc)
        return True

    def _launch_batch(
        self,
        parsed_items: List[DownloadItem],
        dupes: int,
        destination: str,
        category: str,
        mode: str,
        quality: str,
        playlist: bool,
        subtitles: bool,
        embed_metadata: bool,
        cookie_source: str,
        is_retry: bool = False,
    ) -> Tuple[bool, str]:
        if not os.path.isfile(self.ytdlp_bin):
            return False, "No se encontró motor/yt-dlp.exe."

        norm_cookie_source = self.vault_mgr.normalize_source(cookie_source)

        with self.lock:
            if self.state["status"] in ("downloading", "processing"):
                return False, "Ya hay una descarga en curso."
            if self.is_updating:
                return False, "Espera a que finalice la actualización del motor yt-dlp."

            self.is_cancelled = False
            self._last_failed_items = []
            self._last_job_opts = {
                "destination": destination,
                "category": category,
                "mode": mode,
                "quality": quality,
                "playlist": playlist,
                "subtitles": subtitles,
                "embed_metadata": embed_metadata,
                "cookie_source": norm_cookie_source,
            }

            initial_queue = [
                {
                    "index": idx,
                    "url": it.url,
                    "title": it.url,
                    "status": "pending",
                    "is_zoom": it.is_zoom,
                    "has_passcode": bool(it.passcode),
                    "error": "",
                }
                for idx, it in enumerate(parsed_items, start=1)
            ]

            self.state.update(
                {
                    "status": "downloading",
                    "progress": 0.0,
                    "speed": "--",
                    "eta": "--",
                    "size": "--",
                    "title": "Reintentando enlaces fallidos..." if is_retry else "Preparando cola de extracción...",
                    "current_index": 0,
                    "total_items": len(parsed_items),
                    "succeeded": 0,
                    "failed": 0,
                    "skipped": 0,
                    "error": "",
                    "items": initial_queue,
                }
            )

        thread = threading.Thread(
            target=self._download_worker,
            args=(
                parsed_items,
                dupes,
                destination,
                category,
                mode,
                quality,
                playlist,
                subtitles,
                embed_metadata,
                norm_cookie_source,
            ),
            daemon=True,
        )
        thread.start()

        prefix = "Reintento iniciado" if is_retry else "Descarga iniciada"
        msg = f"{prefix} ({len(parsed_items)} enlace(s))."
        if dupes > 0:
            msg += f" {dupes} duplicado(s) omitido(s)."
        return True, msg

    def start_download(
        self,
        urls: List[str],
        destination: str,
        category: str = "",
        mode: str = "video",
        quality: str = "best",
        playlist: bool = False,
        subtitles: bool = False,
        embed_metadata: bool = True,
        cookie_source: str = "file",
    ) -> Tuple[bool, str]:
        parsed_items, dupes = parse_input_urls(urls)
        if not parsed_items:
            return False, "No se detectaron enlaces http/https válidos."

        return self._launch_batch(
            parsed_items=parsed_items,
            dupes=dupes,
            destination=destination,
            category=category,
            mode=mode,
            quality=quality,
            playlist=playlist,
            subtitles=subtitles,
            embed_metadata=embed_metadata,
            cookie_source=cookie_source,
            is_retry=False,
        )

    def retry_failed(self, cookie_source_override: Optional[str] = None) -> Tuple[bool, str]:
        """Re-run only the failed items from the most recent batch with their passcodes intact."""
        with self.lock:
            if self.state["status"] in ("downloading", "processing"):
                return False, "Ya hay una descarga en curso."
            if not self._last_failed_items:
                return False, "No hay enlaces fallidos pendientes de reintento."
            items_to_retry = list(self._last_failed_items)
            opts = dict(self._last_job_opts)

        cookie_src = cookie_source_override or opts.get("cookie_source", "file")
        return self._launch_batch(
            parsed_items=items_to_retry,
            dupes=0,
            destination=opts.get("destination", ""),
            category=opts.get("category", ""),
            mode=opts.get("mode", "video"),
            quality=opts.get("quality", "best"),
            playlist=bool(opts.get("playlist", False)),
            subtitles=bool(opts.get("subtitles", False)),
            embed_metadata=bool(opts.get("embed_metadata", True)),
            cookie_source=cookie_src,
            is_retry=True,
        )

    def _expand_items_in_background(self, items: List[DownloadItem]) -> List[DownloadItem]:
        """Expand series URLs off the HTTP thread so UI status/cancel stay responsive."""
        expanded: List[DownloadItem] = []
        seen = set()
        for item in items:
            if self.is_cancelled:
                break
            targets = expand_single_url(item.url)
            for target_url in targets:
                if target_url in seen:
                    continue
                seen.add(target_url)
                if target_url == item.url:
                    expanded.append(item)
                else:
                    sub_parsed, _ = parse_input_urls([target_url])
                    if sub_parsed:
                        expanded.append(sub_parsed[0])
        return expanded or items

    def _update_item_state(self, zero_idx: int, **fields) -> None:
        with self.lock:
            if 0 <= zero_idx < len(self.state["items"]):
                self.state["items"][zero_idx].update(fields)

    def _get_js_runtime_args(self) -> List[str]:
        """Enable portable QuickJS-NG (or system Node) for 2026 yt-dlp YouTube EJS support."""
        if os.path.isfile(self.qjs_bin):
            return ["--js-runtimes", f"quickjs:{self.qjs_bin}"]
        node_path = shutil.which("node")
        if node_path:
            return ["--js-runtimes", f"node:{node_path}"]
        return []

    def _build_ytdlp_cmd(
        self,
        *,
        target_url: str,
        out_template: str,
        item: DownloadItem,
        mode: str,
        quality: str,
        playlist: bool,
        subtitles: bool,
        embed_metadata: bool,
        embed_thumbnail: Optional[bool] = None,
        out_dir: str = "",
        stage_dir: str = "",
        cookie_args: List[str] = None,
        extra_args: Optional[List[str]] = None,
        use_impersonate: bool = False,
        impersonate_target: str = "chrome:windows-10",
    ) -> List[str]:
        concurrency = "4" if item.is_zoom else "12"
        # Stage intermediate fragments (.part, .f140.m4a, .avif thumbnails) invisibly inside
        # a per-item folder that is wiped immediately in finally:, leaving ONLY 1 clean file in out_dir.
        output_arg = out_template
        path_args: List[str] = []
        if out_dir and stage_dir:
            abs_out = os.path.abspath(out_dir)
            same_drive = os.path.splitdrive(abs_out)[0].lower() == os.path.splitdrive(stage_dir)[0].lower()
            if same_drive and os.path.dirname(os.path.abspath(out_template)) == abs_out:
                os.makedirs(stage_dir, exist_ok=True)
                path_args = ["-P", f"home:{abs_out}", "-P", f"temp:{stage_dir}"]
                output_arg = os.path.basename(out_template)

        ytdlp_cache_dir = os.path.join(self.temp_dir, "ytdlp_cache")
        os.makedirs(ytdlp_cache_dir, exist_ok=True)

        cmd = [
            self.ytdlp_bin,
            "--ffmpeg-location", self.motor_dir,
            "--cache-dir", ytdlp_cache_dir,
            "--no-mtime",
            "--newline",
            "--windows-filenames",
            "--concurrent-fragments", concurrency,
            "--retries", "10",
            "--fragment-retries", "10",
            "--retry-sleep", "http:2",
            "--postprocessor-args", "ffmpeg:-threads 4",
            "--progress-template",
            "download:PROGRESS:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s|%(progress._total_bytes_str,progress._total_bytes_estimate_str)s",
            *path_args,
            "-o", output_arg,
        ]

        cmd.extend(self._get_js_runtime_args())

        if use_impersonate and "--impersonate" not in (extra_args or []):
            cmd.extend(["--impersonate", impersonate_target])

        if item.passcode:
            cmd.extend(["--video-password", item.passcode])

        if extra_args:
            cmd.extend(extra_args)

        if not playlist:
            cmd.append("--no-playlist")

        if embed_metadata:
            cmd.append("--embed-metadata")
            should_embed_thumb = (not item.is_zoom) if embed_thumbnail is None else bool(embed_thumbnail)
            if should_embed_thumb:
                # Always convert modern .avif/.webp thumbnails to .jpg before MP4/MP3 muxing
                cmd.extend(["--embed-thumbnail", "--convert-thumbnails", "jpg"])

        if subtitles:
            cmd.extend(["--write-subs", "--write-auto-subs", "--sub-langs", "es.*,en.*", "--embed-subs"])

        if cookie_args:
            cmd.extend(cookie_args)

        if mode == "audio":
            cmd.extend([
                "-f", "bestaudio/best",
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", "0",
            ])
        else:
            if quality == "1080":
                fmt = "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/bv*[height<=1080]+ba/b[height<=1080]/best"
            elif quality == "720":
                fmt = "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]/best"
            else:
                fmt = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b/best"
            cmd.extend(["-f", fmt, "--merge-output-format", "mp4"])

        cmd.append(target_url)
        return cmd

    def _ytdlp_env(self, run_tmp: str = "") -> Dict[str, str]:
        """Force UTF-8 output and redirect TEMP/TMP inside `_temp/runtime_tmp` so C:\\Temp stays 100% clean."""
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        tmp_target = run_tmp or os.path.join(self.temp_dir, "runtime_tmp")
        os.makedirs(tmp_target, exist_ok=True)
        env["TEMP"] = tmp_target
        env["TMP"] = tmp_target
        return env

    def _run_ytdlp_once(self, cmd: List[str], zero_idx: int, run_tmp: str = "") -> Tuple[int, List[str], bool, str]:
        """Run a single yt-dlp subprocess and stream telemetry. Returns (rc, errors, already_downloaded, detected_name)."""
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        captured_errors: List[str] = []
        already_downloaded = False
        detected_name = ""

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._ytdlp_env(run_tmp),
            creationflags=creation_flags,
        )
        with self.lock:
            self.current_process = proc

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue

            if "PROGRESS:" in line:
                parts = line.split("PROGRESS:", 1)[1].split("|")
                if len(parts) >= 4:
                    pct_str = parts[0].replace("%", "").strip()
                    speed_str = parts[1].strip()
                    eta_str = parts[2].strip()
                    size_str = parts[3].strip()
                    try:
                        pct = float(pct_str)
                    except ValueError:
                        with self.lock:
                            pct = self.state["progress"]
                    with self.lock:
                        self.state["progress"] = pct
                        self.state["speed"] = speed_str if speed_str and speed_str != "NA" else "--"
                        self.state["eta"] = eta_str if eta_str and eta_str != "NA" else "--"
                        self.state["size"] = size_str if size_str and size_str != "NA" else "--"
            elif "[download] Destination:" in line:
                dest_name = os.path.basename(line.split("Destination:", 1)[1].strip())
                detected_name = dest_name
                with self.lock:
                    self.state["title"] = dest_name
                self._update_item_state(zero_idx, title=dest_name, status="downloading")
                self.add_log(f"Descargando: {dest_name}", "info")
            elif "has already been downloaded" in line.lower():
                already_downloaded = True
                clean_notice = line.replace("[download]", "").strip()
                raw_path = clean_notice.replace("has already been downloaded", "").strip()
                detected_name = detected_name or os.path.basename(raw_path)
                self.add_log(f"Archivo ya existente: {os.path.basename(raw_path)}", "warning")
            elif "[Merger] Merging formats into" in line or "[ExtractAudio]" in line or "[Metadata]" in line:
                if "[Merger] Merging formats into" in line:
                    raw_merged = line.split("Merging formats into", 1)[1].strip().strip('"').strip("'")
                    if raw_merged:
                        detected_name = os.path.basename(raw_merged)
                elif "[ExtractAudio] Destination:" in line:
                    raw_audio = line.split("Destination:", 1)[1].strip()
                    if raw_audio:
                        detected_name = os.path.basename(raw_audio)
                with self.lock:
                    self.state["status"] = "processing"
                    self.state["progress"] = 99.0
                    self.state["speed"] = "--"
                    self.state["eta"] = "Ensamblando..."
                    self.state["title"] = "Ensamblando archivo final con FFmpeg..."
                self._update_item_state(zero_idx, status="processing", title=detected_name or None) if detected_name else self._update_item_state(zero_idx, status="processing")
                self.add_log("Ensamblando contenedor final con FFmpeg...", "info")
            elif any(k in line.lower() for k in ("deleting original file", "pass -k to keep")):
                self.add_log("Limpieza de fragmentos temporales completada.", "info")
            elif (
                "ERROR:" in line
                or "http error" in line.lower()
                or "unsupported url" in line.lower()
                or "failed to decrypt" in line.lower()
                or "could not copy chrome cookie" in line.lower()
            ):
                captured_errors.append(line)
                self.add_log(line, "error")
            elif "WARNING:" in line:
                low_w = line.lower()
                if "there aren't any thumbnails" not in low_w and "nsig" not in low_w:
                    captured_errors.append(line)
                    self.add_log(line, "warning")
            elif "[download] 100%" in line:
                with self.lock:
                    self.state["progress"] = 100.0
            elif any(tag in line for tag in ("[youtube]", "[generic]", "[vimeo]", "[zoom]", "[zoom:clips]")):
                self.add_log(line, "info")

        proc.wait()
        with self.lock:
            if self.current_process is proc:
                self.current_process = None
        return proc.returncode, captured_errors, already_downloaded, detected_name

    @staticmethod
    def _is_transient_error(err_lines: List[str]) -> bool:
        low = "\n".join(err_lines).lower()
        return any(tok in low for tok in _TRANSIENT_TOKENS)

    @staticmethod
    def _is_antibot_error(err_lines: List[str]) -> bool:
        low = "\n".join(err_lines).lower()
        return any(tok in low for tok in _ANTIBOT_TOKENS)

    @staticmethod
    def _is_unsupported_error(err_lines: List[str]) -> bool:
        low = "\n".join(err_lines).lower()
        return any(tok in low for tok in _UNSUPPORTED_TOKENS)

    @staticmethod
    def _is_postproc_error(err_lines: List[str]) -> bool:
        low = "\n".join(err_lines).lower()
        return any(tok in low for tok in _POSTPROC_TOKENS)

    def _cancellable_sleep(self, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.is_cancelled:
                return
            time.sleep(min(0.2, deadline - time.time()))

    def _download_worker(
        self,
        initial_items: List[DownloadItem],
        dupes: int,
        destination: str,
        category: str,
        mode: str,
        quality: str,
        playlist: bool,
        subtitles: bool,
        embed_metadata: bool,
        cookie_source: str,
    ) -> None:
        batch_id = uuid.uuid4().hex[:12]

        if dupes > 0:
            self.add_log(f"Se omitieron {dupes} enlace(s) duplicado(s) automáticamente.", "info")

        items = self._expand_items_in_background(initial_items)
        if self.is_cancelled:
            return

        total = len(items)
        with self.lock:
            self.state["total_items"] = total
            if len(items) != len(self.state["items"]):
                self.state["items"] = [
                    {
                        "index": i,
                        "url": it.url,
                        "title": it.url,
                        "status": "pending",
                        "is_zoom": it.is_zoom,
                        "has_passcode": bool(it.passcode),
                        "error": "",
                    }
                    for i, it in enumerate(items, start=1)
                ]

        zoom_count = sum(1 for it in items if it.is_zoom)
        self.add_log(
            f"Iniciando lote de {total} enlace(s)"
            + (f" ({zoom_count} de Zoom — anti-colisión y cookies aisladas activas)" if zoom_count else "")
            + "...",
            "info",
        )

        if zoom_count > 0:
            vault_info = self.vault_mgr.get_status()
            if cookie_source == "file" and not vault_info["has_vault"]:
                self.add_log(
                    "Aviso: Enlaces de Zoom sin cookies.txt en la Bóveda. "
                    "Si la grabación es privada/ISIL, importa tus cookies primero.",
                    "warning",
                )
            elif cookie_source == "file" and vault_info["zoom_expired"]:
                self.add_log(
                    "Aviso: Las cookies de Zoom en vault/cookies.txt parecen expiradas. "
                    "Si aparece HTTP 403, re-exporta cookies.txt desde tu navegador.",
                    "warning",
                )
            elif cookie_source in ("chrome", "edge"):
                self.add_log(
                    f"Aviso: {cookie_source.title()} en Windows 11 usa cifrado ABE y puede bloquear cookies en vivo. "
                    "Si falla, usa cookies.txt o Firefox.",
                    "warning",
                )

        out_dir = self.category_mgr.resolve_output_dir(destination, category)
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as e:
            err_msg = f"No se pudo crear la carpeta destino: {e}"
            self.add_log(err_msg, "error")
            with self.lock:
                self.state["status"] = "error"
                self.state["error"] = err_msg
                self.state["title"] = "Error de carpeta destino"
            return

        success_count = 0
        failed_count = 0
        skipped_count = 0
        failed_items: List[DownloadItem] = []
        last_error = ""
        prev_was_zoom = False

        for idx, item in enumerate(items, start=1):
            zero_idx = idx - 1
            if self.is_cancelled:
                break

            if idx > 1 and item.is_zoom and prev_was_zoom:
                self.add_log("Pausa preventiva de 1.5s entre grabaciones de Zoom...", "info")
                self._cancellable_sleep(1.5)
                if self.is_cancelled:
                    break

            with self.lock:
                self.state["current_index"] = idx
                self.state["progress"] = 0.0
                self.state["speed"] = "--"
                self.state["eta"] = "--"
                self.state["size"] = "--"
                self.state["title"] = f"Conectando con enlace {idx} de {total}..."
                self.state["status"] = "downloading"
            self._update_item_state(zero_idx, status="downloading", error="")

            pass_tag = " [con clave]" if item.passcode else ""
            self.add_log(f"[{idx}/{total}] Analizando{pass_tag}: {item.url}", "info")

            res_info = resolve_stream_url(item.url)
            if res_info.get("error"):
                failed_count += 1
                last_error = res_info["error"]
                failed_items.append(item)
                self._update_item_state(zero_idx, status="failed", error=last_error)
                with self.lock:
                    self.state["failed"] = failed_count
                self.storage.record_history(
                    batch_id=batch_id,
                    url=item.url,
                    title=res_info.get("title") or item.url,
                    status="failed",
                    is_zoom=item.is_zoom,
                    output_dir=out_dir,
                    error=last_error,
                )
                self.add_log(f"[{idx}/{total}] Error en servidor original: {last_error}", "error")
                prev_was_zoom = item.is_zoom
                continue

            is_custom = res_info.get("resolved", False)
            target_url = res_info["stream_url"] if is_custom else item.url
            custom_title = res_info.get("title")

            if is_custom:
                self.add_log(f"Reproductor descifrado con éxito: {custom_title or 'Stream directo'}", "info")
                if custom_title:
                    self._update_item_state(zero_idx, title=custom_title)

            seq_num = next_sequence_number(out_dir) if (item.is_zoom or total > 1) else None
            out_template = build_output_template(
                out_dir=out_dir,
                item=item,
                index=idx,
                total_items=total,
                custom_title=custom_title,
                playlist=playlist,
                seq_number=seq_num,
            )

            item_stage_dir = os.path.join(self.temp_dir, "dl_stage", f"job_{uuid.uuid4().hex[:8]}")
            item_runtime_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"rt_{uuid.uuid4().hex[:8]}")

            try:
                with self.vault_mgr.prepare_cookie_args(cookie_source, self.temp_dir) as cookie_args:
                    def _run_attempt(url_to_get, tpl, extra, impersonate, allow_thumb=None):
                        cmd_local = self._build_ytdlp_cmd(
                            target_url=url_to_get,
                            out_template=tpl,
                            item=item,
                            mode=mode,
                            quality=quality,
                            playlist=playlist,
                            subtitles=subtitles,
                            embed_metadata=embed_metadata,
                            embed_thumbnail=allow_thumb,
                            out_dir=out_dir,
                            stage_dir=item_stage_dir,
                            cookie_args=cookie_args,
                            extra_args=extra,
                            use_impersonate=impersonate,
                        )
                        return cmd_local, *self._run_ytdlp_once(cmd_local, zero_idx, run_tmp=item_runtime_tmp)

                    use_impersonate = item.is_zoom and not is_custom
                    last_url, last_tpl, last_extra, last_imp = (
                        target_url, out_template, res_info.get("extra_args"), use_impersonate
                    )
                    last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                        last_url, last_tpl, last_extra, last_imp
                    )

                    # Tier 2a: Fallback if --impersonate target is unavailable
                    if (
                        rc != 0
                        and use_impersonate
                        and not self.is_cancelled
                        and any(tok in "\n".join(err_lines).lower() for tok in ("impersonate", "curl_cffi"))
                    ):
                        self.add_log("Reintentando enlace sin perfil impersonate...", "warning")
                        last_imp = False
                        last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                            last_url, last_tpl, last_extra, last_imp
                        )

                    # Tier 2b: Non-Zoom Cloudflare/403 anti-bot smart retry with chrome:windows-10
                    if (
                        rc != 0
                        and not use_impersonate
                        and not self.is_cancelled
                        and self._is_antibot_error(err_lines)
                    ):
                        self.add_log(f"[{idx}/{total}] Sitio con protección anti-bot detectado. Reintentando con perfil Chrome...", "info")
                        last_imp = True
                        last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                            last_url, last_tpl, last_extra, last_imp
                        )

                    # Tier 3: Universal HTML / Iframe / HLS / DASH / MP4 stream discovery for any webpage
                    if (
                        rc != 0
                        and not is_custom
                        and not item.is_zoom
                        and not self.is_cancelled
                        and self._is_unsupported_error(err_lines)
                    ):
                        self.add_log(f"[{idx}/{total}] Buscando reproductor o stream embebido en la página...", "info")
                        ephemeral_cookie = cookie_args[1] if len(cookie_args) >= 2 and cookie_args[0] == "--cookies" else None
                        discovered = discover_embedded_stream(item.url, cookie_file=ephemeral_cookie)
                        if discovered and discovered.get("resolved"):
                            disc_title = discovered.get("title") or custom_title
                            self.add_log(
                                f"[{idx}/{total}] Stream embebido detectado: {disc_title or discovered['stream_url'][:80]}",
                                "info",
                            )
                            disc_template = build_output_template(
                                out_dir=out_dir,
                                item=item,
                                index=idx,
                                total_items=total,
                                custom_title=disc_title,
                                playlist=playlist,
                                seq_number=seq_num,
                            )
                            last_url, last_tpl, last_extra, last_imp = (
                                discovered["stream_url"], disc_template, discovered.get("extra_args"), False
                            )
                            last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                                last_url, last_tpl, last_extra, last_imp
                            )
                            if rc == 0 and disc_title:
                                custom_title = disc_title

                    # Tier 4: Postprocessing / incompatible thumbnail fallback (keeps video intact!)
                    if (
                        rc != 0
                        and embed_metadata
                        and not item.is_zoom
                        and not self.is_cancelled
                        and self._is_postproc_error(err_lines)
                    ):
                        self.add_log(f"[{idx}/{total}] Miniatura incompatible con contenedor MP4; reintentando sin incrustar carátula...", "warning")
                        last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                            last_url, last_tpl, last_extra, last_imp, allow_thumb=False
                        )

                    # Automatic 1x backoff retry for transient network / 429 / 5xx errors
                    if rc != 0 and not self.is_cancelled and self._is_transient_error(err_lines):
                        self.add_log(f"[{idx}/{total}] Error temporal detectado. Reintentando en 3s...", "warning")
                        self._cancellable_sleep(3.0)
                        if not self.is_cancelled:
                            rc, err_lines, already_dl, det_name = self._run_ytdlp_once(
                                last_cmd, zero_idx, run_tmp=item_runtime_tmp
                            )

                if self.is_cancelled:
                    break

                final_title = det_name or custom_title or item.url

                if rc == 0:
                    if already_dl:
                        skipped_count += 1
                        item_status = "skipped"
                    else:
                        success_count += 1
                        item_status = "completed"

                    self._update_item_state(zero_idx, status=item_status, title=final_title, error="")
                    with self.lock:
                        self.state["progress"] = 100.0
                        self.state["speed"] = "--"
                        self.state["eta"] = "00:00"
                        self.state["succeeded"] = success_count
                        self.state["skipped"] = skipped_count
                        self.state["title"] = (
                            f"Enlace {idx} ya existía en la carpeta."
                            if already_dl
                            else f"Archivo {idx} completado y ensamblado."
                        )
                    self.storage.record_history(
                        batch_id=batch_id,
                        url=item.url,
                        title=final_title,
                        status=item_status,
                        is_zoom=item.is_zoom,
                        output_dir=out_dir,
                    )
                    self.add_log(
                        f"[{idx}/{total}] {'Omitido (ya existía).' if already_dl else 'Completado con éxito.'}",
                        "warning" if already_dl else "success",
                    )
                else:
                    failed_count += 1
                    diag = diagnose_ytdlp_error(err_lines, is_zoom=item.is_zoom, cookie_source=cookie_source)
                    last_error = diag
                    failed_items.append(item)
                    self._update_item_state(zero_idx, status="failed", title=final_title, error=diag)
                    with self.lock:
                        self.state["failed"] = failed_count
                        self.state["error"] = diag
                    self.storage.record_history(
                        batch_id=batch_id,
                        url=item.url,
                        title=final_title,
                        status="failed",
                        is_zoom=item.is_zoom,
                        output_dir=out_dir,
                        error=diag,
                    )
                    self.add_log(f"[{idx}/{total}] Falló (Cod {rc}): {diag}", "error")

            except Exception as e:
                failed_count += 1
                last_error = str(e)
                failed_items.append(item)
                self._update_item_state(zero_idx, status="failed", error=last_error)
                with self.lock:
                    self.state["failed"] = failed_count
                    self.state["error"] = last_error
                self.storage.record_history(
                    batch_id=batch_id,
                    url=item.url,
                    title=custom_title or item.url,
                    status="failed",
                    is_zoom=item.is_zoom,
                    output_dir=out_dir,
                    error=last_error,
                )
                self.add_log(f"Error inesperado en enlace {idx}: {e}", "error")
            finally:
                # Zero-trace cleanup immediately after EVERY single item (no leftover fragments or _MEI dirs)
                shutil.rmtree(item_stage_dir, ignore_errors=True)
                shutil.rmtree(item_runtime_tmp, ignore_errors=True)

            prev_was_zoom = item.is_zoom

        completed_ok = success_count + skipped_count
        with self.lock:
            self.current_process = None
            self._last_failed_items = failed_items
            if not self.is_cancelled:
                self.state["succeeded"] = success_count
                self.state["failed"] = failed_count
                self.state["skipped"] = skipped_count
                self.state["speed"] = "--"
                self.state["eta"] = "--"

                if failed_count == 0 and completed_ok > 0:
                    self.state["status"] = "completed"
                    self.state["progress"] = 100.0
                    self.state["error"] = ""
                    self.state["title"] = f"Lote completado ({success_count}/{total} descargados)"
                    if skipped_count:
                        self.state["title"] += f" · {skipped_count} ya existentes"
                elif completed_ok > 0:
                    self.state["status"] = "completed"
                    self.state["progress"] = 100.0
                    self.state["error"] = last_error
                    self.state["title"] = f"Lote parcial ({success_count} OK · {failed_count} con error)"
                else:
                    self.state["status"] = "error"
                    self.state["progress"] = 0.0
                    self.state["error"] = last_error or "Ningún enlace pudo descargarse."
                    self.state["title"] = f"Descarga fallida (0/{total} completados)"

        if not self.is_cancelled:
            status_lvl = "success" if failed_count == 0 else ("warning" if completed_ok > 0 else "error")
            self.add_log(
                f"Secuencia terminada: {success_count} descargado(s), {skipped_count} existente(s), {failed_count} con error.",
                status_lvl,
            )

    def update_engine(self) -> Tuple[bool, str]:
        with self.lock:
            if self.state["status"] in ("downloading", "processing"):
                return False, "No se puede actualizar mientras hay una descarga activa."
            if self.is_updating:
                return False, "Ya hay una actualización de yt-dlp en curso."
            self.is_updating = True

        def _updater():
            self.add_log("Consultando repositorio oficial de yt-dlp...", "info")
            cmd = [self.ytdlp_bin, "-U"]
            upd_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"upd_{uuid.uuid4().hex[:6]}")
            creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=self._ytdlp_env(upd_tmp),
                    creationflags=creation_flags,
                )
                assert proc.stdout is not None
                for line in proc.stdout:
                    clean = line.strip()
                    if clean:
                        self.add_log(clean, "info")
                proc.wait()
                if proc.returncode == 0:
                    self._refresh_engine_version()
                    self.add_log("Motor yt-dlp actualizado a la última versión.", "success")
                else:
                    self.add_log(f"Actualización completada con código {proc.returncode}.", "warning")
            except Exception as e:
                self.add_log(f"Fallo al actualizar motor: {e}", "error")
            finally:
                shutil.rmtree(upd_tmp, ignore_errors=True)
                with self.lock:
                    self.is_updating = False

        threading.Thread(target=_updater, daemon=True).start()
        return True, "Actualización iniciada en segundo plano."

    def inspect_url(self, raw_text: str, cookie_source: str = "file") -> Dict[str, Any]:
        items, _ = parse_input_urls([raw_text or ""])
        if not items:
            return {"success": False, "error": "URL vacía o inválida."}

        item = items[0]
        res_info = resolve_stream_url(item.url)
        if res_info.get("error"):
            return {
                "success": False,
                "error": res_info["error"],
                "title": res_info.get("title") or "Servidor de video no disponible",
                "thumbnail": res_info.get("thumbnail") or "",
            }

        is_custom = res_info.get("resolved", False)
        target_url = res_info["stream_url"] if is_custom else item.url
        custom_title = res_info.get("title")
        custom_thumb = res_info.get("thumbnail")
        norm_source = self.vault_mgr.normalize_source(cookie_source)

        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        def _custom_preview(title_val, thumb_val):
            return {
                "success": True,
                "title": title_val or "Video Web",
                "uploader": "Reproductor Web",
                "duration": "--:--",
                "thumbnail": thumb_val or "",
                "view_count": 0,
            }

        inspect_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"ins_{uuid.uuid4().hex[:8]}")
        ytdlp_cache_dir = os.path.join(self.temp_dir, "ytdlp_cache")
        os.makedirs(ytdlp_cache_dir, exist_ok=True)
        try:
            with self.vault_mgr.prepare_cookie_args(norm_source, self.temp_dir) as cookie_args:
                cmd = [self.ytdlp_bin, "--cache-dir", ytdlp_cache_dir, "--no-playlist", "--dump-single-json"]
                cmd.extend(self._get_js_runtime_args())
                if item.is_zoom and not is_custom:
                    cmd.extend(["--impersonate", "chrome:windows-10"])
                if item.passcode:
                    cmd.extend(["--video-password", item.passcode])
                if res_info.get("extra_args"):
                    cmd.extend(res_info["extra_args"])
                cmd.extend(cookie_args)
                cmd.append(target_url)

                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=self._ytdlp_env(inspect_tmp),
                    creationflags=creation_flags,
                    timeout=25,
                )

                if proc.returncode != 0 and not is_custom and not item.is_zoom:
                    ephemeral_cookie = cookie_args[1] if len(cookie_args) >= 2 and cookie_args[0] == "--cookies" else None
                    discovered = discover_embedded_stream(item.url, cookie_file=ephemeral_cookie)
                    if discovered and discovered.get("resolved"):
                        return _custom_preview(discovered.get("title"), discovered.get("thumbnail"))

            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                return {
                    "success": True,
                    "title": custom_title or data.get("title", "Video"),
                    "uploader": "Reproductor Web"
                    if is_custom
                    else (data.get("uploader") or ("Zoom Cloud" if item.is_zoom else "Desconocido")),
                    "duration": data.get("duration_string", "--:--"),
                    "thumbnail": custom_thumb or data.get("thumbnail", ""),
                    "view_count": data.get("view_count", 0),
                }

            if is_custom:
                return _custom_preview(custom_title, custom_thumb)

            err_lines = [l.strip() for l in (proc.stderr or "").splitlines() if l.strip()]
            return {"success": False, "error": diagnose_ytdlp_error(err_lines, is_zoom=item.is_zoom, cookie_source=norm_source)}
        except subprocess.TimeoutExpired:
            return _custom_preview(custom_title, custom_thumb) if is_custom else {
                "success": False,
                "error": "Tiempo de espera agotado al inspeccionar el enlace (25s).",
            }
        except Exception as e:
            return _custom_preview(custom_title, custom_thumb) if is_custom else {"success": False, "error": str(e)}
        finally:
            shutil.rmtree(inspect_tmp, ignore_errors=True)
