"""
Native Windows 10/11 COM IFileOpenDialog folder/file pickers, guaranteed-foreground
Explorer opener, and PSF-signed Desktop Shortcut (.lnk) creator.
"""

import os
import time
import ctypes
import threading
import subprocess
from ctypes import wintypes

ole32 = ctypes.windll.ole32
shell32 = ctypes.windll.shell32
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        guid = cls()
        ole32.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(guid))
        return guid


class COMDLG_FILTERSPEC(ctypes.Structure):
    _fields_ = [
        ("pszName", wintypes.LPCWSTR),
        ("pszSpec", wintypes.LPCWSTR),
    ]


CLSID_FileOpenDialog = GUID.from_str("{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}")
IID_IFileOpenDialog = GUID.from_str("{d57c7288-d4ad-4768-be02-9d969532d960}")
IID_IShellItem = GUID.from_str("{43826d1e-e718-42ee-bc55-a1e261c37bfe}")

COINIT_APARTMENTTHREADED = 0x2
S_OK = 0
S_FALSE = 1
CLSCTX_INPROC_SERVER = 1

FOS_PICKFOLDERS = 0x00000020
FOS_FORCEFILESYSTEM = 0x00000040
FOS_PATHMUSTEXIST = 0x00000800
FOS_FILEMUSTEXIST = 0x00001000
FOS_DONTADDTORECENT = 0x02000000
SIGDN_FILESYSPATH = 0x80058000

SW_SHOW = 5
SW_RESTORE = 9
HWND_TOPMOST = wintypes.HWND(-1)
HWND_NOTOPMOST = wintypes.HWND(-2)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040
ASFW_ANY = 0xFFFFFFFF

SHCreateItemFromParsingName = shell32.SHCreateItemFromParsingName
SHCreateItemFromParsingName.argtypes = [
    wintypes.LPCWSTR,
    ctypes.c_void_p,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
SHCreateItemFromParsingName.restype = ctypes.c_long

CoTaskMemFree = ole32.CoTaskMemFree
CoTaskMemFree.argtypes = [ctypes.c_void_p]
CoTaskMemFree.restype = None

# Win32 window management signatures (64-bit safe)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
user32.SwitchToThisWindow.restype = None
user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
user32.AllowSetForegroundWindow.restype = wintypes.BOOL
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_EnumWindowsProc, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumThreadWindows.argtypes = [wintypes.DWORD, _EnumWindowsProc, wintypes.LPARAM]
user32.EnumThreadWindows.restype = wintypes.BOOL

# COM VTable function prototypes for IFileOpenDialog / IShellItem
_ReleaseProto = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
_ShowProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND)
_SetFileTypesProto = ctypes.WINFUNCTYPE(
    ctypes.c_long, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(COMDLG_FILTERSPEC)
)
_SetOptionsProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)
_GetOptionsProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))
_SetFolderProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
_SetTitleProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)
_SetOkButtonLabelProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)
_SetFileNameLabelProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)
_GetResultProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
_GetDisplayNameProto = ctypes.WINFUNCTYPE(
    ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR)
)


def _get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def _get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _force_window_foreground(hwnd: int) -> None:
    """
    Reliably bring any Explorer window or FileOpenDialog to the very front over Edge
    even when invoked from a windowless background pythonw.exe HTTP thread.
    """
    if not hwnd:
        return
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

            user32.AllowSetForegroundWindow(ASFW_ANY)
            # Briefly elevate to TOPMOST then release so it always clears Edge without staying pinned
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SwitchToThisWindow(hwnd, True)
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def _list_explorer_windows() -> dict:
    """Return {hwnd: title} for all visible Windows File Explorer windows."""
    found = {}

    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and _get_window_class(hwnd) == "CabinetWClass":
            found[hwnd] = _get_window_title(hwnd)
        return True

    user32.EnumWindows(_EnumWindowsProc(_cb), 0)
    return found


