import json
import os
import sqlite3
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_storage_dirs() -> tuple:
    env_dir = (os.environ.get("CLOUDSTREAM_DATA_DIR") or "").strip()
    if env_dir:
        return (
            env_dir,
            os.path.expanduser(os.environ.get("CLOUDSTREAM_DOWNLOADS_DIR") or os.path.join(env_dir, "downloads")),
            os.path.join(env_dir, "backups"),
        )
    local_data = os.path.join(BASE_DIR, "data")
    is_system = BASE_DIR.startswith(("/opt/", "/usr/"))
    if not is_system and ((os.path.isdir(local_data) and os.access(local_data, os.W_OK)) or os.access(BASE_DIR, os.W_OK)):
        return local_data, os.path.join(BASE_DIR, "downloads"), os.path.join(BASE_DIR, "backups")
    xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    data_dir = os.path.join(xdg_data, "cloudstream-linux")
    dl_dir = os.path.join(os.path.expanduser("~"), "Downloads", "CloudStream")
    bk_dir = os.path.join(data_dir, "backups")
    return data_dir, dl_dir, bk_dir


DATA_DIR, DOWNLOADS_DIR, BACKUPS_DIR = _resolve_storage_dirs()
DB_PATH = os.path.join(DATA_DIR, "cloudstream.db")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(DOWNLOADS_DIR, exist_ok=True)
os.makedirs(BACKUPS_DIR, exist_ok=True)


