import glob
import json
import os
import queue
import subprocess
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from db import DATA_DIR

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST_LIBS = os.path.join(BASE_DIR, "cs3-bridge", "dist", "libs")
D2J_LIBS = os.path.join(BASE_DIR, "tools", "dex-tools-v2.4", "lib")


class BridgeError(RuntimeError):
    pass


class BridgeClient:
    def __init__(self, db):
        self.db = db
        self._proc = None
        self._lock = threading.Lock()
        self._req_id = 0
        self._pending = {}
        self._extra_listeners = {}
        self._reader_thread = None
        self.recent_logs = deque(maxlen=300)

    def _classpath(self) -> str:
        jars = sorted(glob.glob(os.path.join(DIST_LIBS, "*.jar")))
        jars += sorted(glob.glob(os.path.join(D2J_LIBS, "*.jar")))
        if not jars:
            raise BridgeError("cs3-bridge JARs not built yet in cs3-bridge/dist/libs")
        return ":".join(jars)

    def _java_bin(self) -> str:
        bundled = os.path.join(BASE_DIR, "tools", "jdk-17", "bin", "java")
        return bundled if os.path.exists(bundled) else "java"

    def ensure_started(self):
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return
            cmd = [
                self._java_bin(),
                "-Xverify:none",
                "-Xmx512m",
                "-XX:+UseG1GC",
                "-Djava.net.preferIPv4Stack=true",
                f"-Dcloudstream.base.dir={BASE_DIR}",
                f"-Dcloudstream.data.dir={DATA_DIR}",
                "-cp",
                self._classpath(),
                "com.cloudstreamlinux.bridge.Cs3BridgeMainKt",
            ]
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
            self._reader_thread.start()
            threading.Thread(target=self._err_loop, daemon=True).start()

        # Push saved network bypass settings + saved repos into bridge
        try:
            self.apply_network_settings()
        except Exception:
            pass
        try:
            saved = self.db.list_repositories()
            self.call(
                "set_repositories",
                {
                    "repositories": [
                        {
                            "url": r.get("resolved_url") or r["url"],
                            "name": r["name"],
                            "description": r.get("description") or "",
                            "iconUrl": r.get("icon_url") or "",
                        }
                        for r in saved
                    ]
                },
                timeout=10,
            )
        except Exception:
            pass

        # Auto-load enabled plugins from DB in parallel
        paths = [p["file_path"] for p in self.db.list_plugins(enabled_only=True) if os.path.exists(p["file_path"])]
        if paths:
            def load_one(fp):
                try:
                    self.call("load_plugin", {"filePath": fp}, timeout=45)
                except Exception as exc:
                    print(f"[bridge] failed loading {fp}: {exc}")
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(load_one, paths))

    def sync_added_repos(self) -> int:
        """Pull any repositories added dynamically by meta-plugins like MegaProvider."""
        try:
            repos = self.call("get_repositories", {}, timeout=10) or []
            ignored = {"https://git.disroot.org/ayza/FStream/raw/branch/main/repo.json"}
            try:
                raw_ig = self.db.get_setting("ignored_repos", "")
                if raw_ig:
                    ignored.update(str(u).strip() for u in json.loads(raw_ig) if u)
            except Exception:
                pass
            existing = {r.get("resolved_url") or r["url"] for r in self.db.list_repositories()}
            existing.update(r["url"] for r in self.db.list_repositories())
            added = 0
            for r in repos:
                url = (r.get("url") or "").strip()
                if not url or url in existing or url in ignored or "disroot.org/ayza/FStream" in url:
                    continue
                self.db.upsert_repository(
                    url=url,
                    name=r.get("name") or url,
                    description=r.get("description") or "",
                    icon_url=r.get("iconUrl") or "",
                    resolved_url=url,
                )
                existing.add(url)
                added += 1
            return added
        except Exception:
            return 0

    def apply_network_settings(self):
        doh = self.db.get_setting("doh_provider", "none")
        gh_proxy = self.db.get_setting("github_proxy", "0") == "1"
        return self.call("set_network_settings", {"dohProvider": doh, "githubProxy": gh_proxy}, timeout=10)

    def _err_loop(self):
        proc = self._proc
        if not proc or not proc.stderr:
            return
        for line in proc.stderr:
            if line.strip():
                msg = f"[cs3-bridge] {line.rstrip()}"
                self.recent_logs.append(msg)
                print(msg)

    def _read_loop(self):
        proc = self._proc
        if not proc or not proc.stdout:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("event") == "extra_links":
                cb = self._extra_listeners.get(msg.get("reqId"))
                if cb:
                    try:
                        cb(msg.get("links") or [], msg.get("subtitles") or [])
                    except Exception:
                        pass
                continue
            req_id = msg.get("id")
            q = self._pending.pop(req_id, None)
            if q:
                q.put(msg)

    def call(self, method: str, params: dict = None, timeout: float = 45.0, on_extra=None):
        self.ensure_started()
        resp_q = queue.Queue(maxsize=1)
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            self._pending[req_id] = resp_q
            if on_extra:
                if len(self._extra_listeners) > 16:
                    self._extra_listeners.clear()
                self._extra_listeners[req_id] = on_extra
            payload = json.dumps({"id": req_id, "method": method, "params": params or {}}) + "\n"
            try:
                self._proc.stdin.write(payload)
                self._proc.stdin.flush()
            except Exception as exc:
                self._pending.pop(req_id, None)
                self._extra_listeners.pop(req_id, None)
                raise BridgeError(f"Bridge write failed: {exc}")

        try:
            msg = resp_q.get(timeout=timeout)
        except queue.Empty:
            self._pending.pop(req_id, None)
            self._extra_listeners.pop(req_id, None)
            raise BridgeError(f"Bridge timeout for {method}")

        if not msg.get("ok"):
            self._extra_listeners.pop(req_id, None)
            raise BridgeError(msg.get("error") or f"Bridge error in {method}")
        return msg.get("result")

    def stop(self):
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    self._proc.kill()
                self._proc = None