def _watch_and_focus_dialog(dialog_tid: int, stop_event: threading.Event) -> None:
    """Bring the newly shown IFileOpenDialog on `dialog_tid` straight to the foreground."""
    deadline = time.time() + 2.5
    while not stop_event.is_set() and time.time() < deadline:
        found_hwnds = []

        def _cb(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                cls = _get_window_class(hwnd)
                if cls == "#32770":
                    found_hwnds.append(hwnd)
            return True

        user32.EnumThreadWindows(dialog_tid, _EnumWindowsProc(_cb), 0)
        if found_hwnds:
            _force_window_foreground(found_hwnds[0])
            return
        time.sleep(0.04)


def _com_release(ptr: ctypes.c_void_p) -> None:
    if ptr and ptr.value:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        _ReleaseProto(vtbl[2])(ptr)
        ptr.value = None


def _nearest_existing_dir(path: str) -> str:
    """Walk up until an existing directory is found so the dialog never opens in a random system folder."""
    if not path:
        return ""
    cur = os.path.abspath(path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while cur and not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent
    return cur if os.path.isdir(cur) else ""


def _show_shell_dialog(
    *,
    extra_options: int,
    title: str,
    ok_label: str,
    filename_label: str = "",
    initial_path: str = "",
    file_filters=None,
) -> str:
    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (S_OK, S_FALSE)

    p_dialog = ctypes.c_void_p()
    p_init_item = ctypes.c_void_p()
    p_result_item = ctypes.c_void_p()
    stop_focus = threading.Event()

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_FileOpenDialog),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IFileOpenDialog),
            ctypes.byref(p_dialog),
        )
        if hr != S_OK or not p_dialog.value:
            return ""

        vtbl = ctypes.cast(p_dialog, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        show = _ShowProto(vtbl[3])
        set_file_types = _SetFileTypesProto(vtbl[4])
        set_options = _SetOptionsProto(vtbl[9])
        get_options = _GetOptionsProto(vtbl[10])
        set_folder = _SetFolderProto(vtbl[12])
        set_title = _SetTitleProto(vtbl[17])
        set_ok_label = _SetOkButtonLabelProto(vtbl[18])
        set_filename_label = _SetFileNameLabelProto(vtbl[19])
        get_result = _GetResultProto(vtbl[20])

        current_opts = wintypes.DWORD(0)
        if get_options(p_dialog, ctypes.byref(current_opts)) == S_OK:
            set_options(p_dialog, current_opts.value | extra_options)
        else:
            set_options(p_dialog, extra_options)

        if title:
            set_title(p_dialog, title)
        if ok_label:
            set_ok_label(p_dialog, ok_label)
        if filename_label:
            set_filename_label(p_dialog, filename_label)

        if file_filters:
            specs = (COMDLG_FILTERSPEC * len(file_filters))(
                *(COMDLG_FILTERSPEC(name, pattern) for name, pattern in file_filters)
            )
            set_file_types(p_dialog, len(file_filters), specs)

        resolved_init = _nearest_existing_dir(initial_path)
        if resolved_init:
            if (
                SHCreateItemFromParsingName(
                    resolved_init, None, ctypes.byref(IID_IShellItem), ctypes.byref(p_init_item)
                )
                == S_OK
                and p_init_item.value
            ):
                set_folder(p_dialog, p_init_item)

        # Spawn helper thread to guarantee the dialog pops in front of Edge
        dialog_tid = kernel32.GetCurrentThreadId()
        threading.Thread(target=_watch_and_focus_dialog, args=(dialog_tid, stop_focus), daemon=True).start()

        if show(p_dialog, None) != S_OK:
            return ""

        if get_result(p_dialog, ctypes.byref(p_result_item)) != S_OK or not p_result_item.value:
            return ""

        item_vtbl = ctypes.cast(p_result_item, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        get_display_name = _GetDisplayNameProto(item_vtbl[5])
        p_path_str = wintypes.LPWSTR()
        if get_display_name(p_result_item, SIGDN_FILESYSPATH, ctypes.byref(p_path_str)) == S_OK and p_path_str.value:
            selected = p_path_str.value
            CoTaskMemFree(ctypes.cast(p_path_str, ctypes.c_void_p))
            return selected

        return ""
    finally:
        stop_focus.set()
        _com_release(p_result_item)
        _com_release(p_init_item)
        _com_release(p_dialog)
        if should_uninit:
            ole32.CoUninitialize()


def pick_folder(initial_path: str = "") -> str:
    return _show_shell_dialog(
        extra_options=FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_DONTADDTORECENT,
        title="Elegir carpeta para guardar tus videos",
        ok_label="Usar esta carpeta",
        filename_label="Carpeta:",
        initial_path=initial_path,
    )


def pick_file(title: str = "Importar archivo de cookies (.txt)", initial_path: str = "") -> str:
    return _show_shell_dialog(
        extra_options=FOS_FILEMUSTEXIST | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_DONTADDTORECENT,
        title=title,
        ok_label="Importar archivo",
        initial_path=initial_path,
        file_filters=[
            ("Archivos de cookies (*.txt)", "*.txt"),
            ("Todos los archivos (*.*)", "*.*"),
        ],
    )


def _system_bin(rel_subpath: str) -> str:
    """Resolve authentic Windows system binaries anchored to %SystemRoot% (anti-PATH hijack)."""
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(sys_root, rel_subpath)


def _get_windows_desktop_dir(fallback: str) -> str:
    """Resolve real Windows Desktop path including OneDrive Desktop redirection via SHGetKnownFolderPath."""
    try:
        folder_id = GUID.from_str("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}")  # FOLDERID_Desktop
        p_path = wintypes.LPWSTR()
        sh_get = shell32.SHGetKnownFolderPath
        sh_get.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR)]
        sh_get.restype = ctypes.c_long
        if sh_get(ctypes.byref(folder_id), 0, None, ctypes.byref(p_path)) == S_OK and p_path.value:
            desktop = p_path.value
            CoTaskMemFree(ctypes.cast(p_path, ctypes.c_void_p))
            if os.path.isdir(desktop):
                return desktop
    except Exception:
        pass
    home_desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    return home_desktop if os.path.isdir(home_desktop) else fallback