class AppDB:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            cur = self.conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS repositories (
                    url TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT,
                    icon_url TEXT,
                    resolved_url TEXT,
                    added_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS installed_plugins (
                    file_path TEXT PRIMARY KEY,
                    internal_name TEXT NOT NULL,
                    name TEXT NOT NULL,
                    repo_url TEXT,
                    plugin_url TEXT,
                    version INTEGER DEFAULT 1,
                    enabled INTEGER DEFAULT 1,
                    metadata_json TEXT,
                    installed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS library_items (
                    unique_url TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    api_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    poster_url TEXT,
                    media_type TEXT,
                    watch_type INTEGER NOT NULL DEFAULT 4,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watch_history (
                    unique_url TEXT NOT NULL,
                    episode_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    episode_name TEXT,
                    season INTEGER,
                    episode INTEGER,
                    position_sec REAL DEFAULT 0,
                    duration_sec REAL DEFAULT 0,
                    api_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    poster_url TEXT,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (unique_url, episode_key)
                );
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    episode_name TEXT,
                    season INTEGER,
                    episode INTEGER,
                    api_name TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    subtitle_path TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress REAL DEFAULT 0,
                    total_bytes INTEGER DEFAULT 0,
                    downloaded_bytes INTEGER DEFAULT 0,
                    headers_json TEXT DEFAULT '{}',
                    is_m3u8 INTEGER DEFAULT 0,
                    error_msg TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS search_history (
                    query TEXT PRIMARY KEY,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )
            self.conn.commit()

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row and row["value"] is not None else default

    def set_setting(self, key: str, value: str):
        with self._lock:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.conn.commit()

    def list_repositories(self):
        with self._lock:
            rows = self.conn.execute("SELECT * FROM repositories ORDER BY added_at DESC").fetchall()
            return [dict(r) for r in rows]

    def upsert_repository(self, url: str, name: str, description: str = "", icon_url: str = "", resolved_url: str = ""):
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO repositories (url, name, description, icon_url, resolved_url, added_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    name=excluded.name, description=excluded.description,
                    icon_url=excluded.icon_url, resolved_url=excluded.resolved_url
                """,
                (url, name, description or "", icon_url or "", resolved_url or url, int(time.time())),
            )
            self.conn.commit()

    def delete_repository(self, url: str):
        with self._lock:
            self.conn.execute("DELETE FROM repositories WHERE url = ?", (url,))
            self.conn.commit()

    def list_plugins(self, enabled_only: bool = False):
        with self._lock:
            q = "SELECT * FROM installed_plugins"
            if enabled_only:
                q += " WHERE enabled = 1"
            q += " ORDER BY installed_at DESC"
            return [dict(r) for r in self.conn.execute(q).fetchall()]

    def upsert_plugin(self, file_path: str, internal_name: str, name: str, repo_url: str = "", plugin_url: str = "", version: int = 1, metadata: dict = None):
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO installed_plugins (file_path, internal_name, name, repo_url, plugin_url, version, enabled, metadata_json, installed_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    internal_name=excluded.internal_name, name=excluded.name,
                    repo_url=excluded.repo_url, plugin_url=excluded.plugin_url,
                    version=excluded.version, metadata_json=excluded.metadata_json
                """,
                (file_path, internal_name, name, repo_url, plugin_url, version, json.dumps(metadata or {}), int(time.time())),
            )
            self.conn.commit()

    def set_plugin_enabled(self, file_path: str, enabled: bool):
        with self._lock:
            self.conn.execute("UPDATE installed_plugins SET enabled = ? WHERE file_path = ?", (1 if enabled else 0, file_path))
            self.conn.commit()

    def delete_plugin(self, file_path: str):
        with self._lock:
            self.conn.execute("DELETE FROM installed_plugins WHERE file_path = ?", (file_path,))
            self.conn.commit()

    def set_library_watch_type(self, unique_url: str, title: str, api_name: str, url: str, poster_url: str, media_type: str, watch_type: int):
        with self._lock:
            if watch_type == 5:  # NONE
                self.conn.execute("DELETE FROM library_items WHERE unique_url = ?", (unique_url,))
            else:
                self.conn.execute(
                    """
                    INSERT INTO library_items (unique_url, title, api_name, url, poster_url, media_type, watch_type, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(unique_url) DO UPDATE SET
                        title=excluded.title, poster_url=excluded.poster_url,
                        media_type=excluded.media_type, watch_type=excluded.watch_type, updated_at=excluded.updated_at
                    """,
                    (unique_url, title, api_name, url, poster_url or "", media_type or "", watch_type, int(time.time())),
                )
            self.conn.commit()

    def get_library_watch_type(self, unique_url: str) -> int:
        with self._lock:
            row = self.conn.execute("SELECT watch_type FROM library_items WHERE unique_url = ?", (unique_url,)).fetchone()
            return int(row["watch_type"]) if row else 5

    def list_library(self, watch_type: int = None):
        with self._lock:
            if watch_type is None:
                rows = self.conn.execute("SELECT * FROM library_items ORDER BY updated_at DESC").fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM library_items WHERE watch_type = ? ORDER BY updated_at DESC", (watch_type,)).fetchall()
            return [dict(r) for r in rows]

    def save_watch_progress(self, unique_url: str, episode_key: str, title: str, episode_name: str, season, episode, position_sec: float, duration_sec: float, api_name: str, url: str, poster_url: str):
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO watch_history (unique_url, episode_key, title, episode_name, season, episode, position_sec, duration_sec, api_name, url, poster_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(unique_url, episode_key) DO UPDATE SET
                    episode_name=excluded.episode_name, position_sec=excluded.position_sec,
                    duration_sec=excluded.duration_sec, updated_at=excluded.updated_at
                """,
                (unique_url, episode_key, title, episode_name or "", season, episode, position_sec, duration_sec, api_name, url, poster_url or "", int(time.time())),
            )
            self.conn.commit()

    def get_watch_progress(self, unique_url: str):
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM watch_history WHERE unique_url = ? ORDER BY updated_at DESC", (unique_url,)
            ).fetchall()
            return [dict(r) for r in rows]

    def list_continue_watching(self, limit: int = 30):
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM watch_history w1
                WHERE updated_at = (
                    SELECT MAX(updated_at) FROM watch_history w2 WHERE w2.unique_url = w1.unique_url
                )
                ORDER BY updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_watch_history(self, unique_url: str):
        with self._lock:
            self.conn.execute("DELETE FROM watch_history WHERE unique_url = ?", (unique_url,))
            self.conn.commit()

    def clear_watch_history(self):
        with self._lock:
            self.conn.execute("DELETE FROM watch_history")
            self.conn.commit()

    def get_library_counts(self) -> dict:
        with self._lock:
            cw = self.conn.execute("SELECT COUNT(DISTINCT unique_url) FROM watch_history").fetchone()[0]
            rows = self.conn.execute("SELECT watch_type, COUNT(*) FROM library_items GROUP BY watch_type").fetchall()
            counts = {"continue": int(cw)}
            for wt, cnt in rows:
                counts[int(wt)] = int(cnt)
            return counts

    def add_download(self, title: str, episode_name: str, season, episode, api_name: str, source_url: str, file_path: str, headers: dict, is_m3u8: bool, subtitle_path: str = None) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO downloads (title, episode_name, season, episode, api_name, source_url, file_path, subtitle_path, status, headers_json, is_m3u8, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (title, episode_name or "", season, episode, api_name, source_url, file_path, subtitle_path or "", json.dumps(headers or {}), 1 if is_m3u8 else 0, int(time.time())),
            )
            self.conn.commit()
            return cur.lastrowid

    def update_download(self, dl_id: int, **fields):
        if not fields:
            return
        with self._lock:
            keys = ", ".join(f"{k} = ?" for k in fields.keys())
            vals = list(fields.values()) + [dl_id]
            self.conn.execute(f"UPDATE downloads SET {keys} WHERE id = ?", vals)
            self.conn.commit()

    def list_downloads(self):
        with self._lock:
            rows = self.conn.execute("SELECT * FROM downloads ORDER BY created_at DESC").fetchall()
            return [dict(r) for r in rows]

    def get_download(self, dl_id: int):
        with self._lock:
            row = self.conn.execute("SELECT * FROM downloads WHERE id = ?", (dl_id,)).fetchone()
            return dict(row) if row else None

    def delete_download(self, dl_id: int):
        with self._lock:
            self.conn.execute("DELETE FROM downloads WHERE id = ?", (dl_id,))
            self.conn.commit()

    def add_search_history(self, query: str, max_items: int = 25):
        q = (query or "").strip()
        if not q:
            return
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO search_history (query, updated_at) VALUES (?, ?)
                ON CONFLICT(query) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (q, time.time()),
            )
            self.conn.execute(
                """
                DELETE FROM search_history WHERE query NOT IN (
                    SELECT query FROM search_history ORDER BY updated_at DESC LIMIT ?
                )
                """,
                (max_items,),
            )
            self.conn.commit()

    def list_search_history(self, limit: int = 20):
        with self._lock:
            rows = self.conn.execute(
                "SELECT query, updated_at FROM search_history ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_search_history(self, query: str):
        with self._lock:
            self.conn.execute("DELETE FROM search_history WHERE query = ?", (query,))
            self.conn.commit()

    def clear_search_history(self):
        with self._lock:
            self.conn.execute("DELETE FROM search_history")
            self.conn.commit()

    def export_backup_dict(self) -> dict:
        with self._lock:
            repos = [dict(r) for r in self.conn.execute("SELECT url, name, description, icon_url, resolved_url, added_at FROM repositories").fetchall()]
            plugins = [dict(r) for r in self.conn.execute("SELECT internal_name, name, repo_url, plugin_url, version, enabled, metadata_json FROM installed_plugins").fetchall()]
            library = [dict(r) for r in self.conn.execute("SELECT unique_url, title, api_name, url, poster_url, media_type, watch_type, updated_at FROM library_items").fetchall()]
            history = [dict(r) for r in self.conn.execute("SELECT unique_url, episode_key, title, episode_name, season, episode, position_sec, duration_sec, api_name, url, poster_url, updated_at FROM watch_history").fetchall()]
            settings = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM settings").fetchall()}
            searches = [dict(r) for r in self.conn.execute("SELECT query, updated_at FROM search_history").fetchall()]
            return {
                "format": "cloudstream-linux-backup-v1",
                "exported_at": int(time.time()),
                "repositories": repos,
                "plugins": plugins,
                "library_items": library,
                "watch_history": history,
                "settings": settings,
                "search_history": searches,
            }

    def import_backup_dict(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("Invalid backup file")
        counts = {"repositories": 0, "library_items": 0, "watch_history": 0, "settings": 0}
        now_ts = int(time.time())
        with self._lock:
            for r in (data.get("repositories") or []):
                if not r.get("url"):
                    continue
                self.conn.execute(
                    """
                    INSERT INTO repositories (url, name, description, icon_url, resolved_url, added_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET name=excluded.name, description=excluded.description, icon_url=excluded.icon_url, resolved_url=excluded.resolved_url
                    """,
                    (r["url"], r.get("name") or r["url"], r.get("description") or "", r.get("icon_url") or "", r.get("resolved_url") or r["url"], int(r.get("added_at") or now_ts)),
                )
                counts["repositories"] += 1
            for it in (data.get("library_items") or []):
                if not it.get("unique_url"):
                    continue
                self.conn.execute(
                    """
                    INSERT INTO library_items (unique_url, title, api_name, url, poster_url, media_type, watch_type, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(unique_url) DO UPDATE SET watch_type=excluded.watch_type, updated_at=excluded.updated_at
                    """,
                    (it["unique_url"], it.get("title") or "", it.get("api_name") or "", it.get("url") or "", it.get("poster_url") or "", it.get("media_type") or "", int(it.get("watch_type", 5)), int(it.get("updated_at") or now_ts)),
                )
                counts["library_items"] += 1
            for h in (data.get("watch_history") or []):
                if not h.get("unique_url") or not h.get("episode_key"):
                    continue
                self.conn.execute(
                    """
                    INSERT INTO watch_history (unique_url, episode_key, title, episode_name, season, episode, position_sec, duration_sec, api_name, url, poster_url, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(unique_url, episode_key) DO UPDATE SET position_sec=excluded.position_sec, updated_at=excluded.updated_at
                    """,
                    (h["unique_url"], h["episode_key"], h.get("title") or "", h.get("episode_name") or "", h.get("season"), h.get("episode"), float(h.get("position_sec") or 0), float(h.get("duration_sec") or 0), h.get("api_name") or "", h.get("url") or "", h.get("poster_url") or "", int(h.get("updated_at") or now_ts)),
                )
                counts["watch_history"] += 1
            for k, v in (data.get("settings") or {}).items():
                self.conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(k), str(v)),
                )
                counts["settings"] += 1
            for s in (data.get("search_history") or []):
                q = (s.get("query") or "").strip()
                if q:
                    self.conn.execute(
                        "INSERT INTO search_history (query, updated_at) VALUES (?, ?) ON CONFLICT(query) DO NOTHING",
                        (q, int(s.get("updated_at") or now_ts)),
                    )
            self.conn.commit()
        return counts
