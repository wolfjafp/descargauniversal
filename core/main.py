"""
JOSFER PRO — Application Entry Point & Deterministic Process Lifecycle Manager.
Zero zombie subprocesses, deterministic HTTP bind readiness, and native crash dialog.
"""

import os
import sys

# Never write __pycache__/*.pyc clutter inside core/
sys.dont_write_bytecode = True

# Ensure core/ and project root are on sys.path for Windows Embeddable Python
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))
_APP_DIR = os.path.abspath(os.path.join(_CORE_DIR, ".."))
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
if _APP_DIR not in sys.path:
    sys.path.insert(1, _APP_DIR)

import time
import shutil
import ctypes
import threading
import subprocess
import webbrowser

from engine import DownloadEngine, _is_pid_alive
from server import create_server, AppServer


def find_browser_path():
    """Prefer Edge (installed on all Windows 10/11 PCs), then Chrome for --app mode."""
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
        shutil.which("msedge.exe") or "",
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        shutil.which("chrome.exe") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def show_native_error(title: str, message: str) -> None:
    """Display native Windows MessageBox without spawning PowerShell."""
    if sys.platform == "win32":
        try:
            MB_OK = 0x0
            MB_ICONERROR = 0x10
            ctypes.windll.user32.MessageBoxW(0, message, title, MB_OK | MB_ICONERROR)
        except Exception:
            pass


def main() -> None:
    app_dir = _APP_DIR
    temp_dir = os.path.join(app_dir, "_temp")
    os.makedirs(temp_dir, exist_ok=True)

    engine = DownloadEngine(app_dir)
    httpd = create_server(0, engine, app_dir)
    port = httpd.bound_port

    server_ready = threading.Event()

    def _serve():
        server_ready.set()
        httpd.serve_forever(poll_interval=0.5)

    server_thread = threading.Thread(target=_serve, daemon=True)
    server_thread.start()
    server_ready.wait(timeout=5.0)

    app_url = f"http://127.0.0.1:{port}/?t={httpd.session_token}"
    browser_path = find_browser_path()
    # Isolated per-PID profile prevents Chromium process handoff collisions & premature "SIN CONEXIÓN"
    edge_profile = os.path.join(temp_dir, f"edge_profile_{os.getpid()}")
    os.makedirs(edge_profile, exist_ok=True)

    browser_proc = None
    launched = False

    if browser_path:
        cmd = [
            browser_path,
            f"--app={app_url}",
            f"--user-data-dir={edge_profile}",
            "--new-window",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-default-apps",
            "--disable-component-update",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-background-timer-throttling",
            "--disable-features=Translate,OptimizationHints,MediaRouter",
            "--disk-cache-size=1",
            "--media-cache-size=1",
            "--metrics-recording-only",
            "--window-size=1080,920",
        ]
        try:
            browser_proc = subprocess.Popen(cmd)
            launched = True
        except Exception:
            browser_proc = None

    if not launched:
        webbrowser.open(app_url)

    fallback_triggered = False
    handoff_mode = False
    start_time = time.time()

    try:
        while True:
            time.sleep(0.75)
            has_connected, last_heartbeat, shutdown_requested = AppServer.get_heartbeat_snapshot()

            if shutdown_requested:
                break

            if browser_proc is not None and not handoff_mode:
                if browser_proc.poll() is not None:
                    # If Edge exited almost immediately (<4s), Chromium handed off the window to an
                    # existing browser process — stay alive via heartbeat instead of dropping to SIN CONEXIÓN.
                    if (time.time() - start_time) < 4.0:
                        handoff_mode = True
                    else:
                        break
            else:
                # Heartbeat-managed mode (browser fallback or Chromium handoff)
                idle_limit = 10.0 if handoff_mode else 1800.0
                if has_connected and (time.time() - last_heartbeat > idle_limit):
                    break
                if handoff_mode and not has_connected and (time.time() - start_time > 20.0):
                    break

            if not has_connected and not fallback_triggered and (time.time() - start_time > 6.0):
                fallback_triggered = True
                webbrowser.open(app_url)
    except KeyboardInterrupt:
        pass
    finally:
        # 1. Stop any running yt-dlp / FFmpeg / Whisper subprocesses cleanly (zero orphans)
        engine.cancel()

        # 1b. Allow any active portable ZIP export to finish atomically before killing server
        if AppServer._export_lock.acquire(timeout=15.0):
            AppServer._export_lock.release()

        # 2. Gracefully stop HTTP server
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass

        # 3. Terminate dedicated app window if still running
        if browser_proc and browser_proc.poll() is None:
            try:
                browser_proc.terminate()
                browser_proc.wait(timeout=2.0)
            except Exception:
                try:
                    browser_proc.kill()
                except Exception:
                    pass

        # 4. Purge our isolated profile + per-PID temp dir, and remove _temp if no other live instance remains
        shutil.rmtree(engine.temp_dir, ignore_errors=True)
        for _ in range(10):
            if not os.path.exists(edge_profile):
                break
            shutil.rmtree(edge_profile, ignore_errors=True)
            if not os.path.exists(edge_profile):
                break
            time.sleep(0.25)

        if os.path.isdir(temp_dir):
            try:
                other_live = False
                for entry in os.listdir(temp_dir):
                    if entry == os.path.basename(edge_profile) or entry == os.path.basename(engine.temp_dir):
                        continue
                    if entry.startswith(("edge_profile_", "inst_")):
                        suffix = entry.rsplit("_", 1)[-1]
                        if suffix.isdigit() and _is_pid_alive(int(suffix)):
                            other_live = True
                            break
                if not other_live:
                    shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback

        temp_dir = os.path.join(_APP_DIR, "_temp")
        os.makedirs(temp_dir, exist_ok=True)
        crash_file = os.path.join(temp_dir, "crash_log.txt")
        try:
            with open(crash_file, "w", encoding="utf-8") as ef:
                traceback.print_exc(file=ef)
        except Exception:
            pass

        show_native_error(
            "JOSFER PRO — Error de inicio",
            f"No se pudo iniciar JOSFER PRO:\n\n{exc}\n\nDetalle técnico guardado en _temp\\crash_log.txt",
        )