def open_in_explorer(path: str) -> bool:
    """
    Open an existing local directory in Windows File Explorer AND force the Explorer
    window directly to the foreground over Edge. Refuses files and UNC paths.
    """
    if not path or "\x00" in path or path.strip().startswith(("\\\\", "//")):
        return False
    if not os.path.isdir(path):
        return False

    norm_path = os.path.normpath(os.path.abspath(path))
    if os.path.splitdrive(norm_path)[0].startswith("\\\\"):
        return False
    folder_label = (os.path.basename(norm_path) or norm_path.rstrip("\\")).lower()
    before = _list_explorer_windows()

    launched = False
    try:
        user32.AllowSetForegroundWindow(ASFW_ANY)
        os.startfile(norm_path)
        launched = True
    except Exception:
        try:
            res = shell32.ShellExecuteW(None, "open", norm_path, None, None, SW_SHOWNORMAL := 1)
            launched = res > 32
        except Exception:
            launched = False

    if not launched:
        return False

    # Poll briefly for the new Explorer HWND or an updated/matching existing Explorer tab
    target_hwnd = 0
    deadline = time.time() + 1.8
    while time.time() < deadline:
        time.sleep(0.06)
        current = _list_explorer_windows()

        # 1. Newly opened Explorer window
        new_hwnds = [h for h in current if h not in before]
        if new_hwnds:
            target_hwnd = new_hwnds[-1]
            break

        # 2. Existing Explorer window whose active tab switched to our folder
        for h, title in current.items():
            low_title = title.lower()
            if folder_label and folder_label in low_title and before.get(h, "").lower() != low_title:
                target_hwnd = h
                break
        if target_hwnd:
            break

        # 3. Folder was already the active tab of an existing Explorer window behind Edge
        if time.time() > deadline - 1.25:
            for h, title in current.items():
                if folder_label and folder_label in title.lower():
                    target_hwnd = h
                    break
            if target_hwnd:
                break

    if target_hwnd:
        _force_window_foreground(target_hwnd)

    return True


