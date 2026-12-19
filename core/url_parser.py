"""
URL extraction, Zoom passcode association, collision-safe filename templates,
and human-readable yt-dlp error classification.
"""

import re
import hashlib
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional, Tuple


_URL_RE = re.compile(r"https?://[^\s<>'\"`\]\)]+", re.IGNORECASE)
_CONCAT_URL_RE = re.compile(r"(?<=[^\s=/?&'\"(\[<])(https?://)", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?)>]}\"'"

_PASSCODE_LINE_RE = re.compile(
    r"(?:access\s+passcode|passcode|c[oó]digo\s+de\s+acceso|clave\s+de\s+acceso|contrase[nñ]a|password|clave|pwd)"
    r"\s*[:=]\s*([^\s,;]+)",
    re.IGNORECASE,
)

_PIPE_PASSCODE_RE = re.compile(r"\|\s*([^\s|]+)\s*$")

_ZOOM_HOST_RE = re.compile(
    r"(?:^|\.)(?:zoom\.(?:us|com|com\.cn)|zoomgov\.com)$",
    re.IGNORECASE,
)

_MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".mp3", ".m4a", ".wav", ".opus"}
_LEADING_SEQ_RE = re.compile(r"^(\d{1,4})[\s._-]+")
_WINDOWS_RESERVED_STEMS = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})
_SENSITIVE_QUERY_KEYS = frozenset({
    "pwd", "passcode", "password", "token", "access_token", "auth", "key", "sig", "signature", "secret",
})
MAX_BATCH_URLS = 250
_GENERIC_FOLDERS = {
    "videos grabados",
    "downloads",
    "descargas",
    "desktop",
    "escritorio",
    "videos",
    "documentos",
    "documents",
}


def next_sequence_number(out_dir: str, include_txt: bool = False) -> int:
    """
    Scan `out_dir` for existing numbered media files (e.g. `01 - ...`, `02_...`)
    and return `max_number + 1` so multi-batch downloads into the same course folder
    continue seamlessly (01, 02, 03 -> next batch starts at 04, 05, 06).
    """
    import os

    if not out_dir or not os.path.isdir(out_dir):
        return 1

    allowed_exts = _MEDIA_EXTS | {".txt"} if include_txt else _MEDIA_EXTS
    max_num = 0
    try:
        for fname in os.listdir(out_dir):
            low = fname.lower()
            if low.endswith(".part") or low.endswith(".ytdl") or low.endswith(".temp"):
                continue
            _, ext = os.path.splitext(low)
            if ext not in allowed_exts:
                continue
            m = _LEADING_SEQ_RE.match(fname)
            if m:
                num = int(m.group(1))
                if num > max_num:
                    max_num = num
    except Exception:
        pass

    return max_num + 1


@dataclass(frozen=True)
class DownloadItem:
    url: str
    passcode: Optional[str] = None
    is_zoom: bool = False
    url_hash: str = ""


def is_safe_http_url(url: str) -> bool:
    """Validate that a URL is strictly http/https with a hostname, no control chars, and no leading `-`."""
    if not url or not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or clean.startswith("-") or any(ord(ch) < 32 or ch in "\x7f" for ch in clean):
        return False
    try:
        parsed = urllib.parse.urlparse(clean)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
    except Exception:
        return False


def redact_url_secrets(url: str) -> str:
    """Mask sensitive query parameters (pwd, token, sig, auth, etc.) before logging."""
    if not url or "?" not in url:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.query:
            return url
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        changed = False
        safe_pairs = []
        for k, v in pairs:
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                safe_pairs.append((k, "***"))
                changed = True
            else:
                safe_pairs.append((k, v))
        if not changed:
            return url
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(safe_pairs), parsed.fragment)
        )
    except Exception:
        return url


