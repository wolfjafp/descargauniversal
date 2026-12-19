"""
LocalTranscriber — Zero-dependency portable speech-to-text & subtitle cleaner for JOSFER PRO.

Design invariants:
- 100% local, $0 cost, zero external Python packages (stdlib only).
- Everything lives strictly inside `<app_dir>/motor/whisper/` (zero writes to %APPDATA%,
  %LOCALAPPDATA%, %TEMP%, ~/.cache, or Windows Registry).
- Lazy on-demand installation of `whisper-cli.exe` (~8.7 MB) + single balanced model
  `ggml-small-q5_1.bin` (~181 MB) with atomic `.part` writes and zip-slip guards.
- Pure-ASCII relative CLI paths via `cwd=whisper_dir` so accented/Unicode user paths
  never break C/C++ argv handling on Windows.
- Clean 1-click `purge()` to recover ~190 MB anytime.
"""

import os
import re
import ssl
import sys
import html as html_lib
import time
import shutil
import hashlib
import zipfile
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple


_STRICT_SSL_CTX = ssl.create_default_context()
_USER_AGENT = "JOSFER-PRO/1.0 (Windows NT 10.0; Win64; x64)"

# Pinned official release + cryptographic SHA-256 digests (supply-chain integrity)
_WHISPER_ZIP_URL = (
    "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip"
)
_WHISPER_ZIP_SHA256 = "ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b"
_WHISPER_ZIP_MAX_BYTES = 50 * 1024 * 1024   # 50 MB hard cap
_WHISPER_EXTRACT_MAX_BYTES = 100 * 1024 * 1024  # 100 MB anti-ZipBomb cap

_MODEL_FILENAME = "ggml-small-q5_1.bin"
_MODEL_URL = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{_MODEL_FILENAME}"
_MODEL_SHA256 = "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"
_MODEL_MIN_BYTES = 100 * 1024 * 1024        # 100 MB floor
_MODEL_MAX_BYTES = 300 * 1024 * 1024        # 300 MB hard cap
_ZIP_MIN_BYTES = 1 * 1024 * 1024            # 1 MB floor

_TRUSTED_DL_HOST_SUFFIXES = (
    "github.com",
    "githubusercontent.com",
    "huggingface.co",
    "hf.co",
)
_REQUIRED_WHISPER_FILES = ("whisper-cli.exe", "whisper.dll", "ggml.dll", "ggml-base.dll")
_SAFE_BIN_BASENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:exe|dll)$")