def create_desktop_shortcut(app_dir: str):
    """
    Create a native Windows Desktop shortcut (.lnk) pointing directly to the
    PSF-signed python_runtime/pythonw.exe with the app's custom .ico icon.
    """
    abs_app = os.path.abspath(app_dir)
    pythonw = os.path.join(abs_app, "python_runtime", "pythonw.exe")
    if not os.path.isfile(pythonw):
        pythonw = os.path.join(abs_app, "python_runtime", "python.exe")
    if not os.path.isfile(pythonw):
        return False, "No se encontró python_runtime/pythonw.exe.", ""

    icon_path = os.path.join(abs_app, "img", "download_information_16344.ico")

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$desktop = [Environment]::GetFolderPath('Desktop'); "
        "$lnk = Join-Path $desktop 'JOSFER PRO.lnk'; "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$s = $ws.CreateShortcut($lnk); "
        "$s.TargetPath = $env:JOSFER_TARGET; "
        "$s.Arguments = '-B \"core\\main.py\"'; "
        "$s.WorkingDirectory = $env:JOSFER_WORKDIR; "
        "$s.Description = 'JOSFER PRO — Descargador Universal'; "
        "if (Test-Path $env:JOSFER_ICON) { $s.IconLocation = $env:JOSFER_ICON }; "
        "$s.Save(); "
        "Write-Output $lnk"
    )

    env = dict(os.environ)
    env["JOSFER_TARGET"] = pythonw
    env["JOSFER_WORKDIR"] = abs_app
    env["JOSFER_ICON"] = icon_path

    try:
        proc = subprocess.run(
            [_system_bin(r"System32\WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=10,
        )
        if proc.returncode == 0:
            shortcut_path = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
            return True, "Acceso directo 'JOSFER PRO' creado en tu Escritorio.", shortcut_path
        err = (proc.stderr or proc.stdout or "Error desconocido").strip()
        return False, f"No se pudo crear el acceso directo: {err[:160]}", ""
    except Exception as e:
        return False, f"Error creando acceso directo: {e}", ""


_EXPORT_SKIP_DIRS = {"_temp", "__pycache__", ".playwright-mcp", ".git", "logs", "whisper"}
_EXPORT_SKIP_EXTS = (".pyc", ".pyo", ".old", ".tmp", ".part", ".log", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".bin")
_EXPORT_SKIP_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store", ".env", "cookies.txt"})
_EXPORT_EMPTY_ROOT_DIRS = {"vault", "Videos Grabados"}
_EXPORT_ROOT_FILES = {"Iniciar.bat", "Iniciar.vbs", "README.md"}
_EXPORT_INCLUDE_DIRS = {"app", "core", "img", "motor", "python_runtime"}


def export_clean_portable_zip(app_dir: str, out_zip_path: str = "", reveal_in_explorer: bool = True):
    """
    Create a clean, shareable `JOSFER_PRO_Portable.zip` on the user's Desktop
    containing the complete portable app while strictly EXCLUDING personal cookies,
    SQLite history/settings, downloaded videos, caches, and temp folders.
    """
    import zipfile

    abs_app = os.path.abspath(app_dir)
    if out_zip_path:
        zip_path = os.path.abspath(out_zip_path)
    else:
        desktop = _get_windows_desktop_dir(abs_app)
        zip_path = os.path.join(desktop, "JOSFER_PRO_Portable.zip")

    tmp_zip = zip_path + ".tmp"
    root_prefix = "JOSFER_PRO"

    try:
        os.makedirs(os.path.dirname(zip_path), exist_ok=True)
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            # 1. Clean root launcher & documentation files
            for fname in sorted(_EXPORT_ROOT_FILES):
                full_p = os.path.join(abs_app, fname)
                if os.path.isfile(full_p):
                    zf.write(full_p, f"{root_prefix}/{fname}")

            # 2. Empty personal directories (zero cookies, zero DB, zero personal videos!)
            for empty_dir in sorted(_EXPORT_EMPTY_ROOT_DIRS):
                zf.writestr(f"{root_prefix}/{empty_dir}/", "")

            # 3. Application code, UI, brand assets, motor binaries & PSF-signed Python runtime
            for inc_dir in sorted(_EXPORT_INCLUDE_DIRS):
                base_dir = os.path.join(abs_app, inc_dir)
                if not os.path.isdir(base_dir):
                    continue
                for dirpath, dirnames, filenames in os.walk(base_dir):
                    dirnames[:] = [d for d in sorted(dirnames) if d not in _EXPORT_SKIP_DIRS]
                    for fname in sorted(filenames):
                        low_f = fname.lower()
                        if (
                            low_f in _EXPORT_SKIP_NAMES
                            or low_f.endswith(_EXPORT_SKIP_EXTS)
                            or low_f.startswith(".env.")
                            or "cookies" in low_f and low_f.endswith(".txt")
                        ):
                            continue
                        full_p = os.path.join(dirpath, fname)
                        rel = os.path.relpath(full_p, abs_app).replace("\\", "/")
                        zf.write(full_p, f"{root_prefix}/{rel}")

        os.replace(tmp_zip, zip_path)
        size_mb = os.path.getsize(zip_path) / (1024 * 1024)

        if reveal_in_explorer:
            try:
                before = _list_explorer_windows()
                subprocess.Popen(
                    [_system_bin("explorer.exe"), f"/select,{zip_path}"],
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                deadline = time.time() + 1.5
                while time.time() < deadline:
                    time.sleep(0.08)
                    current = _list_explorer_windows()
                    new_h = [h for h in current if h not in before]
                    if new_h:
                        _force_window_foreground(new_h[-1])
                        break
            except Exception:
                pass

        return (
            True,
            f"Copia limpia creada en tu Escritorio ({size_mb:.1f} MB) sin tus cookies ni videos.",
            zip_path,
            round(size_mb, 1),
        )
    except Exception as e:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except Exception:
                pass
        return False, f"No se pudo exportar la copia limpia: {e}", "", 0.0
