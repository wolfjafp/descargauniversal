"""
DownloadEngine — Thread-safe yt-dlp / FFmpeg orchestrator with Zoom batch reliability,
read-only ephemeral cookie isolation, live per-item queue telemetry, automatic transient
retries, 1-click failed-item retry, and persistent SQLite history.
"""

import os
import re
import sys
import json
import time
import uuid
import shlex
import ctypes
import shutil
import threading
import subprocess
from contextlib import contextmanager
from typing import Dict, Any, List, Optional, Set, Tuple

from categories import CategoryManager
from resolvers import resolve_stream_url, expand_single_url, discover_embedded_stream, is_safe_public_http_url
from storage import StorageManager
from transcriber import (
    LocalTranscriber,
    TranscriptionCancelled,
    find_downloaded_subtitle,
    normalize_transcript_lang,
    parse_subtitle_file_to_text,
    select_native_subtitle_lang,
)
from url_parser import (
    DownloadItem,
    parse_input_urls,
    build_output_template,
    build_transcript_output_path,
    diagnose_ytdlp_error,
    is_safe_http_url,
    next_sequence_number,
    redact_url_secrets,
)
from vault import VaultManager


_LOG_URL_RE = re.compile(r"https?://[^\s<>'\"`\]\)]+", re.IGNORECASE)


