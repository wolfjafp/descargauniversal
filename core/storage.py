"""
Thread-safe SQLite persistence layer for JOSFER PRO (stored in vault/josfer.db).
Persists user preferences across sessions (independent of ephemeral Edge profiles)
and stores structured download history for inspection and failed-item retries.
"""

import os
import time
import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, List


DEFAULT_SETTINGS: Dict[str, Any] = {
    "theme_mode": "auto",
    "cookie_source": "file",
    "destination": "",
    "category": "_ROOT_",
    "download_mode": "video",
    "quality": "best",
    "audio_only": False,
    "playlist": False,
    "subtitles": False,
    "embed_metadata": True,
    "transcript_lang": "auto",
    "transcript_timestamps": False,
}


_ENUM_SETTINGS: Dict[str, frozenset] = {
    "theme_mode": frozenset({"auto", "light", "dark"}),
    "cookie_source": frozenset({"file", "firefox", "edge", "chrome", "none"}),
    "download_mode": frozenset({"video", "audio", "transcript"}),
    "quality": frozenset({"best", "1080", "720"}),
    "transcript_lang": frozenset({"auto", "es", "en"}),
}

_STRING_MAX_LEN: Dict[str, int] = {
    "destination": 512,
    "category": 120,
}


class StorageManager:
    """Zero-dependency SQLite store using WAL mode inside `vault/josfer.db`."""

    def __init__(self, app_dir: str):
        self.app_dir = os.path.abspath(app_dir)
        vault_dir = os.path.join(self.app_dir, "vault")
        os.makedirs(vault_dir, exist_ok=True)
        self.db_path = os.path.join(vault_dir, "josfer.db")
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA secure_delete=ON;")
        return conn

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    is_zoom INTEGER NOT NULL DEFAULT 0,
                    output_dir TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_history_created
                ON history (created_at DESC);
                """
            )

    def get_settings(self) -> Dict[str, Any]:
        result = dict(DEFAULT_SETTINGS)
        saved_keys = set()
        with self._lock, self._session() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            for row in rows:
                k = row["key"]
                if k in result:
                    try:
                        result[k] = json.loads(row["value"])
                        saved_keys.add(k)
                    except Exception:
                        pass
        # Seamless migration for existing DBs that only stored legacy `audio_only`
        if "download_mode" not in saved_keys and result.get("audio_only"):
            result["download_mode"] = "audio"
        if result.get("download_mode") not in ("video", "audio", "transcript"):
            result["download_mode"] = "video"
        return result

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            return self.get_settings()

        now = time.time()
        allowed_updates = []
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            expected_type = type(DEFAULT_SETTINGS[k])
            if expected_type is bool:
                v = bool(v)
            elif expected_type is str:
                v = str(v).strip()
                if "\x00" in v:
                    continue
                if k in _ENUM_SETTINGS and v not in _ENUM_SETTINGS[k]:
                    continue
                max_len = _STRING_MAX_LEN.get(k, 64)
                if len(v) > max_len:
                    v = v[:max_len]
            allowed_updates.append((k, json.dumps(v), now))

        if allowed_updates:
            with self._lock, self._session() as conn:
                conn.executemany(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    allowed_updates,
                )

        return self.get_settings()

    def record_history(
        self,
        *,
        batch_id: str,
        url: str,
        title: str,
        status: str,
        is_zoom: bool,
        output_dir: str,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._lock, self._session() as conn:
            conn.execute(
                """
                INSERT INTO history (batch_id, url, title, status, is_zoom, output_dir, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    url,
                    (title or "")[:240],
                    status,
                    1 if is_zoom else 0,
                    output_dir,
                    (error or "")[:300],
                    now,
                ),
            )
            # Keep history compact (latest 300 entries)
            conn.execute(
                """
                DELETE FROM history
                WHERE id NOT IN (
                    SELECT id FROM history ORDER BY created_at DESC, id DESC LIMIT 300
                )
                """
            )

    def list_history(self, limit: int = 80) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with self._lock, self._session() as conn:
            rows = conn.execute(
                """
                SELECT id, batch_id, url, title, status, is_zoom, output_dir, error, created_at
                FROM history
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()

        items = []
        for r in rows:
            ts_str = time.strftime("%d/%m %H:%M", time.localtime(r["created_at"]))
            items.append(
                {
                    "id": r["id"],
                    "batch_id": r["batch_id"],
                    "url": r["url"],
                    "title": r["title"] or r["url"],
                    "status": r["status"],
                    "is_zoom": bool(r["is_zoom"]),
                    "output_dir": r["output_dir"],
                    "error": r["error"],
                    "created_at": r["created_at"],
                    "time_label": ts_str,
                }
            )
        return items

    def clear_history(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM history")
                conn.commit()
                # Physically compact SQLite pages AND truncate WAL so deleted titles/URLs leave zero slack traces
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                conn.close()