_SUBTITLE_EXTS = (".vtt", ".srt", ".ttml", ".xml")
_TIMESTAMP_LINE_RE = re.compile(
    r"^(?P<start>(?:\d{1,3}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)\s*-->\s*(?P<end>(?:\d{1,3}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)"
)
# Only strip genuine VTT timestamps, cue markup tags, and ASS override blocks (preserve code/math `<` and `{}`)
_INLINE_TAG_RE = re.compile(
    r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}>|"
    r"</?(?:c(?:\.[^\s>]+)?|v(?:\s+[^>]*)?|i|b|u|ruby|rt|lang(?:\s+[^>]*)?|font(?:\s+[^>]*)?|span(?:\s+[^>]*)?|div(?:\s+[^>]*)?|p(?:\s+[^>]*)?|br\s*/?)>|"
    r"\{\\[^}]*\}",
    re.IGNORECASE,
)
_PROGRESS_RE = re.compile(r"progress\s*=\s*(\d{1,3})\s*%", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_VALID_LANGS = frozenset({"auto", "es", "en"})


class TranscriptionCancelled(Exception):
    """Raised immediately when the user cancels an active download or transcription."""


def _is_trusted_download_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower()
    if not host:
        return False
    return any(host == suf or host.endswith("." + suf) for suf in _TRUSTED_DL_HOST_SUFFIXES)


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP downgrades and redirects outside trusted GitHub/HuggingFace hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme.lower() != "https":
            raise urllib.error.URLError(f"Redirección insegura bloqueada: {parsed.scheme}")
        if not _is_trusted_download_host(parsed.hostname or ""):
            raise urllib.error.URLError(f"Host de redirección no autorizado: {parsed.hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def normalize_transcript_lang(lang: str) -> str:
    clean = (lang or "auto").strip().lower()
    return clean if clean in _VALID_LANGS else "auto"


def _parse_timestamp_seconds(raw: str) -> float:
    val = (raw or "").strip()
    if not val:
        return 0.0
    # Support TTML unit formats: 12.5s, 12500ms, 125000000t (10M ticks/s)
    unit_m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h|t)", val, re.IGNORECASE)
    if unit_m:
        num = float(unit_m.group(1))
        u = unit_m.group(2).lower()
        if u == "ms":
            return num / 1000.0
        if u == "s":
            return num
        if u == "m":
            return num * 60.0
        if u == "h":
            return num * 3600.0
        if u == "t":
            return num / 10_000_000.0

    parts = val.replace(",", ".").split(":")
    try:
        if len(parts) == 4:
            # SMPTE HH:MM:SS:FF
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        pass
    return 0.0


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"[{hrs:02d}:{mins:02d}:{secs:02d}]"
    return f"[{mins:02d}:{secs:02d}]"


def _norm_compare(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip().lower()


def _clean_caption_line(raw: str) -> str:
    text = _INLINE_TAG_RE.sub("", raw)
    text = html_lib.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    return _WHITESPACE_RE.sub(" ", text).strip()


def _trim_word_overlap(prev_text: str, new_text: str) -> str:
    """Trim overlapping word-boundary prefix when rolling captions repeat the tail of the previous cue."""
    prev_words = prev_text.split()
    new_words = new_text.split()
    if len(prev_words) < 2 or len(new_words) < 2:
        return new_text

    prev_low = [w.lower() for w in prev_words]
    new_low = [w.lower() for w in new_words]
    max_k = min(len(prev_low), len(new_low), 16)
    for k in range(max_k, 1, -1):
        if prev_low[-k:] == new_low[:k]:
            return " ".join(new_words[k:]).strip()
    return new_text


def _parse_cues_vtt_srt(content: str) -> List[Tuple[float, float, List[str]]]:
    """Parse VTT or SRT content into (start_sec, end_sec, cleaned_lines) cues."""
    cues: List[Tuple[float, float, List[str]]] = []
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue

        # Skip VTT headers / NOTE / STYLE / REGION blocks
        if line.upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            while i < n and lines[i].strip():
                i += 1
            continue

        m = _TIMESTAMP_LINE_RE.match(line)
        if not m:
            i += 1
            continue

        start_s = _parse_timestamp_seconds(m.group("start"))
        end_s = _parse_timestamp_seconds(m.group("end"))
        i += 1

        cue_lines: List[str] = []
        while i < n and lines[i].strip():
            cleaned = _clean_caption_line(lines[i])
            if cleaned:
                cue_lines.append(cleaned)
            i += 1

        if cue_lines:
            cues.append((start_s, end_s, cue_lines))

    return cues


def _parse_cues_ttml(content: str) -> List[Tuple[float, float, List[str]]]:
    """Fallback parser for TTML/XML captions."""
    cues: List[Tuple[float, float, List[str]]] = []
    for m in re.finditer(r"<p\b([^>]*)>(.*?)</p>", content, re.I | re.S):
        attrs, body = m.group(1), m.group(2)
        begin_m = re.search(r'begin=["\']([^"\']+)["\']', attrs, re.I)
        end_m = re.search(r'end=["\']([^"\']+)["\']', attrs, re.I)
        start_s = _parse_timestamp_seconds(begin_m.group(1)) if begin_m else 0.0
        end_s = _parse_timestamp_seconds(end_m.group(1)) if end_m else start_s
        cleaned = _clean_caption_line(re.sub(r"<br\s*/?>", " ", body, flags=re.I))
        if cleaned:
            cues.append((start_s, end_s, [cleaned]))
    return cues


def parse_subtitle_file_to_text(file_path: str, include_timestamps: bool = False) -> Tuple[str, int]:
    """
    Convert a .vtt/.srt/.ttml subtitle file into clean readable UTF-8 text.
    - Deduplicates rolling/progressive YouTube & TikTok auto-captions.
    - Collapses repeated identical lines (e.g. Whisper silence hallucinations).
    - Formats either natural paragraphs or `[MM:SS] ...` lines.
    Returns (formatted_text, segment_count).
    """
    if not file_path or not os.path.isfile(file_path):
        return "", 0

    with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
        raw_content = f.read()

    if not raw_content.strip():
        return "", 0

    low_ext = os.path.splitext(file_path)[1].lower()
    if low_ext in (".ttml", ".xml") or raw_content.lstrip().startswith("<?xml"):
        cues = _parse_cues_ttml(raw_content)
    else:
        cues = _parse_cues_vtt_srt(raw_content)

    if not cues:
        return "", 0

    # Deduplicate rolling lines while preserving timing
    segments: List[Tuple[float, float, str]] = []
    recent_norms: List[str] = []

    for start_s, end_s, cue_lines in cues:
        for raw_line in cue_lines:
            norm = _norm_compare(raw_line)
            if not norm:
                continue

            # Exact duplicate of last 2 emitted lines
            if recent_norms and norm in recent_norms[-2:]:
                continue

            if segments:
                prev_start, prev_end, prev_text = segments[-1]
                prev_norm = _norm_compare(prev_text)

                # Progressive extension of the exact same line (YouTube rolling VTT)
                if norm.startswith(prev_norm) and len(norm) > len(prev_norm):
                    segments[-1] = (prev_start, max(prev_end, end_s), raw_line)
                    recent_norms[-1] = norm
                    continue

                # Contained inside previous line (transition cue shrinking within short rolling window)
                if prev_norm.startswith(norm) and (start_s - prev_end) <= 3.0:
                    continue

                # Sliding word overlap between end of previous cue and start of new cue
                trimmed = _trim_word_overlap(prev_text, raw_line)
                if not trimmed:
                    continue
                trimmed_norm = _norm_compare(trimmed)
                if trimmed_norm in recent_norms[-2:]:
                    continue
                raw_line = trimmed
                norm = trimmed_norm

            segments.append((start_s, end_s, raw_line))
            recent_norms.append(norm)
            if len(recent_norms) > 6:
                recent_norms.pop(0)

    if not segments:
        return "", 0

    if include_timestamps:
        formatted_lines = [f"{_format_timestamp(start_s)} {text}" for start_s, _, text in segments]
        return "\n".join(formatted_lines).strip() + "\n", len(segments)

    # Natural paragraph grouping: break on long pause (>= 2.5s) or after ~450 chars at sentence boundary
    paragraphs: List[str] = []
    current_parts: List[str] = []
    current_len = 0
    prev_end_s = segments[0][0]

    for idx, (start_s, end_s, text) in enumerate(segments):
        pause = start_s - prev_end_s if idx > 0 else 0.0
        ends_sentence = bool(current_parts) and current_parts[-1].endswith((".", "!", "?", "…"))

        if current_parts and ((pause >= 2.5 and current_len >= 120) or (current_len >= 420 and ends_sentence) or current_len >= 680):
            paragraphs.append(" ".join(current_parts).strip())
            current_parts = []
            current_len = 0

        current_parts.append(text)
        current_len += len(text) + 1
        prev_end_s = max(end_s, start_s)

    if current_parts:
        paragraphs.append(" ".join(current_parts).strip())

    clean_output = "\n\n".join(p for p in paragraphs if p).strip()
    return (clean_output + "\n") if clean_output else "", len(segments)


def select_native_subtitle_lang(
    info_json: Dict[str, Any],
    preferred_lang: str = "auto",
) -> Tuple[Optional[str], bool]:
    """
    Inspect yt-dlp's JSON metadata (`subtitles`, `automatic_captions`, `language`)
    and pick the best native subtitle key WITHOUT grabbing machine-translated tracks.

    Returns (lang_key, is_auto) or (None, False) when no suitable native captions exist.
    """
    lang_pref = normalize_transcript_lang(preferred_lang)
    manual = {
        k: v for k, v in (info_json.get("subtitles") or {}).items()
        if v and k.lower() != "live_chat"
    }
    auto = {
        k: v for k, v in (info_json.get("automatic_captions") or {}).items()
        if v and k.lower() != "live_chat"
    }
    video_lang = (info_json.get("language") or "").strip().lower()

    def _matches_prefix(key: str, prefixes: Tuple[str, ...]) -> bool:
        low = key.lower()
        for p in prefixes:
            if low == p or low.startswith(p + "-") or low.startswith(p + "_"):
                return True
        return False

    def _find_in(mapping: Dict[str, Any], prefixes: Tuple[str, ...], orig_only: bool = False) -> Optional[str]:
        for k in mapping:
            low = k.lower()
            if low.endswith("-orig") and _matches_prefix(low[:-5], prefixes):
                return k
        if orig_only:
            return None
        for p in prefixes:
            for k in mapping:
                if k.lower() == p:
                    return k
        for k in mapping:
            if _matches_prefix(k, prefixes):
                return k
        return None

    has_orig_auto = any(k.lower().endswith("-orig") for k in auto)

    if lang_pref == "es":
        prefixes = ("es", "spa")
        hit = _find_in(manual, prefixes)
        if hit:
            return hit, False
        hit = _find_in(auto, prefixes, orig_only=has_orig_auto)
        if hit:
            return hit, True
        return None, False

    if lang_pref == "en":
        prefixes = ("en", "eng")
        hit = _find_in(manual, prefixes)
        if hit:
            return hit, False
        hit = _find_in(auto, prefixes, orig_only=has_orig_auto)
        if hit:
            return hit, True
        return None, False

    # lang_pref == "auto": strictly prefer original spoken language
    # 1. Explicit manual subtitles matching video_lang (highest human quality)
    if video_lang and manual:
        base_code = re.split(r"[-_]", video_lang)[0]
        v_prefixes = (video_lang, base_code) if base_code != video_lang else (video_lang,)
        if base_code == "es":
            v_prefixes = v_prefixes + ("spa",)
        elif base_code == "en":
            v_prefixes = v_prefixes + ("eng",)
        hit = _find_in(manual, v_prefixes)
        if hit:
            return hit, False

    # 2. Manual subtitles when video_lang wasn't declared (TikTok/Zoom/Vimeo)
    if manual:
        for pref_group in (("es", "spa"), ("en", "eng")):
            hit = _find_in(manual, pref_group)
            if hit:
                return hit, False
        if len(manual) <= 4:
            return next(iter(manual.keys())), False

    # 3. Auto-captions: ALWAYS trust explicit `-orig` track first (prevents wrong channel-default video_lang)
    if auto:
        for k in auto:
            if k.lower().endswith("-orig"):
                return k, True
        if video_lang:
            base_code = re.split(r"[-_]", video_lang)[0]
            v_prefixes = (video_lang, base_code) if base_code != video_lang else (video_lang,)
            if base_code == "es":
                v_prefixes = v_prefixes + ("spa",)
            elif base_code == "en":
                v_prefixes = v_prefixes + ("eng",)
            hit = _find_in(auto, v_prefixes)
            if hit:
                return hit, True
        if len(auto) <= 3:
            for pref_group in (("es", "spa"), ("en", "eng")):
                hit = _find_in(auto, pref_group)
                if hit:
                    return hit, True
            return next(iter(auto.keys())), True

    return None, False


def find_downloaded_subtitle(stage_dir: str) -> Optional[str]:
    """Return the first non-empty subtitle file downloaded into `stage_dir`."""
    if not stage_dir or not os.path.isdir(stage_dir):
        return None

    candidates: List[Tuple[int, str]] = []
    for fname in os.listdir(stage_dir):
        low = fname.lower()
        for rank, ext in enumerate(_SUBTITLE_EXTS):
            if low.endswith(ext):
                full_p = os.path.join(stage_dir, fname)
                if os.path.isfile(full_p) and os.path.getsize(full_p) > 0:
                    candidates.append((rank, full_p))
                break

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


class LocalTranscriber:
    """Manages on-demand local `whisper.cpp` installation, FFmpeg WAV prep, and transcription."""

    def __init__(self, app_dir: str, motor_dir: str, ffmpeg_bin: str):
        self.app_dir = os.path.abspath(app_dir)
        self.motor_dir = os.path.abspath(motor_dir)
        self.ffmpeg_bin = os.path.abspath(ffmpeg_bin)
        self.whisper_dir = os.path.join(self.motor_dir, "whisper")
        self.whisper_bin = os.path.join(self.whisper_dir, "whisper-cli.exe")
        self.models_dir = os.path.join(self.whisper_dir, "models")
        self.model_path = os.path.join(self.models_dir, _MODEL_FILENAME)

    def _dir_size_mb(self, path: str) -> float:
        if not os.path.isdir(path):
            return 0.0
        total = 0
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
        return round(total / (1024 * 1024), 1)

    def get_status(self) -> Dict[str, Any]:
        bin_ready = all(
            os.path.isfile(os.path.join(self.whisper_dir, req_f))
            for req_f in _REQUIRED_WHISPER_FILES
        )
        model_ready = os.path.isfile(self.model_path) and os.path.getsize(self.model_path) >= _MODEL_MIN_BYTES
        installed = bin_ready and model_ready
        size_mb = self._dir_size_mb(self.whisper_dir) if os.path.isdir(self.whisper_dir) else 0.0
        return {
            "installed": installed,
            "binary_ready": bin_ready,
            "model_ready": model_ready,
            "model_name": "Equilibrado (small-q5)",
            "size_mb": size_mb,
            "has_files": os.path.isdir(self.whisper_dir) and size_mb > 0.0,
        }

    def purge(self) -> Tuple[bool, str]:
        """Completely delete `motor/whisper/` to reclaim disk space without touching anything else."""
        if not os.path.isdir(self.whisper_dir):
            return True, "El motor IA local no estaba instalado (0 MB ocupados)."
        size_mb = self._dir_size_mb(self.whisper_dir)
        try:
            shutil.rmtree(self.whisper_dir)
            return True, f"Motor IA local eliminado ({size_mb:.1f} MB liberados)."
        except Exception as e:
            return False, f"No se pudo eliminar motor/whisper: {e}"

    def _download_file_atomic(
        self,
        *,
        url: str,
        dest_path: str,
        min_bytes: int,
        max_bytes: int,
        expected_sha256: str,
        progress_cb: Optional[Callable[[float, float, float], None]],
        is_cancelled: Callable[[], bool],
    ) -> None:
        parsed_u = urllib.parse.urlparse(url)
        if parsed_u.scheme.lower() != "https" or not _is_trusted_download_host(parsed_u.hostname or ""):
            raise RuntimeError("URL de descarga no autorizada.")

        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        tmp_path = dest_path + ".part"
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        opener = urllib.request.OpenerDirector()
        opener.add_handler(urllib.request.HTTPSHandler(context=_STRICT_SSL_CTX))
        opener.add_handler(_HttpsOnlyRedirectHandler())
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
        opener.add_handler(urllib.request.HTTPErrorProcessor())

        downloaded = 0
        expected_total = 0
        last_report = 0.0
        hasher = hashlib.sha256()

        try:
            with opener.open(req, timeout=30) as resp, open(tmp_path, "wb") as out_f:
                raw_len = resp.headers.get("Content-Length")
                if raw_len and raw_len.isdigit():
                    expected_total = int(raw_len)
                    if expected_total > max_bytes:
                        raise RuntimeError("El archivo remoto supera el límite de tamaño permitido.")

                while True:
                    if is_cancelled():
                        raise TranscriptionCancelled()
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise RuntimeError("La descarga excedió el tamaño máximo de seguridad.")
                    out_f.write(chunk)
                    hasher.update(chunk)

                    now = time.time()
                    if progress_cb and (now - last_report >= 0.15):
                        last_report = now
                        pct = (downloaded / expected_total * 100.0) if expected_total > 0 else 0.0
                        progress_cb(
                            min(99.0, pct),
                            downloaded / (1024 * 1024),
                            expected_total / (1024 * 1024) if expected_total > 0 else 0.0,
                        )

            if is_cancelled():
                raise TranscriptionCancelled()

            if downloaded < min_bytes or (expected_total > 0 and downloaded < expected_total):
                raise RuntimeError(
                    f"Descarga incompleta ({downloaded / (1024 * 1024):.1f} MB). Verifica tu conexión."
                )

            actual_sha256 = hasher.hexdigest().lower()
            if expected_sha256 and actual_sha256 != expected_sha256.lower():
                raise RuntimeError(
                    "Verificación criptográfica SHA-256 fallida. Archivo descartado por seguridad."
                )

            os.replace(tmp_path, dest_path)
            if progress_cb:
                final_mb = downloaded / (1024 * 1024)
                progress_cb(100.0, final_mb, final_mb)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def _extract_whisper_zip(self, zip_path: str) -> None:
        """Extract ONLY whisper-cli.exe, whisper.dll, and ggml*.dll flat into `motor/whisper/` (zip-slip & ZipBomb safe)."""
        os.makedirs(self.whisper_dir, exist_ok=True)
        whisper_root = os.path.realpath(self.whisper_dir)
        extracted_cli = False
        total_extracted = 0

        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                base = os.path.basename(member.filename)
                if not base or not _SAFE_BIN_BASENAME_RE.fullmatch(base):
                    continue
                low = base.lower()
                is_needed = (
                    low == "whisper-cli.exe"
                    or low == "whisper.dll"
                    or (low.startswith("ggml") and low.endswith(".dll"))
                )
                if not is_needed:
                    continue

                target_path = os.path.realpath(os.path.join(self.whisper_dir, base))
                if os.path.commonpath([whisper_root, target_path]) != whisper_root:
                    continue

                tmp_target = target_path + ".part"
                try:
                    with zf.open(member, "r") as src_f, open(tmp_target, "wb") as dst_f:
                        while True:
                            buf = src_f.read(256 * 1024)
                            if not buf:
                                break
                            total_extracted += len(buf)
                            if total_extracted > _WHISPER_EXTRACT_MAX_BYTES:
                                raise RuntimeError("El archivo ZIP excede el límite seguro de descompresión.")
                            dst_f.write(buf)
                    os.replace(tmp_target, target_path)
                except Exception:
                    if os.path.exists(tmp_target):
                        try:
                            os.remove(tmp_target)
                        except OSError:
                            pass
                    raise

                if low == "whisper-cli.exe":
                    extracted_cli = True

        if not extracted_cli or not all(
            os.path.isfile(os.path.join(self.whisper_dir, req_f))
            for req_f in _REQUIRED_WHISPER_FILES
        ):
            raise RuntimeError("El paquete oficial de whisper.cpp no contenía los binarios requeridos.")

    def ensure_ready(
        self,
        *,
        stage_dir: str,
        progress_cb: Optional[Callable[[str, float, str], None]],
        log_cb: Callable[[str, str], None],
        is_cancelled: Callable[[], bool],
    ) -> None:
        """Lazily install verified `whisper-cli.exe` (~8.7 MB) and `ggml-small-q5_1.bin` (~181 MB) inside `motor/whisper/`."""
        status = self.get_status()
        if status["installed"]:
            return

        if not status["binary_ready"]:
            if is_cancelled():
                raise TranscriptionCancelled()
            log_cb("Primera transcripción con IA local: descargando motor whisper.cpp verificado (~9 MB)...", "info")
            zip_stage = os.path.join(stage_dir, "whisper_bin.zip")

            def _bin_prog(pct: float, done_mb: float, total_mb: float) -> None:
                if progress_cb:
                    sz = f"{done_mb:.1f}/{total_mb:.1f} MB" if total_mb > 0 else f"{done_mb:.1f} MB"
                    progress_cb("Instalando motor de voz local (solo la 1.ª vez)...", pct, sz)

            self._download_file_atomic(
                url=_WHISPER_ZIP_URL,
                dest_path=zip_stage,
                min_bytes=_ZIP_MIN_BYTES,
                max_bytes=_WHISPER_ZIP_MAX_BYTES,
                expected_sha256=_WHISPER_ZIP_SHA256,
                progress_cb=_bin_prog,
                is_cancelled=is_cancelled,
            )
            try:
                self._extract_whisper_zip(zip_stage)
            finally:
                if os.path.exists(zip_stage):
                    try:
                        os.remove(zip_stage)
                    except OSError:
                        pass
            log_cb("Motor whisper-cli.exe verificado (SHA-256) e instalado en motor/whisper/.", "success")

        if not status["model_ready"]:
            if is_cancelled():
                raise TranscriptionCancelled()
            log_cb("Descargando modelo IA Equilibrado verificado (~181 MB, 100% local y solo la 1.ª vez)...", "info")

            def _model_prog(pct: float, done_mb: float, total_mb: float) -> None:
                if progress_cb:
                    sz = f"{done_mb:.1f}/{total_mb:.1f} MB" if total_mb > 0 else f"{done_mb:.1f} MB"
                    progress_cb("Descargando modelo IA local (solo la 1.ª vez)...", pct, sz)

            self._download_file_atomic(
                url=_MODEL_URL,
                dest_path=self.model_path,
                min_bytes=_MODEL_MIN_BYTES,
                max_bytes=_MODEL_MAX_BYTES,
                expected_sha256=_MODEL_SHA256,
                progress_cb=_model_prog,
                is_cancelled=is_cancelled,
            )
            log_cb("Modelo IA Equilibrado verificado (SHA-256) y listo en motor/whisper/models/.", "success")

    def extract_wav_16k(
        self,
        *,
        media_path: str,
        wav_path: str,
        env: Dict[str, str],
        register_proc: Callable[[Optional[subprocess.Popen]], bool],
        terminate_proc: Callable[[Optional[subprocess.Popen]], None],
        is_cancelled: Callable[[], bool],
    ) -> None:
        """Convert temporary media file into 16 kHz mono 16-bit PCM WAV for Whisper."""
        if not os.path.isfile(self.ffmpeg_bin):
            raise RuntimeError("No se encontró motor/ffmpeg.exe para preparar el audio.")
        if is_cancelled():
            raise TranscriptionCancelled()

        stage_dir = os.path.dirname(os.path.abspath(wav_path))
        try:
            in_arg = os.path.relpath(media_path, stage_dir)
        except ValueError:
            in_arg = media_path
        out_arg = os.path.basename(wav_path)

        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", in_arg,
            "-vn",
            "-ar", "16000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            out_arg,
        ]
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=stage_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creation_flags,
        )
        if not register_proc(proc):
            terminate_proc(proc)
            if proc.stdout:
                proc.stdout.close()
            raise TranscriptionCancelled()

        try:
            output, _ = proc.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            terminate_proc(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            raise RuntimeError("FFmpeg excedió el tiempo límite al preparar el audio (10 min).")
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            register_proc(None)

        if is_cancelled():
            raise TranscriptionCancelled()

        if proc.returncode != 0 or not os.path.isfile(wav_path) or os.path.getsize(wav_path) <= 44:
            low = (output or "").lower()
            if "does not contain any stream" in low or "matches no streams" in low:
                raise RuntimeError("Este video no contiene pista de audio para transcribir.")
            snippet = (output or "").strip().splitlines()[-1] if (output or "").strip() else f"código {proc.returncode}"
            raise RuntimeError(f"FFmpeg no pudo extraer el audio temporal: {snippet[:180]}")

    def transcribe_wav(
        self,
        *,
        wav_path: str,
        stage_dir: str,
        language: str,
        include_timestamps: bool,
        env: Dict[str, str],
        register_proc: Callable[[Optional[subprocess.Popen]], bool],
        terminate_proc: Callable[[Optional[subprocess.Popen]], None],
        progress_cb: Optional[Callable[[float], None]],
        is_cancelled: Callable[[], bool],
    ) -> Tuple[str, int]:
        """Run `whisper-cli.exe` using pure-ASCII relative paths from `cwd=whisper_dir`."""
        if not self.get_status()["installed"]:
            raise RuntimeError("Motor IA local no disponible en motor/whisper/.")
        if is_cancelled():
            raise TranscriptionCancelled()

        lang_code = normalize_transcript_lang(language)
        cpu_total = os.cpu_count() or 4
        threads = min(10, max(2, cpu_total // 2 if cpu_total >= 8 else cpu_total))

        rel_model = os.path.relpath(self.model_path, self.whisper_dir).replace("\\", "/")
        try:
            rel_wav = os.path.relpath(wav_path, self.whisper_dir).replace("\\", "/")
            out_prefix_abs = os.path.join(stage_dir, "whisper_out")
            rel_out_prefix = os.path.relpath(out_prefix_abs, self.whisper_dir).replace("\\", "/")
        except ValueError:
            rel_wav = wav_path
            out_prefix_abs = os.path.join(stage_dir, "whisper_out")
            rel_out_prefix = out_prefix_abs

        cmd = [
            self.whisper_bin,
            "-m", rel_model,
            "-f", rel_wav,
            "-l", lang_code,
            "-t", str(threads),
            "-pp",
            "-osrt",
            "-of", rel_out_prefix,
        ]
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=self.whisper_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creation_flags,
        )
        if not register_proc(proc):
            terminate_proc(proc)
            if proc.stdout:
                proc.stdout.close()
            raise TranscriptionCancelled()

        err_tail: List[str] = []

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if is_cancelled():
                    terminate_proc(proc)
                    break
                line = raw_line.strip()
                if not line:
                    continue
                m = _PROGRESS_RE.search(line)
                if m and progress_cb:
                    try:
                        pct = float(m.group(1))
                        progress_cb(min(99.0, max(0.0, pct)))
                    except ValueError:
                        pass
                elif "error" in line.lower() or "failed" in line.lower():
                    err_tail.append(line)
        except Exception:
            terminate_proc(proc)
            raise
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            try:
                if is_cancelled():
                    terminate_proc(proc)
                proc.wait(timeout=5)
            except Exception:
                terminate_proc(proc)
            register_proc(None)

        if is_cancelled():
            raise TranscriptionCancelled()

        srt_path = out_prefix_abs + ".srt"
        if proc.returncode != 0 or not os.path.isfile(srt_path):
            detail = err_tail[-1][:180] if err_tail else f"código {proc.returncode}"
            raise RuntimeError(f"Error al transcribir con Whisper local: {detail}")

        text, seg_count = parse_subtitle_file_to_text(srt_path, include_timestamps=include_timestamps)
        if not text.strip():
            raise RuntimeError("No se detectó voz hablada reconocible en el audio de este video.")
        return text, seg_count
