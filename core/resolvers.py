"""
Modular Resolver Architecture for Custom Web Players & Universal Embedded Streams.
- Tier 0: Specialized encrypted player resolvers (HentaiLa, VeoHentai).
- Tier 3 Fallback: Universal HTML / Iframe / HLS / DASH / MP4 stream discovery
  for arbitrary websites not natively supported by yt-dlp, with optional cookie support.
"""

import re
import ssl
import html as html_lib
import json
import base64
import codecs
import socket
import hashlib
import ipaddress
import http.cookiejar
import urllib.error
import urllib.request
import urllib.parse
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Tuple


_STRICT_SSL_CTX = ssl.create_default_context()
_MAX_HTTP_BODY_BYTES = 5 * 1024 * 1024  # 5 MB safety cap against OOM
_MAX_EXPANDED_EPISODES = 250

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)

_KNOWN_EMBED_HOSTS = (
    "player.vimeo.com",
    "vimeo.com/video",
    "iframe.mediadelivery.net",
    "iframe.videodelivery.net",
    "cloudflarestream.com",
    "youtube.com/embed",
    "youtube-nocookie.com/embed",
    "fast.wistia.net",
    "fast.wistia.com",
    "loom.com/embed",
    "loom.com/share",
    "dailymotion.com/embed",
    "geo.dailymotion.com",
    "streamable.com",
    "drive.google.com/file",
    "rumble.com/embed",
    "ok.ru/videoembed",
    "vk.com/video_ext.php",
    "odysee.com/$/embed",
    "player.twitch.tv",
    "muse.ai/embed",
    "videos.sproutvideo.com",
    "play.vidyard.com",
    "bunnycdn.com",
    "b-cdn.net",
)

_DIRECT_MEDIA_RE = re.compile(
    r"""(?P<url>https?:(?:\\/|/){2}[^"'<>\s)\]]+\.(?:m3u8|mpd|mp4|webm)(?:\?[^"'<>\s)\]]*)?)""",
    re.IGNORECASE,
)


def _is_public_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip)
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def is_safe_public_http_url(url: str, resolve_dns: bool = True) -> bool:
    """Validate strictly http/https URL targeting a public non-loopback/non-LAN host."""
    if not url or not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or clean.startswith("-") or any(ord(c) < 32 or c == "\x7f" for c in clean):
        return False
    try:
        parsed = urllib.parse.urlparse(clean)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        return False
    # Fast literal-IP check before DNS
    try:
        if not _is_public_ip(host):
            return False
        return True
    except Exception:
        pass
    if not resolve_dns:
        return True
    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            if not _is_public_ip(addr):
                return False
        return True
    except Exception:
        return False


def _matches_embed_host(candidate_url: str) -> bool:
    """Match parsed hostname (+ optional path prefix) against _KNOWN_EMBED_HOSTS (never raw substring)."""
    try:
        parsed = urllib.parse.urlparse(candidate_url)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if not host:
        return False
    for entry in _KNOWN_EMBED_HOSTS:
        if "/" in entry:
            e_host, e_path = entry.split("/", 1)
            if (host == e_host or host.endswith("." + e_host)) and path.startswith("/" + e_path):
                return True
        else:
            if host == entry or host.endswith("." + entry):
                return True
    return False