def is_zoom_url(url: str) -> bool:
    """Return True if URL belongs to Zoom recordings, clips, or Zoom domains."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return bool(_ZOOM_HOST_RE.search(host))
    except Exception:
        return False


def _clean_extracted_url(raw: str) -> str:
    url = raw.strip()
    while url and url[-1] in _TRAILING_PUNCT:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _extract_passcode_from_text(text: str) -> Optional[str]:
    m = _PASSCODE_LINE_RE.search(text)
    if m:
        code = m.group(1).strip().strip("\"'")
        return code or None
    return None


def _short_hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:6]


def parse_input_urls(raw_items: List[str]) -> Tuple[List[DownloadItem], int]:
    """
    Parse raw lines or pasted text chunks into deduplicated DownloadItem objects.
    - Extracts embedded URLs even when mixed with numbering, labels, or prose.
    - Associates Zoom passcodes on the same line or the immediately following line.
    - Preserves original order while deduplicating exact duplicate URLs.
    Returns (items, duplicate_count).
    """
    lines: List[str] = []
    for entry in raw_items or []:
        if not entry:
            continue
        for sub in str(entry).splitlines():
            stripped = sub.strip()
            if stripped:
                lines.append(stripped)

    parsed_raw: List[Tuple[str, Optional[str]]] = []

    for raw_line in lines:
        line = _CONCAT_URL_RE.sub(r" \1", raw_line)
        matches = list(_URL_RE.finditer(line))
        if matches:
            for idx, m in enumerate(matches):
                clean_url = _clean_extracted_url(m.group(0))
                if not clean_url:
                    continue

                # Inspect trailing segment after this URL (before next URL if any)
                seg_start = m.end()
                seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
                trailing = line[seg_start:seg_end].strip()

                passcode = _extract_passcode_from_text(trailing)
                if not passcode and is_zoom_url(clean_url):
                    pipe_m = _PIPE_PASSCODE_RE.search(trailing)
                    if pipe_m:
                        passcode = pipe_m.group(1).strip()

                parsed_raw.append((clean_url, passcode))
        else:
            # No URL on this line: check if it is a passcode for the immediately previous Zoom URL
            if parsed_raw:
                prev_url, prev_pass = parsed_raw[-1]
                if is_zoom_url(prev_url) and not prev_pass:
                    passcode = _extract_passcode_from_text(line)
                    if passcode:
                        parsed_raw[-1] = (prev_url, passcode)

    seen: dict[str, int] = {}
    items: List[DownloadItem] = []
    duplicates = 0

    for url, passcode in parsed_raw:
        if not is_safe_http_url(url):
            continue
        if url in seen:
            duplicates += 1
            # Upgrade existing item if duplicate carried a passcode and original did not
            existing_idx = seen[url]
            if passcode and not items[existing_idx].passcode:
                old = items[existing_idx]
                items[existing_idx] = DownloadItem(
                    url=old.url,
                    passcode=passcode,
                    is_zoom=old.is_zoom,
                    url_hash=old.url_hash,
                )
            continue

        if len(items) >= MAX_BATCH_URLS:
            break

        seen[url] = len(items)
        items.append(
            DownloadItem(
                url=url,
                passcode=passcode,
                is_zoom=is_zoom_url(url),
                url_hash=_short_hash(url),
            )
        )

    return items, duplicates


def build_output_template(
    out_dir: str,
    item: DownloadItem,
    index: int,
    total_items: int,
    custom_title: Optional[str] = None,
    playlist: bool = False,
    seq_number: Optional[int] = None,
) -> str:
    """
    Construct a clean, collision-proof, Windows MAX_PATH-safe yt-dlp output template.

    - Uses continuous folder sequence numbers (`seq_number`, e.g. 01, 02, 03 -> 04, 05)
      so downloading classes across multiple batches into the same course folder stays
      in exact chronological order without duplicates or ugly hashes.
    - When downloading Zoom classes inside a course folder (e.g. `APLICACIONES MOVILES PARA ANDROID`),
      names them cleanly as `01 - Clase APLICACIONES MOVILES PARA ANDROID.mp4` (with date if available).
    """
    import os

    abs_dir = os.path.abspath(out_dir)
    folder_name = os.path.basename(abs_dir).strip()
    seq = seq_number if (seq_number is not None and seq_number >= 1) else index
    pad = max(2, len(str(max(seq, total_items))))

    # Keep total path strictly under Windows 260-char MAX_PATH limit even in deep folders
    overhead = 36
    avail = max(8, 238 - len(abs_dir) - overhead)
    max_title_len = min(95, avail)

    def _safe_ytdlp_literal(raw: str, cap: int) -> str:
        cleaned = re.sub(r'[\x00-\x1f\\/*?:"<>|]', " - ", raw or "").strip()
        cleaned = re.sub(r"\s*-\s*-\s*", " - ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
        if len(cleaned) > cap:
            cleaned = cleaned[:cap].rstrip(" .-_")
        if cleaned and cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
            cleaned = f"_{cleaned}"
        # Escape literal `%` so yt-dlp never evaluates untrusted titles/folders as %(...)s templates
        return cleaned.replace("%", "%%")

    if custom_title:
        clean_title = _safe_ytdlp_literal(custom_title, max_title_len) or f"Video_{item.url_hash}"
        if total_items > 1 or seq > 1:
            filename = f"{seq:0{pad}d} - {clean_title}.%(ext)s"
        else:
            filename = f"{clean_title}.%(ext)s"
        return os.path.join(abs_dir, filename)

    if playlist:
        filename = f"%(playlist_autonumber,autonumber)02d - %(title).{max_title_len}B.%(ext)s"
        return os.path.join(abs_dir, filename)

    if item.is_zoom:
        is_course_folder = bool(folder_name) and folder_name.lower() not in _GENERIC_FOLDERS
        if is_course_folder:
            clean_course = _safe_ytdlp_literal(folder_name, max_title_len) or "Zoom"
            filename = f"{seq:0{pad}d} - %(upload_date>%Y-%m-%d&{{}} - |)sClase {clean_course}.%(ext)s"
        else:
            filename = f"{seq:0{pad}d} - %(upload_date>%Y-%m-%d&{{}} - |)s%(title).{max_title_len}B.%(ext)s"
        return os.path.join(abs_dir, filename)

    if total_items > 1 or seq > 1:
        filename = f"{seq:0{pad}d} - %(title).{max_title_len}B.%(ext)s"
        return os.path.join(abs_dir, filename)

    single_cap = min(110, max(12, 240 - len(abs_dir) - 20))
    return os.path.join(abs_dir, f"%(title).{single_cap}B.%(ext)s")


def build_transcript_output_path(
    out_dir: str,
    item: DownloadItem,
    index: int,
    total_items: int,
    raw_title: Optional[str] = None,
    upload_date: Optional[str] = None,
    seq_number: Optional[int] = None,
) -> str:
    """
    Construct a clean, collision-proof, Windows MAX_PATH-safe `.txt` path
    for transcript-only outputs without ever colliding with existing files.
    """
    import os

    abs_dir = os.path.abspath(out_dir)
    folder_name = os.path.basename(abs_dir).strip()
    seq = seq_number if (seq_number is not None and seq_number >= 1) else index
    pad = max(2, len(str(max(seq, total_items))))
    max_title_len = min(95, max(8, 238 - len(abs_dir) - 36))

    def _sanitize_title(text: str) -> str:
        cleaned = re.sub(r'[\x00-\x1f\\/*?:"<>|]', " ", text or "")
        cleaned = re.sub(r"\s*-\s*-\s*", " - ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-_")
        if len(cleaned) > max_title_len:
            cleaned = cleaned[:max_title_len].rstrip(" .-_")
        if cleaned and cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
            cleaned = f"_{cleaned}"
        return cleaned

    date_prefix = ""
    if upload_date and len(upload_date) == 8 and upload_date.isdigit():
        date_prefix = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]} - "

    if item.is_zoom:
        is_course_folder = bool(folder_name) and folder_name.lower() not in _GENERIC_FOLDERS
        base_label = (
            f"Clase {_sanitize_title(folder_name)}"
            if is_course_folder
            else (_sanitize_title(raw_title or "") or f"Clase Zoom {item.url_hash}")
        )
        stem = f"{seq:0{pad}d} - {date_prefix}{base_label}"
    else:
        clean_title = _sanitize_title(raw_title or "") or f"Transcripcion {item.url_hash}"
        if total_items > 1 or seq > 1:
            stem = f"{seq:0{pad}d} - {clean_title}"
        else:
            stem = clean_title

    candidate = os.path.join(abs_dir, f"{stem}.txt")
    counter = 2
    while os.path.exists(candidate):
        candidate = os.path.join(abs_dir, f"{stem} ({counter}).txt")
        counter += 1
    return candidate


def diagnose_ytdlp_error(raw_lines: List[str], is_zoom: bool = False, cookie_source: str = "file") -> str:
    """
    Inspect yt-dlp error/warning output lines and return a concise, actionable
    Spanish diagnostic message instead of generic errors.
    """
    joined = "\n".join(raw_lines)
    low = joined.lower()

    if "failed to decrypt with dpapi" in low or "app-bound" in low or "could not copy chrome cookie database" in low:
        return (
            "Chrome/Edge bloquea la lectura directa de cookies en Windows (App-Bound Encryption o navegador abierto). "
            "Exporta cookies.txt con 'Get cookies.txt LOCALLY' e impórtalo en la Bóveda, o usa Firefox."
        )

    if "could not find" in low and "cookies" in low:
        return "No se encontró el perfil de cookies del navegador seleccionado. Verifica que esté instalado o usa cookies.txt."

    if "passcode" in low or "password" in low or "this video is protected by a password" in low:
        return (
            "La grabación de Zoom requiere código de acceso (passcode). "
            "Pega el enlace junto con 'Código de acceso: TU_CLAVE' o 'Passcode: TU_CLAVE'."
        )

    if is_zoom and ("403" in low or "forbidden" in low or "cloudflare" in low or "sign in" in low or "login" in low or "unauthorized" in low or "401" in low):
        if cookie_source == "none":
            return (
                "Zoom rechazó el acceso sin sesión (403/Login). Activa tus cookies en la Bóveda "
                "(exporta cookies.txt desde el navegador donde puedes reproducir la clase)."
            )
        return (
            "Zoom/Cloudflare rechazó la sesión (403 o sesión expirada). "
            "Abre el video en tu navegador para renovar la sesión y vuelve a exportar cookies.txt a la Bóveda."
        )

    if "unable to extract" in low and is_zoom:
        return (
            "Zoom cambió la respuesta o bloqueó el acceso a esta grabación. "
            "Verifica que la grabación abra en tu navegador, actualiza yt-dlp (botón ↻) y renueva cookies.txt."
        )

    if "unsupported url" in low:
        return "El enlace no es compatible o no apunta directamente a un reproductor de video."

    if "http error 429" in low or "too many requests" in low:
        return "El servidor aplicó límite de solicitudes (HTTP 429). Espera unos minutos antes de reintentar el lote."

    if "private video" in low or "members-only" in low or "sign in to confirm" in low:
        return "Contenido privado o protegido por cuenta. Importa cookies actualizadas en la Bóveda."

    if ("[twitter]" in low or "twitter" in low or "x.com" in low) and (
        "is unavailable" in low or "nsfw" in low or "age" in low or "log in" in low or "login" in low
    ):
        return (
            "X/Twitter bloquea videos +18 o restringidos sin sesión (o el tweet fue eliminado). "
            "Agrega tus cookies de x.com en la Bóveda (o usa Firefox con sesión iniciada en X)."
        )

    if "instagram" in low and (
        "login required" in low
        or "rate-limit" in low
        or "not available" in low
        or "cookies" in low
        or "empty media response" in low
        or "requested content is not available" in low
    ):
        return (
            "Instagram requiere sesión iniciada o aplicó límite temporal a este enlace. "
            "Importa tus cookies de instagram.com en la Bóveda (cookies.txt) y reintenta."
        )

    if "tiktok" in low and (
        "unable to extract" in low
        or "private" in low
        or "login" in low
        or "not available" in low
        or "status code 10204" in low
    ):
        return (
            "TikTok restringió el acceso a este video (cuenta privada, eliminado o requiere sesión). "
            "Si puedes verlo en tu navegador, importa cookies.txt de tiktok.com en la Bóveda."
        )

    if "getaddrinfo failed" in low or "name or service not known" in low or "timed out" in low:
        return "Error de conexión o DNS al contactar el servidor de origen. Verifica tu red."

    # Fallback: return the last explicit ERROR line from yt-dlp
    for line in reversed(raw_lines):
        if "ERROR:" in line:
            cleaned = line.split("ERROR:", 1)[1].strip()
            return cleaned[:220] if cleaned else "Error en el extractor yt-dlp."

    return "El motor finalizó con error. Abre el Terminal de Eventos para revisar el detalle."