def _is_pid_alive(pid: int) -> bool:
    """Return True if a Windows process with `pid` is currently running."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _taskkill_bin() -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(sys_root, "System32", "taskkill.exe")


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
        self.temp_root = os.path.join(self.app_dir, "_temp")
        self.temp_dir = os.path.join(self.temp_root, f"inst_{os.getpid()}")
        self.vault_mgr = VaultManager(self.app_dir)
        self.category_mgr = CategoryManager(self.app_dir)
        self.storage = StorageManager(self.app_dir)
        self.transcriber = LocalTranscriber(self.app_dir, self.motor_dir, self.ffmpeg_bin)

        os.makedirs(self.temp_dir, exist_ok=True)
        self._cleanup_stale_temp()

        self.lock = threading.RLock()
        self.current_process: Optional[subprocess.Popen] = None
        self._active_procs: Set[subprocess.Popen] = set()
        self._worker_thread: Optional[threading.Thread] = None
        self._cancel_event = threading.Event()
        self._inspect_sem = threading.Semaphore(2)
        self.is_updating = False
        self.is_purging = False
        self._log_seq = 0
        self._allowed_transcript_paths: List[str] = []

        # Preserved snapshot for 1-click retry of failed items (with passcodes intact)
        self._last_failed_items: List[DownloadItem] = []
        self._last_job_opts: Dict[str, Any] = {}

        self.state: Dict[str, Any] = {
            "status": "idle",       # idle, downloading, processing, completed, cancelled, error
            "mode": "video",        # video, audio, transcript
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
            "last_transcript_path": "",
            "last_transcript_name": "",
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

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @is_cancelled.setter
    def is_cancelled(self, value: bool) -> None:
        if value:
            self._cancel_event.set()
        else:
            self._cancel_event.clear()

    def _cleanup_stale_temp(self) -> None:
        """Purge only dead-PID instance dirs/profiles so concurrent instances never clobber each other."""
        if not os.path.isdir(self.temp_root):
            return
        has_other_live = False
        try:
            for entry in os.listdir(self.temp_root):
                full_p = os.path.join(self.temp_root, entry)
                m = re.fullmatch(r"(?:inst|edge_profile)_(\d+)", entry)
                if m:
                    pid = int(m.group(1))
                    if pid == os.getpid():
                        continue
                    if _is_pid_alive(pid):
                        has_other_live = True
                    else:
                        shutil.rmtree(full_p, ignore_errors=True)
            if not has_other_live:
                for sub in ("dl_stage", "runtime_tmp", "ytdlp_cache"):
                    shutil.rmtree(os.path.join(self.temp_root, sub), ignore_errors=True)
                for fname in os.listdir(self.temp_root):
                    if (fname.startswith("cookies_") and fname.endswith(".txt")) or fname == "crash_log.txt":
                        try:
                            os.remove(os.path.join(self.temp_root, fname))
                        except OSError:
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
                    [_taskkill_bin(), "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=5,
                )
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def add_log(self, msg: str, level: str = "info") -> None:
        safe_msg = _LOG_URL_RE.sub(lambda m: redact_url_secrets(m.group(0)), str(msg))
        with self.lock:
            if (
                self.state["logs"]
                and self.state["logs"][-1]["msg"] == safe_msg
                and self.state["logs"][-1]["level"] == level
            ):
                return
            ts = time.strftime("%H:%M:%S")
            self._log_seq += 1
            self.state["log_seq"] = self._log_seq
            self.state["logs"].append({"time": ts, "msg": safe_msg, "level": level})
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
            self._cancel_event.set()
            procs_to_kill = list(self._active_procs)
            if self.current_process is not None and self.current_process not in procs_to_kill:
                procs_to_kill.append(self.current_process)
            self.current_process = None
            self._active_procs.clear()
            was_running = self.state["status"] in ("downloading", "processing")
            if was_running:
                self.state["status"] = "cancelled"
                self.state["speed"] = "--"
                self.state["eta"] = "--"
                self.state["title"] = (
                    "Transcripción cancelada" if self.state.get("mode") == "transcript" else "Descarga cancelada"
                )
                for it in self.state["items"]:
                    if it["status"] in ("pending", "downloading", "processing"):
                        it["status"] = "cancelled"
        for proc in procs_to_kill:
            self._terminate_process(proc)
        if was_running:
            self.add_log("Proceso y subprocesos secundarios detenidos.", "warning")

    def _register_proc(
        self,
        proc: Optional[subprocess.Popen],
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """
        Atomically register or unregister a child process under lock.
        Returns False if already cancelled so the caller kills `proc` immediately (zero spawn race).
        """
        ev = cancel_event or self._cancel_event
        with self.lock:
            if proc is None:
                if self.current_process is not None:
                    self._active_procs.discard(self.current_process)
                self.current_process = None
                return True
            if ev.is_set():
                return False
            self.current_process = proc
            self._active_procs.add(proc)
            return True

    def _track_aux_proc(self, proc: subprocess.Popen) -> None:
        with self.lock:
            self._active_procs.add(proc)

    def _untrack_aux_proc(self, proc: subprocess.Popen) -> None:
        with self.lock:
            self._active_procs.discard(proc)

    def get_transcript_status(self) -> Dict[str, Any]:
        return self.transcriber.get_status()

    def purge_transcript_engine(self) -> Tuple[bool, str]:
        with self.lock:
            worker_alive = self._worker_thread is not None and self._worker_thread.is_alive()
            if self.state["status"] in ("downloading", "processing") or worker_alive:
                return False, "Espera a que termine el proceso actual antes de limpiar el motor IA."
            if self.is_purging:
                return False, "Ya se está limpiando el motor IA..."
            self.is_purging = True
        try:
            ok, msg = self.transcriber.purge()
            self.add_log(msg, "info" if ok else "error")
            return ok, msg
        finally:
            with self.lock:
                self.is_purging = False

    def _register_transcript_path(self, path: str) -> str:
        real_p = os.path.realpath(path)
        with self.lock:
            if real_p in self._allowed_transcript_paths:
                self._allowed_transcript_paths.remove(real_p)
            self._allowed_transcript_paths.append(real_p)
            if len(self._allowed_transcript_paths) > 100:
                self._allowed_transcript_paths.pop(0)
        return real_p

    def is_allowed_transcript(self, raw_path: str) -> Optional[str]:
        """Strict allowlist validation (zero LFI & zero UNC SMB/NTLMv2 leak)."""
        if not raw_path or "\x00" in raw_path or raw_path.strip().startswith(("\\\\", "//")):
            return None
        candidate = os.path.realpath(raw_path)
        with self.lock:
            if candidate not in self._allowed_transcript_paths:
                return None
        if not candidate.lower().endswith(".txt") or not os.path.isfile(candidate):
            return None
        return candidate

    def reset(self) -> bool:
        with self.lock:
            self._cancel_event.set()
            procs_to_kill = list(self._active_procs)
            if self.current_process is not None and self.current_process not in procs_to_kill:
                procs_to_kill.append(self.current_process)
            self.current_process = None
            self._active_procs.clear()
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
                    "last_transcript_path": "",
                    "last_transcript_name": "",
                    "items": [],
                }
            )
        for proc in procs_to_kill:
            self._terminate_process(proc)
        return True

    @staticmethod
    @contextmanager
    def _prepare_passcode_args(passcode: Optional[str], stage_dir: str):
        """Pass Zoom passcode via an ephemeral config file instead of exposing it in process `argv`."""
        if not passcode:
            yield []
            return
        os.makedirs(stage_dir, exist_ok=True)
        cfg_path = os.path.join(stage_dir, f"pwd_{uuid.uuid4().hex[:8]}.conf")
        try:
            with open(cfg_path, "w", encoding="utf-8", newline="\n") as cf:
                cf.write(f"--video-password {shlex.quote(passcode)}\n")
            yield ["--config-locations", cfg_path]
        finally:
            if os.path.exists(cfg_path):
                try:
                    os.remove(cfg_path)
                except OSError:
                    pass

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
        transcript_lang: str = "auto",
        transcript_timestamps: bool = False,
        is_retry: bool = False,
    ) -> Tuple[bool, str]:
        if not os.path.isfile(self.ytdlp_bin):
            return False, "No se encontró motor/yt-dlp.exe."

        norm_mode = mode if mode in ("video", "audio", "transcript") else "video"
        norm_cookie_source = self.vault_mgr.normalize_source(cookie_source)
        norm_lang = normalize_transcript_lang(transcript_lang)

        with self.lock:
            if self.state["status"] in ("downloading", "processing") or (
                self._worker_thread is not None and self._worker_thread.is_alive()
            ):
                return False, "Ya hay un proceso en curso. Espera un instante."
            if self.is_updating:
                return False, "Espera a que finalice la actualización del motor yt-dlp."
            if self.is_purging:
                return False, "Espera a que finalice la limpieza del motor IA."

            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            self._last_failed_items = []
            self._last_job_opts = {
                "destination": destination,
                "category": category,
                "mode": norm_mode,
                "quality": quality,
                "playlist": playlist,
                "subtitles": subtitles,
                "embed_metadata": embed_metadata,
                "cookie_source": norm_cookie_source,
                "transcript_lang": norm_lang,
                "transcript_timestamps": bool(transcript_timestamps),
            }

            initial_queue = [
                {
                    "index": idx,
                    "url": it.url,
                    "title": redact_url_secrets(it.url),
                    "status": "pending",
                    "is_zoom": it.is_zoom,
                    "has_passcode": bool(it.passcode),
                    "error": "",
                }
                for idx, it in enumerate(parsed_items, start=1)
            ]

            initial_title = (
                "Reintentando enlaces fallidos..."
                if is_retry
                else (
                    "Preparando extracción de texto (.txt)..."
                    if norm_mode == "transcript"
                    else "Preparando cola de extracción..."
                )
            )

            self.state.update(
                {
                    "status": "downloading",
                    "mode": norm_mode,
                    "progress": 0.0,
                    "speed": "--",
                    "eta": "--",
                    "size": "--",
                    "title": initial_title,
                    "current_index": 0,
                    "total_items": len(parsed_items),
                    "succeeded": 0,
                    "failed": 0,
                    "skipped": 0,
                    "error": "",
                    "last_transcript_path": "",
                    "last_transcript_name": "",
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
                    norm_mode,
                    quality,
                    playlist,
                    subtitles,
                    embed_metadata,
                    norm_cookie_source,
                    norm_lang,
                    bool(transcript_timestamps),
                    cancel_event,
                ),
                daemon=True,
            )
            self._worker_thread = thread
            thread.start()

        if is_retry:
            prefix = "Reintento iniciado"
        elif norm_mode == "transcript":
            prefix = "Transcripción iniciada"
        else:
            prefix = "Descarga iniciada"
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
        transcript_lang: str = "auto",
        transcript_timestamps: bool = False,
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
            transcript_lang=transcript_lang,
            transcript_timestamps=transcript_timestamps,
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
            transcript_lang=opts.get("transcript_lang", "auto"),
            transcript_timestamps=bool(opts.get("transcript_timestamps", False)),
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
        passcode_args: Optional[List[str]] = None,
        extra_args: Optional[List[str]] = None,
        use_impersonate: bool = False,
        impersonate_target: str = "chrome:windows-10",
    ) -> List[str]:
        if not is_safe_http_url(target_url):
            raise ValueError("URL de descarga no permitida o insegura.")

        concurrency = "4" if item.is_zoom else "12"
        # Always pass `-P home:<abs_out>` so `-o` contains ONLY the filename template (zero `%` folder injection).
        output_arg = out_template
        path_args: List[str] = []
        if out_dir:
            abs_out = os.path.abspath(out_dir)
            if os.path.dirname(os.path.abspath(out_template)) == abs_out:
                path_args = ["-P", f"home:{abs_out}"]
                output_arg = os.path.basename(out_template)
                if stage_dir:
                    same_drive = os.path.splitdrive(abs_out)[0].lower() == os.path.splitdrive(stage_dir)[0].lower()
                    if same_drive:
                        os.makedirs(stage_dir, exist_ok=True)
                        path_args.extend(["-P", f"temp:{stage_dir}"])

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

        if passcode_args:
            cmd.extend(passcode_args)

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

        cmd.extend(["--", target_url])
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

    def _run_ytdlp_once(
        self,
        cmd: List[str],
        zero_idx: int,
        run_tmp: str = "",
        suppress_dest_title: bool = False,
        display_title: str = "",
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[int, List[str], bool, str]:
        """Run a single yt-dlp subprocess and stream telemetry safely (zero spawn race / pipe deadlock)."""
        ev = cancel_event or self._cancel_event
        if ev.is_set():
            return 1, [], False, ""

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
        if not self._register_proc(proc, ev):
            self._terminate_process(proc)
            if proc.stdout:
                proc.stdout.close()
            return 1, [], False, ""

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if ev.is_set():
                    self._terminate_process(proc)
                    break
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
                    if suppress_dest_title:
                        shown = display_title or "audio temporal"
                        with self.lock:
                            self.state["title"] = f"Descargando audio temporal: {shown}"
                        self.add_log(f"Descargando audio temporal en staging: {shown}", "info")
                    else:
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
        except Exception:
            self._terminate_process(proc)
            raise
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            try:
                if ev.is_set():
                    self._terminate_process(proc)
                proc.wait(timeout=5)
            except Exception:
                self._terminate_process(proc)
            self._register_proc(None, ev)

        rc = proc.returncode if proc.returncode is not None else 1
        return rc, captured_errors, already_downloaded, detected_name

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

    def _cancellable_sleep(self, seconds: float, cancel_event: Optional[threading.Event] = None) -> None:
        ev = cancel_event or self._cancel_event
        ev.wait(timeout=max(0.0, seconds))

    def _run_ytdlp_json_probe(
        self,
        cmd: List[str],
        run_tmp: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[int, Optional[Dict[str, Any]], List[str]]:
        """Cancellable & timeout-bounded `--dump-single-json` probe."""
        ev = cancel_event or self._cancel_event
        if ev.is_set():
            return 1, None, []

        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._ytdlp_env(run_tmp),
            creationflags=creation_flags,
        )
        if not self._register_proc(proc, ev):
            self._terminate_process(proc)
            for p in (proc.stdout, proc.stderr):
                if p:
                    p.close()
            return 1, None, []

        stdout_data, stderr_data = "", ""
        try:
            stdout_data, stderr_data = proc.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            self._terminate_process(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            return 1, None, ["ERROR: Tiempo de espera agotado al consultar el enlace (45s)."]
        finally:
            for p in (proc.stdout, proc.stderr):
                if p:
                    try:
                        p.close()
                    except Exception:
                        pass
            self._register_proc(None, ev)

        err_lines = [l.strip() for l in (stderr_data or "").splitlines() if l.strip()]
        if proc.returncode == 0 and (stdout_data or "").strip():
            try:
                return 0, json.loads(stdout_data), err_lines
            except Exception:
                return 0, None, err_lines
        return (proc.returncode if proc.returncode is not None else 1), None, err_lines

    def _process_transcript_item(
        self,
        *,
        idx: int,
        zero_idx: int,
        total: int,
        item: DownloadItem,
        target_url: str,
        is_custom: bool,
        custom_title: Optional[str],
        res_extra_args: Optional[List[str]],
        out_dir: str,
        item_stage_dir: str,
        item_runtime_tmp: str,
        cookie_source: str,
        transcript_lang: str,
        transcript_timestamps: bool,
        cancel_event: threading.Event,
    ) -> Tuple[bool, str, str]:
        """
        Hybrid 2-tier transcript extractor:
          Tier 1: Native/auto platform captions via `yt-dlp --skip-download` (0 MB media, 0 MB AI).
          Tier 2: Lightweight temp audio in `item_stage_dir` -> FFmpeg 16kHz WAV -> local `whisper-cli.exe`.
        Writes ONLY the clean `.txt` file to `out_dir`; caller's `finally:` wipes `item_stage_dir`.
        Returns (ok, display_name, detail_or_error).
        """
        if not is_safe_http_url(target_url):
            return False, custom_title or item.url, "URL no válida o bloqueada por seguridad."

        ytdlp_cache_dir = os.path.join(self.temp_dir, "ytdlp_cache")
        os.makedirs(ytdlp_cache_dir, exist_ok=True)
        os.makedirs(item_stage_dir, exist_ok=True)

        active_url = target_url
        active_extra = list(res_extra_args) if res_extra_args else []
        active_imp = item.is_zoom and not is_custom
        raw_title = custom_title or ""
        upload_date = ""
        info_json: Optional[Dict[str, Any]] = None
        probe_errors: List[str] = []

        with self.vault_mgr.prepare_cookie_args(cookie_source, self.temp_dir) as cookie_args, self._prepare_passcode_args(
            item.passcode, item_stage_dir
        ) as passcode_args:
            def _build_probe_cmd(u: str, extra: List[str], imp: bool) -> List[str]:
                if not is_safe_http_url(u):
                    raise ValueError("URL de consulta no permitida.")
                c = [
                    self.ytdlp_bin,
                    "--cache-dir", ytdlp_cache_dir,
                    "--no-playlist",
                    "--skip-download",
                    "--dump-single-json",
                ]
                c.extend(self._get_js_runtime_args())
                if imp and "--impersonate" not in extra:
                    c.extend(["--impersonate", "chrome:windows-10"])
                if passcode_args:
                    c.extend(passcode_args)
                if extra:
                    c.extend(extra)
                if cookie_args:
                    c.extend(cookie_args)
                c.extend(["--", u])
                return c

            # Phase A: Metadata & available subtitle probe (with Tier 2a / 2b / 3 resilience)
            with self.lock:
                self.state["status"] = "downloading"
                self.state["progress"] = 5.0
                self.state["speed"] = "--"
                self.state["eta"] = "Analizando..."
                self.state["size"] = "--"
                self.state["title"] = f"Analizando enlace {idx} de {total}..."

            rc, info_json, probe_errors = self._run_ytdlp_json_probe(
                _build_probe_cmd(active_url, active_extra, active_imp), item_runtime_tmp, cancel_event=cancel_event
            )
            if cancel_event.is_set():
                raise TranscriptionCancelled()

            if (
                rc != 0
                and active_imp
                and any(tok in "\n".join(probe_errors).lower() for tok in ("impersonate", "curl_cffi"))
            ):
                active_imp = False
                rc, info_json, probe_errors = self._run_ytdlp_json_probe(
                    _build_probe_cmd(active_url, active_extra, active_imp), item_runtime_tmp, cancel_event=cancel_event
                )

            if rc != 0 and not active_imp and not cancel_event.is_set() and self._is_antibot_error(probe_errors):
                self.add_log(f"[{idx}/{total}] Protección anti-bot detectada. Reintentando con perfil Chrome...", "info")
                active_imp = True
                rc, info_json, probe_errors = self._run_ytdlp_json_probe(
                    _build_probe_cmd(active_url, active_extra, active_imp), item_runtime_tmp, cancel_event=cancel_event
                )

            if (
                rc != 0
                and not is_custom
                and not item.is_zoom
                and not cancel_event.is_set()
                and self._is_unsupported_error(probe_errors)
            ):
                self.add_log(f"[{idx}/{total}] Buscando stream embebido en la página...", "info")
                ephemeral_cookie = cookie_args[1] if len(cookie_args) >= 2 and cookie_args[0] == "--cookies" else None
                discovered = discover_embedded_stream(item.url, cookie_file=ephemeral_cookie)
                if discovered and discovered.get("resolved") and is_safe_http_url(discovered.get("stream_url", "")):
                    active_url = discovered["stream_url"]
                    active_extra = list(discovered.get("extra_args") or [])
                    active_imp = False
                    if discovered.get("title"):
                        raw_title = discovered["title"]
                    rc, info_json, probe_errors = self._run_ytdlp_json_probe(
                        _build_probe_cmd(active_url, active_extra, active_imp), item_runtime_tmp, cancel_event=cancel_event
                    )

            if rc != 0 and not cancel_event.is_set() and self._is_transient_error(probe_errors):
                self.add_log(f"[{idx}/{total}] Error temporal al consultar el enlace. Reintentando en 3s...", "warning")
                self._cancellable_sleep(3.0, cancel_event)
                if not cancel_event.is_set():
                    rc, info_json, probe_errors = self._run_ytdlp_json_probe(
                        _build_probe_cmd(active_url, active_extra, active_imp), item_runtime_tmp, cancel_event=cancel_event
                    )

            if cancel_event.is_set():
                raise TranscriptionCancelled()

            if info_json:
                raw_title = raw_title or str(info_json.get("title") or "").strip()
                upload_date = str(info_json.get("upload_date") or "").strip()
                if raw_title:
                    self._update_item_state(zero_idx, title=raw_title)

            clean_text = ""
            source_method = ""

            # Phase B (Tier 1): Instant native subtitles via yt-dlp --skip-download
            if info_json:
                sub_lang, is_auto = select_native_subtitle_lang(info_json, preferred_lang=transcript_lang)
                if sub_lang:
                    sub_stage_dir = os.path.join(item_stage_dir, "subs")
                    os.makedirs(sub_stage_dir, exist_ok=True)
                    sub_label = "automáticos" if is_auto else "nativos"
                    self.add_log(
                        f"[{idx}/{total}] Subtítulos {sub_label} detectados ({sub_lang}). Extrayendo texto sin descargar multimedia...",
                        "info",
                    )
                    with self.lock:
                        self.state["status"] = "processing"
                        self.state["progress"] = 45.0
                        self.state["speed"] = "Directo"
                        self.state["eta"] = "Instante"
                        self.state["title"] = f"Extrayendo subtítulos ({sub_lang})..."
                    self._update_item_state(zero_idx, status="processing")

                    sub_cmd = [
                        self.ytdlp_bin,
                        "--cache-dir", ytdlp_cache_dir,
                        "--no-playlist",
                        "--skip-download",
                        "--write-auto-subs" if is_auto else "--write-subs",
                        "--sub-langs", f"^{re.escape(sub_lang)}$",
                        "--sub-format", "vtt/srt/ttml/best",
                        "-P", f"home:{sub_stage_dir}",
                        "-P", f"temp:{item_stage_dir}",
                        "-o", "sub.%(ext)s",
                    ]
                    sub_cmd.extend(self._get_js_runtime_args())
                    if active_imp and "--impersonate" not in active_extra:
                        sub_cmd.extend(["--impersonate", "chrome:windows-10"])
                    if passcode_args:
                        sub_cmd.extend(passcode_args)
                    if active_extra:
                        sub_cmd.extend(active_extra)
                    if cookie_args:
                        sub_cmd.extend(cookie_args)
                    sub_cmd.extend(["--", active_url])

                    sub_rc, sub_errs, _, _ = self._run_ytdlp_once(
                        sub_cmd,
                        zero_idx,
                        run_tmp=item_runtime_tmp,
                        suppress_dest_title=True,
                        display_title=raw_title or "subtítulos",
                        cancel_event=cancel_event,
                    )
                    if sub_rc != 0 and not cancel_event.is_set() and self._is_transient_error(sub_errs):
                        self.add_log(f"[{idx}/{total}] Límite temporal en subtítulos. Reintentando en 2s...", "warning")
                        self._cancellable_sleep(2.0, cancel_event)
                        if not cancel_event.is_set():
                            sub_rc, sub_errs, _, _ = self._run_ytdlp_once(
                                sub_cmd,
                                zero_idx,
                                run_tmp=item_runtime_tmp,
                                suppress_dest_title=True,
                                display_title=raw_title or "subtítulos",
                                cancel_event=cancel_event,
                            )
                    if cancel_event.is_set():
                        raise TranscriptionCancelled()

                    if sub_rc == 0:
                        sub_file = find_downloaded_subtitle(sub_stage_dir)
                        if sub_file:
                            parsed_txt, _ = parse_subtitle_file_to_text(
                                sub_file, include_timestamps=transcript_timestamps
                            )
                            if parsed_txt.strip():
                                clean_text = parsed_txt
                                source_method = f"subtítulos {sub_label} ({sub_lang})"

            # Phase C (Tier 2): Local whisper.cpp fallback when no native captions exist
            if not clean_text:
                if rc != 0 and not info_json and not is_custom and active_url == target_url:
                    diag = diagnose_ytdlp_error(probe_errors, is_zoom=item.is_zoom, cookie_source=cookie_source)
                    return False, raw_title or redact_url_secrets(item.url), diag

                self.add_log(
                    f"[{idx}/{total}] Sin subtítulos descargables en la plataforma. Usando transcripción local con IA (sin guardar video/audio)...",
                    "info",
                )

                def _bootstrap_progress(msg: str, pct: float, size_str: str) -> None:
                    with self.lock:
                        self.state["status"] = "downloading"
                        self.state["progress"] = pct
                        self.state["speed"] = "Instalación única"
                        self.state["eta"] = "Preparando IA..."
                        self.state["size"] = size_str
                        self.state["title"] = msg

                self.transcriber.ensure_ready(
                    stage_dir=item_stage_dir,
                    progress_cb=_bootstrap_progress,
                    log_cb=self.add_log,
                    is_cancelled=cancel_event.is_set,
                )

                # Step C2: Download lightest audio stream strictly inside temporary staging folder
                media_stage_dir = os.path.join(item_stage_dir, "media")
                os.makedirs(media_stage_dir, exist_ok=True)
                with self.lock:
                    self.state["status"] = "downloading"
                    self.state["progress"] = 0.0
                    self.state["speed"] = "--"
                    self.state["eta"] = "--"
                    self.state["size"] = "--"
                    self.state["title"] = f"Obteniendo audio temporal: {raw_title or f'enlace {idx}'}"
                self._update_item_state(zero_idx, status="downloading")

                def _build_temp_audio_cmd(imp: bool) -> List[str]:
                    if not is_safe_http_url(active_url):
                        raise ValueError("URL de audio no permitida.")
                    c = [
                        self.ytdlp_bin,
                        "--ffmpeg-location", self.motor_dir,
                        "--cache-dir", ytdlp_cache_dir,
                        "--no-mtime",
                        "--newline",
                        "--no-playlist",
                        "--concurrent-fragments", "4" if item.is_zoom else "8",
                        "--retries", "10",
                        "--fragment-retries", "10",
                        "--retry-sleep", "http:2",
                        "--progress-template",
                        "download:PROGRESS:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s|%(progress._total_bytes_str,progress._total_bytes_estimate_str)s",
                        "-P", f"home:{media_stage_dir}",
                        "-P", f"temp:{item_stage_dir}",
                        "-o", "input_media.%(ext)s",
                        "-f", "bestaudio/worst[acodec!=none]/best",
                    ]
                    c.extend(self._get_js_runtime_args())
                    if imp and "--impersonate" not in active_extra:
                        c.extend(["--impersonate", "chrome:windows-10"])
                    if passcode_args:
                        c.extend(passcode_args)
                    if active_extra:
                        c.extend(active_extra)
                    if cookie_args:
                        c.extend(cookie_args)
                    c.extend(["--", active_url])
                    return c

                audio_cmd = _build_temp_audio_cmd(active_imp)
                dl_rc, dl_errs, _, _ = self._run_ytdlp_once(
                    audio_cmd,
                    zero_idx,
                    run_tmp=item_runtime_tmp,
                    suppress_dest_title=True,
                    display_title=raw_title or redact_url_secrets(item.url),
                    cancel_event=cancel_event,
                )
                if cancel_event.is_set():
                    raise TranscriptionCancelled()

                if dl_rc != 0 and not active_imp and self._is_antibot_error(dl_errs):
                    active_imp = True
                    audio_cmd = _build_temp_audio_cmd(active_imp)
                    dl_rc, dl_errs, _, _ = self._run_ytdlp_once(
                        audio_cmd,
                        zero_idx,
                        run_tmp=item_runtime_tmp,
                        suppress_dest_title=True,
                        display_title=raw_title or redact_url_secrets(item.url),
                        cancel_event=cancel_event,
                    )

                if dl_rc != 0 and not cancel_event.is_set() and self._is_transient_error(dl_errs):
                    self.add_log(f"[{idx}/{total}] Error temporal en audio. Reintentando en 3s...", "warning")
                    self._cancellable_sleep(3.0, cancel_event)
                    if not cancel_event.is_set():
                        dl_rc, dl_errs, _, _ = self._run_ytdlp_once(
                            audio_cmd,
                            zero_idx,
                            run_tmp=item_runtime_tmp,
                            suppress_dest_title=True,
                            display_title=raw_title or redact_url_secrets(item.url),
                            cancel_event=cancel_event,
                        )

                if cancel_event.is_set():
                    raise TranscriptionCancelled()

                if dl_rc != 0:
                    diag = diagnose_ytdlp_error(dl_errs, is_zoom=item.is_zoom, cookie_source=cookie_source)
                    return False, raw_title or redact_url_secrets(item.url), diag

                media_files = [
                    os.path.join(media_stage_dir, f)
                    for f in os.listdir(media_stage_dir)
                    if not f.lower().endswith((".part", ".ytdl", ".temp"))
                    and os.path.isfile(os.path.join(media_stage_dir, f))
                ]
                if not media_files:
                    return False, raw_title or redact_url_secrets(item.url), "No se pudo obtener una pista de audio temporal del enlace."
                media_files.sort(key=lambda p: os.path.getsize(p), reverse=True)
                temp_media_path = media_files[0]

                # Step C3: Convert temp media -> 16 kHz mono WAV inside ASCII staging folder
                with self.lock:
                    self.state["status"] = "processing"
                    self.state["progress"] = 10.0
                    self.state["speed"] = "FFmpeg"
                    self.state["eta"] = "Preparando audio..."
                    self.state["title"] = "Preparando audio temporal (16 kHz)..."
                self._update_item_state(zero_idx, status="processing")

                wav_path = os.path.join(item_stage_dir, "audio_16k.wav")
                self.transcriber.extract_wav_16k(
                    media_path=temp_media_path,
                    wav_path=wav_path,
                    env=self._ytdlp_env(item_runtime_tmp),
                    register_proc=lambda p: self._register_proc(p, cancel_event),
                    terminate_proc=self._terminate_process,
                    is_cancelled=cancel_event.is_set,
                )

                # Immediately remove temporary source media before Whisper runs to keep peak temp tiny
                shutil.rmtree(media_stage_dir, ignore_errors=True)

                # Step C4: Transcribe locally with whisper.cpp
                with self.lock:
                    self.state["status"] = "processing"
                    self.state["progress"] = 15.0
                    self.state["speed"] = "IA Local"
                    self.state["eta"] = "Transcribiendo..."
                    self.state["title"] = f"Transcribiendo: {raw_title or f'enlace {idx}'}"

                def _whisper_progress(pct: float) -> None:
                    mapped = 15.0 + (pct * 0.84)
                    with self.lock:
                        self.state["progress"] = min(99.0, mapped)
                        self.state["eta"] = f"IA {int(pct)}%"

                clean_text, _ = self.transcriber.transcribe_wav(
                    wav_path=wav_path,
                    stage_dir=item_stage_dir,
                    language=transcript_lang,
                    include_timestamps=transcript_timestamps,
                    env=self._ytdlp_env(item_runtime_tmp),
                    register_proc=lambda p: self._register_proc(p, cancel_event),
                    terminate_proc=self._terminate_process,
                    progress_cb=_whisper_progress,
                    is_cancelled=cancel_event.is_set,
                )
                source_method = "IA local (Whisper Equilibrado)"

            # Phase D: Save ONLY the clean UTF-8 .txt file atomically in out_dir
            seq_num = next_sequence_number(out_dir, include_txt=True) if (item.is_zoom or total > 1) else None
            txt_path = build_transcript_output_path(
                out_dir=out_dir,
                item=item,
                index=idx,
                total_items=total,
                raw_title=raw_title,
                upload_date=upload_date,
                seq_number=seq_num,
            )
            tmp_txt = txt_path + ".tmp"
            try:
                with open(tmp_txt, "w", encoding="utf-8", newline="\n") as out_f:
                    out_f.write(clean_text)
                os.replace(tmp_txt, txt_path)
            except Exception:
                if os.path.exists(tmp_txt):
                    try:
                        os.remove(tmp_txt)
                    except OSError:
                        pass
                raise

            real_txt = self._register_transcript_path(txt_path)
            txt_name = os.path.basename(real_txt)
            with self.lock:
                self.state["last_transcript_path"] = real_txt
                self.state["last_transcript_name"] = txt_name

            return True, txt_name, source_method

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
        transcript_lang: str = "auto",
        transcript_timestamps: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        ev = cancel_event or self._cancel_event
        batch_id = uuid.uuid4().hex[:12]

        if dupes > 0:
            self.add_log(f"Se omitieron {dupes} enlace(s) duplicado(s) automáticamente.", "info")

        items = self._expand_items_in_background(initial_items)
        if ev.is_set():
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
            if ev.is_set():
                break

            if idx > 1 and item.is_zoom and prev_was_zoom:
                self.add_log("Pausa preventiva de 1.5s entre grabaciones de Zoom...", "info")
                self._cancellable_sleep(1.5, ev)
                if ev.is_set():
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

            item_stage_dir = os.path.join(self.temp_dir, "dl_stage", f"job_{uuid.uuid4().hex[:8]}")
            item_runtime_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"rt_{uuid.uuid4().hex[:8]}")

            if mode == "transcript":
                try:
                    ok_tr, tr_title, tr_detail = self._process_transcript_item(
                        idx=idx,
                        zero_idx=zero_idx,
                        total=total,
                        item=item,
                        target_url=target_url,
                        is_custom=is_custom,
                        custom_title=custom_title,
                        res_extra_args=res_info.get("extra_args"),
                        out_dir=out_dir,
                        item_stage_dir=item_stage_dir,
                        item_runtime_tmp=item_runtime_tmp,
                        cookie_source=cookie_source,
                        transcript_lang=transcript_lang,
                        transcript_timestamps=transcript_timestamps,
                        cancel_event=ev,
                    )
                    if ev.is_set():
                        break

                    if ok_tr:
                        success_count += 1
                        self._update_item_state(zero_idx, status="completed", title=tr_title, error="")
                        with self.lock:
                            self.state["progress"] = 100.0
                            self.state["speed"] = "--"
                            self.state["eta"] = "00:00"
                            self.state["succeeded"] = success_count
                            self.state["title"] = f"Transcripción {idx} guardada (.txt)."
                        self.storage.record_history(
                            batch_id=batch_id,
                            url=item.url,
                            title=tr_title,
                            status="completed",
                            is_zoom=item.is_zoom,
                            output_dir=out_dir,
                        )
                        self.add_log(
                            f"[{idx}/{total}] Transcripción guardada ({tr_title}) vía {tr_detail}. Temporales eliminados.",
                            "success",
                        )
                    else:
                        failed_count += 1
                        last_error = tr_detail
                        failed_items.append(item)
                        self._update_item_state(zero_idx, status="failed", title=tr_title, error=tr_detail)
                        with self.lock:
                            self.state["failed"] = failed_count
                            self.state["error"] = tr_detail
                        self.storage.record_history(
                            batch_id=batch_id,
                            url=item.url,
                            title=tr_title,
                            status="failed",
                            is_zoom=item.is_zoom,
                            output_dir=out_dir,
                            error=tr_detail,
                        )
                        self.add_log(f"[{idx}/{total}] Transcripción fallida: {tr_detail}", "error")
                except TranscriptionCancelled:
                    break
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
                    self.add_log(f"[{idx}/{total}] Error en transcripción: {e}", "error")
                finally:
                    # Zero-trace cleanup immediately after EVERY transcript (no audio/wav left behind)
                    shutil.rmtree(item_stage_dir, ignore_errors=True)
                    shutil.rmtree(item_runtime_tmp, ignore_errors=True)

                prev_was_zoom = item.is_zoom
                continue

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

            try:
                with self.vault_mgr.prepare_cookie_args(cookie_source, self.temp_dir) as cookie_args, self._prepare_passcode_args(
                    item.passcode, item_stage_dir
                ) as passcode_args:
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
                            passcode_args=passcode_args,
                            extra_args=extra,
                            use_impersonate=impersonate,
                        )
                        return cmd_local, *self._run_ytdlp_once(
                            cmd_local, zero_idx, run_tmp=item_runtime_tmp, cancel_event=ev
                        )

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
                        and not ev.is_set()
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
                        and not ev.is_set()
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
                        and not ev.is_set()
                        and self._is_unsupported_error(err_lines)
                    ):
                        self.add_log(f"[{idx}/{total}] Buscando reproductor o stream embebido en la página...", "info")
                        ephemeral_cookie = cookie_args[1] if len(cookie_args) >= 2 and cookie_args[0] == "--cookies" else None
                        discovered = discover_embedded_stream(item.url, cookie_file=ephemeral_cookie)
                        if discovered and discovered.get("resolved") and is_safe_http_url(discovered.get("stream_url", "")):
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
                        and not ev.is_set()
                        and self._is_postproc_error(err_lines)
                    ):
                        self.add_log(f"[{idx}/{total}] Miniatura incompatible con contenedor MP4; reintentando sin incrustar carátula...", "warning")
                        last_cmd, rc, err_lines, already_dl, det_name = _run_attempt(
                            last_url, last_tpl, last_extra, last_imp, allow_thumb=False
                        )

                    # Automatic 1x backoff retry for transient network / 429 / 5xx errors
                    if rc != 0 and not ev.is_set() and self._is_transient_error(err_lines):
                        self.add_log(f"[{idx}/{total}] Error temporal detectado. Reintentando en 3s...", "warning")
                        self._cancellable_sleep(3.0, ev)
                        if not ev.is_set():
                            rc, err_lines, already_dl, det_name = self._run_ytdlp_once(
                                last_cmd, zero_idx, run_tmp=item_runtime_tmp, cancel_event=ev
                            )

                if ev.is_set():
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
            if not ev.is_set():
                self.state["succeeded"] = success_count
                self.state["failed"] = failed_count
                self.state["skipped"] = skipped_count
                self.state["speed"] = "--"
                self.state["eta"] = "--"

                if failed_count == 0 and completed_ok > 0:
                    self.state["status"] = "completed"
                    self.state["progress"] = 100.0
                    self.state["error"] = ""
                    if mode == "transcript":
                        self.state["title"] = (
                            f"Transcripción lista ({self.state['last_transcript_name']})"
                            if total == 1 and self.state["last_transcript_name"]
                            else f"Transcripciones completadas ({success_count}/{total} .txt)"
                        )
                    else:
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
                    self.state["error"] = last_error or "Ningún enlace pudo procesarse."
                    self.state["title"] = (
                        f"Transcripción fallida (0/{total} completados)"
                        if mode == "transcript"
                        else f"Descarga fallida (0/{total} completados)"
                    )

        if not ev.is_set():
            status_lvl = "success" if failed_count == 0 else ("warning" if completed_ok > 0 else "error")
            self.add_log(
                f"Secuencia terminada: {success_count} completado(s), {skipped_count} existente(s), {failed_count} con error.",
                status_lvl,
            )

    def update_engine(self) -> Tuple[bool, str]:
        with self.lock:
            if self.state["status"] in ("downloading", "processing") or (
                self._worker_thread is not None and self._worker_thread.is_alive()
            ):
                return False, "No se puede actualizar mientras hay un proceso activo."
            if self.is_updating:
                return False, "Ya hay una actualización de yt-dlp en curso."
            self.is_updating = True

        def _updater():
            self.add_log("Consultando repositorio oficial de yt-dlp...", "info")
            cmd = [self.ytdlp_bin, "-U"]
            upd_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"upd_{uuid.uuid4().hex[:6]}")
            creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc: Optional[subprocess.Popen] = None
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
                self._track_aux_proc(proc)
                deadline = time.time() + 120.0
                assert proc.stdout is not None
                for line in proc.stdout:
                    clean = line.strip()
                    if clean:
                        self.add_log(clean, "info")
                    if time.time() > deadline:
                        self._terminate_process(proc)
                        self.add_log("Actualización de yt-dlp excedió el límite de tiempo (120s).", "warning")
                        break
                proc.wait(timeout=5)
                if proc.returncode == 0:
                    self._refresh_engine_version()
                    self.add_log("Motor yt-dlp actualizado a la última versión.", "success")
                else:
                    self.add_log(f"Actualización completada con código {proc.returncode}.", "warning")
            except Exception as e:
                if proc is not None:
                    self._terminate_process(proc)
                self.add_log(f"Fallo al actualizar motor: {e}", "error")
            finally:
                if proc is not None:
                    if proc.stdout:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass
                    self._untrack_aux_proc(proc)
                shutil.rmtree(upd_tmp, ignore_errors=True)
                with self.lock:
                    self.is_updating = False

        threading.Thread(target=_updater, daemon=True).start()
        return True, "Actualización iniciada en segundo plano."

    def inspect_url(self, raw_text: str, cookie_source: str = "file") -> Dict[str, Any]:
        if not self._inspect_sem.acquire(blocking=False):
            return {"success": False, "error": "Ya hay consultas de información en curso. Espera un instante."}

        try:
            items, _ = parse_input_urls([raw_text or ""])
            if not items:
                return {"success": False, "error": "URL vacía o inválida."}

            item = items[0]
            res_info = resolve_stream_url(item.url)
            if res_info.get("error"):
                safe_thumb = res_info.get("thumbnail") or ""
                if safe_thumb and not is_safe_public_http_url(safe_thumb, resolve_dns=False):
                    safe_thumb = ""
                return {
                    "success": False,
                    "error": res_info["error"],
                    "title": res_info.get("title") or "Servidor de video no disponible",
                    "thumbnail": safe_thumb,
                }

            is_custom = res_info.get("resolved", False)
            target_url = res_info["stream_url"] if is_custom else item.url
            if not is_safe_http_url(target_url):
                return {"success": False, "error": "URL no permitida o inválida."}

            custom_title = res_info.get("title")
            custom_thumb = res_info.get("thumbnail")
            norm_source = self.vault_mgr.normalize_source(cookie_source)
            creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

            def _sanitize_thumb(val: Optional[str]) -> str:
                if not val or not is_safe_public_http_url(val, resolve_dns=False):
                    return ""
                return val

            def _custom_preview(title_val, thumb_val):
                return {
                    "success": True,
                    "title": title_val or "Video Web",
                    "uploader": "Reproductor Web",
                    "duration": "--:--",
                    "thumbnail": _sanitize_thumb(thumb_val),
                    "view_count": 0,
                }

            inspect_tmp = os.path.join(self.temp_dir, "runtime_tmp", f"ins_{uuid.uuid4().hex[:8]}")
            ytdlp_cache_dir = os.path.join(self.temp_dir, "ytdlp_cache")
            os.makedirs(ytdlp_cache_dir, exist_ok=True)
            proc: Optional[subprocess.Popen] = None
            try:
                with self.vault_mgr.prepare_cookie_args(norm_source, self.temp_dir) as cookie_args, self._prepare_passcode_args(
                    item.passcode, inspect_tmp
                ) as passcode_args:
                    cmd = [self.ytdlp_bin, "--cache-dir", ytdlp_cache_dir, "--no-playlist", "--dump-single-json"]
                    cmd.extend(self._get_js_runtime_args())
                    if item.is_zoom and not is_custom:
                        cmd.extend(["--impersonate", "chrome:windows-10"])
                    if passcode_args:
                        cmd.extend(passcode_args)
                    if res_info.get("extra_args"):
                        cmd.extend(res_info["extra_args"])
                    cmd.extend(cookie_args)
                    cmd.extend(["--", target_url])

                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=self._ytdlp_env(inspect_tmp),
                        creationflags=creation_flags,
                    )
                    self._track_aux_proc(proc)
                    try:
                        stdout_data, stderr_data = proc.communicate(timeout=25)
                    except subprocess.TimeoutExpired:
                        self._terminate_process(proc)
                        try:
                            proc.wait(timeout=5)
                        except Exception:
                            pass
                        return _custom_preview(custom_title, custom_thumb) if is_custom else {
                            "success": False,
                            "error": "Tiempo de espera agotado al inspeccionar el enlace (25s).",
                        }
                    finally:
                        for p in (proc.stdout, proc.stderr):
                            if p:
                                try:
                                    p.close()
                                except Exception:
                                    pass
                        self._untrack_aux_proc(proc)

                    if proc.returncode != 0 and not is_custom and not item.is_zoom:
                        ephemeral_cookie = cookie_args[1] if len(cookie_args) >= 2 and cookie_args[0] == "--cookies" else None
                        discovered = discover_embedded_stream(item.url, cookie_file=ephemeral_cookie)
                        if discovered and discovered.get("resolved"):
                            return _custom_preview(discovered.get("title"), discovered.get("thumbnail"))

                if proc.returncode == 0 and (stdout_data or "").strip():
                    data = json.loads(stdout_data)
                    return {
                        "success": True,
                        "title": custom_title or data.get("title", "Video"),
                        "uploader": "Reproductor Web"
                        if is_custom
                        else (data.get("uploader") or ("Zoom Cloud" if item.is_zoom else "Desconocido")),
                        "duration": data.get("duration_string", "--:--"),
                        "thumbnail": _sanitize_thumb(custom_thumb or data.get("thumbnail", "")),
                        "view_count": data.get("view_count", 0),
                    }

                if is_custom:
                    return _custom_preview(custom_title, custom_thumb)

                err_lines = [l.strip() for l in (stderr_data or "").splitlines() if l.strip()]
                return {"success": False, "error": diagnose_ytdlp_error(err_lines, is_zoom=item.is_zoom, cookie_source=norm_source)}
            except Exception as e:
                return _custom_preview(custom_title, custom_thumb) if is_custom else {"success": False, "error": str(e)}
            finally:
                shutil.rmtree(inspect_tmp, ignore_errors=True)
        finally:
            self._inspect_sem.release()