class _SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block non-HTTP schemes, HTTPS->HTTP downgrades, SSRF private-IP hops, and cross-origin cookie leaks."""

    def __init__(self, origin_host: str):
        super().__init__()
        self._origin_host = (origin_host or "").lower()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_parsed = urllib.parse.urlparse(req.full_url)
        new_parsed = urllib.parse.urlparse(newurl)
        if new_parsed.scheme.lower() not in ("http", "https"):
            raise urllib.error.URLError("Esquema de redirección no permitido.")
        if old_parsed.scheme.lower() == "https" and new_parsed.scheme.lower() != "https":
            raise urllib.error.URLError("Degradación HTTPS->HTTP bloqueada.")
        if not is_safe_public_http_url(newurl, resolve_dns=True):
            raise urllib.error.URLError("Destino de redirección privado o no permitido.")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_host = (new_parsed.hostname or "").lower()
            if self._origin_host and new_host != self._origin_host and not new_host.endswith("." + self._origin_host):
                new_req.remove_header("Cookie")
                new_req.remove_header("Authorization")
        return new_req


def _http_fetch(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    timeout: int = 12,
    cookie_file: Optional[str] = None,
) -> str:
    """
    Fetch URL text strictly over verified TLS (`_STRICT_SSL_CTX`) with SSRF protection,
    no File/FTP/Data handlers, bounded response size (5 MB), and origin-scoped cookies.
    """
    if not is_safe_public_http_url(url, resolve_dns=True):
        raise urllib.error.URLError("URL bloqueada por validación de seguridad (esquema o destino privado).")

    req_headers = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if headers:
        req_headers.update(headers)

    origin_host = (urllib.parse.urlparse(url).hostname or "").lower()

    # Build minimal OpenerDirector (explicitly excludes FileHandler, FTPHandler, DataHandler)
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler(context=_STRICT_SSL_CTX))
    opener.add_handler(_SafeHttpRedirectHandler(origin_host))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())

    if cookie_file:
        try:
            jar = http.cookiejar.MozillaCookieJar()
            jar.load(cookie_file, ignore_discard=True, ignore_expires=False)
            opener.add_handler(urllib.request.HTTPCookieProcessor(jar))
        except Exception:
            pass

    req = urllib.request.Request(url, data=data, headers=req_headers)
    with opener.open(req, timeout=timeout) as resp:
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_HTTP_BODY_BYTES:
                chunks.append(chunk[: _MAX_HTTP_BODY_BYTES - (total - len(chunk))])
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")


def _extract_page_meta(page_html: str) -> Tuple[str, str]:
    """Extract cleaned <title> and og:image from any HTML document."""
    title = ""
    title_m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.I | re.S)
    if title_m:
        title = re.sub(r"\s+", " ", html_lib.unescape(title_m.group(1))).strip()

    thumbnail = ""
    og_img = re.search(
        r'<meta[^>]+(?:property|name)=[\'"]og:image[\'"][^>]+content=[\'"]([^\'"]+)[\'"]',
        page_html,
        re.I,
    ) or re.search(
        r'<meta[^>]+content=[\'"]([^\'"]+)[\'"][^>]+(?:property|name)=[\'"]og:image[\'"]',
        page_html,
        re.I,
    )
    if og_img:
        thumbnail = html_lib.unescape(og_img.group(1).strip())

    return title, thumbnail


def _dedupe_links(matches: List[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for ep in matches:
        clean = ep.rstrip("/")
        if clean not in seen:
            seen.add(clean)
            unique.append(clean)
    return unique


def _check_dns(host: str, port: int) -> bool:
    try:
        socket.getaddrinfo(host, port)
        return True
    except socket.gaierror:
        return False


def check_stream_health(stream_url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[bool, str]:
    """Fast pre-flight URL safety, DNS & HLS playlist segment host check."""
    if not is_safe_public_http_url(stream_url, resolve_dns=False):
        return False, "La URL del stream devuelta por la web de origen no es válida o no está permitida."
    try:
        parsed = urllib.parse.urlparse(stream_url)
        host = parsed.hostname
        if not host:
            return False, "La URL del stream no contiene un servidor válido."

        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not _check_dns(host, port):
            return False, f"El servidor de video ({host}) no existe o su dominio ha expirado en la web original."

        if ".m3u8" in parsed.path.lower():
            content = _http_fetch(stream_url, headers=headers, timeout=5)
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                sub_url = urllib.parse.urljoin(stream_url, line)
                if any(ext in sub_url.lower() for ext in (".m3u8", ".txt", ".html")):
                    sub_content = _http_fetch(sub_url, headers=headers, timeout=5)
                    for sub_line in sub_content.splitlines():
                        sub_line = sub_line.strip()
                        if not sub_line or sub_line.startswith("#"):
                            continue
                        seg_url = urllib.parse.urljoin(sub_url, sub_line)
                        seg_parsed = urllib.parse.urlparse(seg_url)
                        seg_host = seg_parsed.hostname
                        if seg_host:
                            seg_port = seg_parsed.port or (443 if seg_parsed.scheme == "https" else 80)
                            if not _check_dns(seg_host, seg_port):
                                return (
                                    False,
                                    f"El servidor CDN del video ({seg_host}) fue dado de baja o ha expirado en la web de origen.",
                                )
                        break
                break
    except Exception:
        pass
    return True, ""


def discover_embedded_stream(url: str, cookie_file: Optional[str] = None, _depth: int = 0) -> Optional[Dict[str, Any]]:
    """
    Universal Tier-3 fallback for arbitrary websites where yt-dlp's generic extractor
    fails: inspects page HTML (with user's isolated cookies if provided) for known video
    embed iframes, OpenGraph/JSON-LD video URLs, <video>/<source> tags, HLS/DASH/MP4
    streams inside player scripts, or 1-hop custom player iframes.
    """
    try:
        page_html = _http_fetch(url, headers={"Referer": url}, timeout=12, cookie_file=cookie_file)
    except Exception:
        return None

    title, thumbnail = _extract_page_meta(page_html)
    parsed_origin = urllib.parse.urlparse(url)
    origin_referer = f"{parsed_origin.scheme}://{parsed_origin.netloc}/" if parsed_origin.netloc else url

    def _normalize_candidate(raw_src: str) -> str:
        cleaned = html_lib.unescape(raw_src.strip())
        cleaned = cleaned.replace("\\/", "/").replace("\\u0026", "&").replace("\\u003d", "=")
        if cleaned.startswith("//"):
            cleaned = f"{parsed_origin.scheme or 'https'}:{cleaned}"
        elif not cleaned.lower().startswith(("http://", "https://")):
            cleaned = urllib.parse.urljoin(url, cleaned)
        return cleaned

    # 1. Known third-party video embed iframes (Vimeo, Bunny, Cloudflare Stream, Wistia, Loom, YouTube, etc.)
    generic_iframes: List[str] = []
    for m in re.finditer(r'<iframe[^>]+(?:src|data-src)=["\']([^"\']+)["\']', page_html, re.I):
        cand = _normalize_candidate(m.group(1))
        low = cand.lower()
        if _matches_embed_host(cand) and is_safe_public_http_url(cand, resolve_dns=False):
            return {
                "resolved": True,
                "stream_url": cand,
                "title": title or None,
                "thumbnail": thumbnail,
                "duration": "--:--",
                "extra_args": [
                    "--referer", url,
                    "--impersonate", "chrome:windows-10",
                ],
            }
        if (
            _depth == 0
            and is_safe_public_http_url(cand, resolve_dns=False)
            and any(tok in low for tok in ("embed", "player", "video", "stream", "watch"))
            and not any(ad in low for ad in ("doubleclick", "ads", "recaptcha", "captcha", "analytics", "facebook.com/plugins"))
        ):
            generic_iframes.append(cand)

    # 2. Direct <video> / <source> / og:video / JSON-LD contentUrl
    direct_patterns = (
        r'<meta[^>]+property=[\'"]og:video(?::secure_url|:url)?[\'"][^>]+content=[\'"]([^\'"]+)[\'"]',
        r'"contentUrl"\s*:\s*"([^"]+)"',
        r'<(?:video|source)[^>]+src=["\']([^"\']+)["\']',
    )
    for pat in direct_patterns:
        for m in re.finditer(pat, page_html, re.I):
            cand = _normalize_candidate(m.group(1))
            low = cand.lower()
            if is_safe_public_http_url(cand, resolve_dns=False) and any(
                ext in low for ext in (".m3u8", ".mpd", ".mp4", ".webm", "vimeo", "youtube", "stream")
            ):
                return {
                    "resolved": True,
                    "stream_url": cand,
                    "title": title or None,
                    "thumbnail": thumbnail,
                    "duration": "--:--",
                    "extra_args": [
                        "--referer", origin_referer,
                        "--impersonate", "chrome:windows-10",
                    ],
                }

    # 3. Direct HLS (.m3u8) / DASH (.mpd) / MP4 / WebM URLs inside inline JS player configs
    candidates: List[str] = []
    for m in _DIRECT_MEDIA_RE.finditer(page_html):
        cand = _normalize_candidate(m.group("url"))
        low = cand.lower()
        if not is_safe_public_http_url(cand, resolve_dns=False):
            continue
        if any(skip in low for skip in ("doubleclick", "googlesyndication", "analytics", "poster", "thumb", "sprite", "preview")):
            continue
        candidates.append(cand)

    if candidates:
        candidates.sort(key=lambda u: (0 if ".m3u8" in u.lower() else (1 if ".mpd" in u.lower() else 2)))
        return {
            "resolved": True,
            "stream_url": candidates[0],
            "title": title or None,
            "thumbnail": thumbnail,
            "duration": "--:--",
            "extra_args": [
                "--referer", url,
                "--impersonate", "chrome:windows-10",
            ],
        }

    # 4. 1-hop follow into custom video-player iframes (NEVER forward cookies cross-origin!)
    if _depth == 0:
        origin_host = (parsed_origin.hostname or "").lower()
        for iframe_url in generic_iframes[:2]:
            iframe_host = (urllib.parse.urlparse(iframe_url).hostname or "").lower()
            same_origin = bool(origin_host and (iframe_host == origin_host or iframe_host.endswith("." + origin_host)))
            nested = discover_embedded_stream(
                iframe_url,
                cookie_file=cookie_file if same_origin else None,
                _depth=1,
            )
            if nested and nested.get("resolved"):
                if title and not nested.get("title"):
                    nested["title"] = title
                if thumbnail and not nested.get("thumbnail"):
                    nested["thumbnail"] = thumbnail
                return nested

    return None


class BaseResolver(ABC):
    """Base class for custom domain/player stream resolvers."""

    DOMAINS: Tuple[str, ...] = ()

    def can_handle(self, url: str) -> bool:
        try:
            domain = (urllib.parse.urlparse(url).hostname or "").lower()
            return any(domain == d or domain.endswith("." + d) for d in self.DOMAINS)
        except Exception:
            return False

    def expand_series(self, url: str) -> Optional[List[str]]:
        return None

    @abstractmethod
    def resolve(self, url: str) -> Optional[Dict[str, Any]]:
        pass


class HentaiLaResolver(BaseResolver):
    """Resolver for hentaila.tv / hentaila.com / hentaila.net."""

    DOMAINS = ("hentaila.tv", "hentaila.com", "hentaila.net")
    _EPISODE_RE = re.compile(
        r'href=["\'](https?://hentaila\.[a-z]+/ver/[^"\'/]+/episodio-[0-9]+[^"\'?]*)["\']',
        re.IGNORECASE,
    )

    def _scrape_episodes(self, page_html: str) -> List[str]:
        return _dedupe_links(self._EPISODE_RE.findall(page_html))

    def expand_series(self, url: str) -> Optional[List[str]]:
        parsed = urllib.parse.urlparse(url)
        if "/ver/" not in parsed.path or "/episodio-" in parsed.path:
            return None
        try:
            page_html = _http_fetch(url, headers={"Referer": "https://hentaila.tv/"}, timeout=8)
            return self._scrape_episodes(page_html) or None
        except Exception:
            return None

    def resolve(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            page_html = _http_fetch(url, headers={"Referer": "https://hentaila.tv/"}, timeout=12)
            raw_title, thumbnail = _extract_page_meta(page_html)
            title = re.split(r"[-—]\s*Hentaila", raw_title, flags=re.I)[0].strip() or "Video"

            iframe_m = re.search(
                r'<iframe[^>]+src=["\']([^"\']*player-logic/player\.php[^"\']*)["\']', page_html, re.I
            ) or re.search(r'<iframe[^>]+src=["\']([^"\']*player\.php[^"\']*)["\']', page_html, re.I)

            if not iframe_m:
                unique_eps = self._scrape_episodes(page_html)
                if unique_eps:
                    first_res = self.resolve(unique_eps[0])
                    if first_res and first_res.get("resolved"):
                        first_res["episodes"] = unique_eps
                        return first_res
                return None

            player_url = iframe_m.group(1)
            if player_url.startswith("//"):
                player_url = "https:" + player_url
            if not is_safe_public_http_url(player_url, resolve_dns=False):
                return None

            player_html = _http_fetch(player_url, headers={"Referer": url}, timeout=12)
            token_m = re.search(
                r'<meta[^>]+name=["\']x-secure-token["\'][^>]+content=["\']([^"\']+)["\']',
                player_html,
                re.I,
            )
            if not token_m:
                return None

            raw = token_m.group(1).replace("sha512-", "")
            for _ in range(3):
                raw = codecs.decode(raw, "rot_13")
                raw = base64.b64decode(raw).decode("utf-8")
            config = json.loads(raw)

            uri = config.get("uri") or "//hentaila.tv/wp-content/plugins/player-logic/"
            if uri.startswith("//"):
                uri = "https:" + uri
            api_url = urllib.parse.urljoin(uri, "api.php")
            api_host = (urllib.parse.urlparse(api_url).hostname or "").lower()
            if not any(api_host == d or api_host.endswith("." + d) for d in self.DOMAINS):
                return None

            post_data = urllib.parse.urlencode(
                {"action": "zarat_get_data_player_ajax", "a": config.get("en"), "b": config.get("iv")}
            ).encode("utf-8")

            api_text = _http_fetch(
                api_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Origin": "https://hentaila.tv",
                    "Referer": player_url,
                },
                data=post_data,
                timeout=12,
            )
            sources = json.loads(api_text).get("data", {}).get("sources", [])
            stream_url = sources[0].get("src") if sources else None
            if not stream_url or not is_safe_public_http_url(stream_url, resolve_dns=False):
                return None

            is_healthy, health_err = check_stream_health(stream_url, {"Referer": "https://hentaila.tv/"})
            if not is_healthy:
                return {"resolved": False, "error": health_err, "title": title, "thumbnail": thumbnail, "stream_url": stream_url}

            return {
                "resolved": True,
                "stream_url": stream_url,
                "title": title,
                "thumbnail": thumbnail,
                "duration": "--:--",
                "extra_args": [
                    "--add-header", "Referer:https://hentaila.tv/",
                    "--add-header", f"User-Agent:{_DEFAULT_USER_AGENT}",
                ],
            }
        except Exception:
            return None


class VeoHentaiResolver(BaseResolver):
    """Resolver for veohentai.com and hentaiplayer.com."""

    DOMAINS = ("veohentai.com", "hentaiplayer.com")
    _EPISODE_RE = re.compile(
        r'href=["\'](https?://veohentai\.com/ver/[^"\'/]+/episodio-[0-9]+[^"\'?]*)["\']',
        re.IGNORECASE,
    )

    def _scrape_episodes(self, page_html: str) -> List[str]:
        return _dedupe_links(self._EPISODE_RE.findall(page_html))

    def expand_series(self, url: str) -> Optional[List[str]]:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if "veohentai.com" not in host or "/ver/" not in parsed.path or "/episodio-" in parsed.path:
            return None
        try:
            page_html = _http_fetch(url, headers={"Referer": "https://veohentai.com/"}, timeout=8)
            return self._scrape_episodes(page_html) or None
        except Exception:
            return None

    def resolve(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            target_player_url = url
            title = "Video"
            thumbnail = ""

            if "veohentai.com" in url.lower():
                page_html = _http_fetch(url, headers={"Referer": "https://veohentai.com/"}, timeout=12)
                raw_title, thumbnail = _extract_page_meta(page_html)
                clean_t = re.split(r"[-—]\s*Ver\s*Hentai", raw_title, flags=re.I)[0].strip()
                title = re.sub(r"^Ver\s+", "", clean_t, flags=re.I).strip() or "Video"

                ifr_m = re.search(r'<iframe[^>]+src=["\']([^"\']*hentaiplayer\.com/v/[^"\']*)["\']', page_html, re.I)
                if not ifr_m:
                    unique_eps = self._scrape_episodes(page_html)
                    if unique_eps:
                        first_res = self.resolve(unique_eps[0])
                        if first_res and first_res.get("resolved"):
                            first_res["episodes"] = unique_eps
                            return first_res
                    return None
                target_player_url = ifr_m.group(1)
                tp_host = (urllib.parse.urlparse(target_player_url).hostname or "").lower()
                if tp_host != "hentaiplayer.com" and not tp_host.endswith(".hentaiplayer.com"):
                    return None

            wrapper_html = _http_fetch(target_player_url, headers={"Referer": "https://veohentai.com/"}, timeout=12)
            li_m = re.search(r'data-id=["\'](/player\.php\?[^"\']+)["\']', wrapper_html)
            if not li_m:
                return None

            player_php_url = urllib.parse.urljoin("https://hentaiplayer.com/", li_m.group(1))
            player_html = _http_fetch(player_php_url, headers={"Referer": target_player_url}, timeout=12)

            pv_m = re.search(r"window\._pV\s*=\s*(\{.*?\});", player_html)
            core_m = re.search(r'src=["\'](player-core-v2\.php\?[^"\']+)["\']', player_html)
            if not pv_m or not core_m:
                return None

            pv = dict(re.findall(r'([a-zA-Z0-9_]+)\s*:\s*["\']([^"\']*)["\']', pv_m.group(1)))
            core_url = urllib.parse.urljoin("https://hentaiplayer.com/", core_m.group(1))
            core_js = _http_fetch(core_url, headers={"Referer": player_php_url}, timeout=12)

            m_sc = re.search(r"var _[a-zA-Z0-9]+\s*=\s*['\"]([0-9a-f]{8}\.[0-9a-f]{16})['\"];", core_js)
            m_rid = re.search(r"var _[a-zA-Z0-9]+\s*=\s*['\"]([0-9a-f]{16})['\"];", core_js)
            getters = re.findall(r"return d\.getElementById\(['\"]([^'\"]+)['\"]\)", core_js)
            if not m_sc or not m_rid or len(getters) < 5:
                return None

            p_values = []
            for gid in getters[:4]:
                tag_m = re.search(rf'<[^>]+id=["\']{re.escape(gid)}["\'][^>]*>', player_html)
                val = ""
                if tag_m:
                    tag = tag_m.group(0)
                    d_val = re.search(r'data-[0-9a-f]+=[\'"]([^\'"]+)[\'"]', tag)
                    v_attr = re.search(r'value=[\'"]([^\'"]+)[\'"]', tag)
                    val = d_val.group(1) if d_val else (v_attr.group(1) if v_attr else "")
                if not val:
                    inner = re.search(
                        rf'<template[^>]+id=["\']{re.escape(gid)}["\'][^>]*>(?:<[^>]+>)?([0-9a-f]{{8}})',
                        player_html,
                    )
                    val = inner.group(1) if inner else ""
                p_values.append(val)

            tag_ts = re.search(rf'<[^>]+id=["\']{re.escape(getters[4])}["\'][^>]*>', player_html)
            m_ts = re.search(r'data-[0-9a-f]+=[\'"]([0-9]+)[\'"]', tag_ts.group(0)) if tag_ts else None
            if not m_ts:
                return None
            ts = m_ts.group(1)

            pow_challenge = "".join(p_values) + ts
            pow_sol = "0"
            for n in range(10_000_000):
                nonce_hex = hex(n)[2:]
                digest = hashlib.sha256((pow_challenge + nonce_hex).encode("utf-8")).digest()
                if digest[0] == 0 and digest[1] == 0:
                    pow_sol = nonce_hex
                    break

            fp_data = {
                "t": 2200, "mm": [[150, 250, 100]], "tm": [], "cl": [], "kp": [], "sc": [], "i": 1,
                "mc": 1, "tc": 0, "cc": 0, "kc": 0,
                "b": {
                    "w": "ANGLE", "v": "Google", "sw": 1920, "sh": 1080, "aw": 1920, "ah": 1040,
                    "cd": 24, "pd": 24, "tz": 300, "hc": 12, "dm": 8, "pl": "Win32",
                    "lang": "es", "langs": "es", "dpr": 1, "ww": 1080, "wh": 920,
                    "touch": False, "pdf": True, "fonts": 10,
                },
            }
            fp_b64 = base64.b64encode(json.dumps(fp_data).encode("utf-8")).decode("utf-8")

            params = urllib.parse.urlencode(
                {
                    "vid": pv.get("vid"), "c": pv.get("ct"),
                    "p1": p_values[0], "p2": p_values[1], "p3": p_values[2], "p4": p_values[3],
                    "t": ts, "sc": m_sc.group(1), "rid": m_rid.group(1), "fp": fp_b64, "df": "",
                    "pow": pow_sol, "pid": pv.get("pid", ""), "st": pv.get("st", ""),
                }
            )
            api_text = _http_fetch(
                "https://hentaiplayer.com/get-video-url-v2.php?" + params,
                headers={"Referer": player_php_url, "X-Requested-With": "XMLHttpRequest"},
                timeout=10,
            )
            video_url = json.loads(api_text).get("url")
            if not video_url or not is_safe_public_http_url(video_url, resolve_dns=False):
                return None

            is_healthy, health_err = check_stream_health(video_url)
            if not is_healthy:
                return {"resolved": False, "error": health_err, "title": title, "thumbnail": thumbnail, "stream_url": video_url}

            return {
                "resolved": True,
                "stream_url": video_url,
                "title": title,
                "thumbnail": thumbnail,
                "duration": "--:--",
                "extra_args": [
                    "--impersonate", "chrome:windows-10",
                    "--referer", "https://hentaiplayer.com/",
                ],
            }
        except Exception:
            return None


_RESOLVERS: List[BaseResolver] = [
    HentaiLaResolver(),
    VeoHentaiResolver(),
]


def resolve_stream_url(url: str) -> Dict[str, Any]:
    clean_url = (url or "").strip()
    if not clean_url:
        return {"resolved": False, "stream_url": "", "extra_args": []}

    for resolver in _RESOLVERS:
        try:
            if resolver.can_handle(clean_url):
                res = resolver.resolve(clean_url)
                if res and (res.get("resolved") or res.get("error")):
                    return res
        except Exception:
            pass

    return {
        "resolved": False,
        "stream_url": clean_url,
        "title": None,
        "thumbnail": None,
        "duration": None,
        "extra_args": [],
    }


def expand_single_url(url: str) -> List[str]:
    clean_url = (url or "").strip()
    if not clean_url:
        return []

    for resolver in _RESOLVERS:
        try:
            if resolver.can_handle(clean_url):
                eps = resolver.expand_series(clean_url)
                if eps:
                    return eps[:_MAX_EXPANDED_EPISODES]
        except Exception:
            pass

    return [clean_url]
