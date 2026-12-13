import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import requests

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .") or "video"


class DownloadManager:
    def __init__(self, db, on_update=None):
        self.db = db
        self.on_update = on_update
        self._cancel_flags = {}
        self._pause_flags = {}
        self._active_threads = {}
        self._lock = threading.Lock()
        self._sem_lock = threading.Lock()
        self._cur_parallel = self._read_parallel_limit()
        self._dl_sem = threading.Semaphore(self._cur_parallel)

    def _read_parallel_limit(self) -> int:
        try:
            return max(1, min(10, int(float(self.db.get_setting("parallel_downloads", "3")))))
        except Exception:
            return 3

    def _notify(self, dl_id: int):
        if self.on_update:
            self.on_update(dl_id)

    def enqueue(self, title: str, episode_name: str, season, episode, api_name: str, source_url: str, file_path: str, headers: dict, is_m3u8: bool, subtitle_url: str = None, subtitle_headers: dict = None):
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        sub_path = ""
        if subtitle_url:
            raw_ext = os.path.splitext(urllib.parse.urlparse(subtitle_url).path)[1].lower()
            sub_ext = raw_ext if raw_ext in (".srt", ".vtt", ".ass", ".ssa") else ".srt"
            sub_path = os.path.splitext(file_path)[0] + sub_ext
            threading.Thread(
                target=self._download_subtitle,
                args=(subtitle_url, sub_path, subtitle_headers if subtitle_headers is not None else headers),
                daemon=True,
            ).start()

        dl_id = self.db.add_download(
            title=title,
            episode_name=episode_name,
            season=season,
            episode=episode,
            api_name=api_name,
            source_url=source_url,
            file_path=file_path,
            headers=headers,
            is_m3u8=is_m3u8,
            subtitle_path=sub_path,
        )
        self.start(dl_id)
        return dl_id

    def _download_subtitle(self, url: str, dest: str, headers: dict):
        try:
            hdrs = {"User-Agent": USER_AGENT}
            for k, v in (headers or {}).items():
                if k.lower() not in ("range", "host") and v is not None:
                    hdrs[k] = v
            r = requests.get(url, headers=hdrs, timeout=20)
            if r.ok:
                with open(dest, "wb") as f:
                    f.write(r.content)
        except Exception:
            pass

    def start(self, dl_id: int):
        with self._lock:
            if dl_id in self._active_threads and self._active_threads[dl_id].is_alive():
                return
            self._cancel_flags[dl_id] = False
            self._pause_flags[dl_id] = False
            t = threading.Thread(target=self._run_download, args=(dl_id,), daemon=True)
            self._active_threads[dl_id] = t
            t.start()

    def pause(self, dl_id: int):
        self._pause_flags[dl_id] = True

    def cancel(self, dl_id: int):
        self._cancel_flags[dl_id] = True
        row = self.db.get_download(dl_id)
        if row and os.path.exists(row["file_path"]):
            try:
                os.remove(row["file_path"])
            except Exception:
                pass
        self.db.delete_download(dl_id)
        self._notify(dl_id)

    def _run_download(self, dl_id: int):
        row = self.db.get_download(dl_id)
        if not row:
            return
        with self._sem_lock:
            want_p = self._read_parallel_limit()
            if want_p != self._cur_parallel:
                self._cur_parallel = want_p
                self._dl_sem = threading.Semaphore(want_p)
            sem = self._dl_sem

        self.db.update_download(dl_id, status="queued", error_msg="")
        self._notify(dl_id)
        with sem:
            if self._cancel_flags.get(dl_id) or self._pause_flags.get(dl_id):
                return
            url = row["source_url"]
            dest = row["file_path"]
            headers = {"User-Agent": USER_AGENT, **json.loads(row["headers_json"] or "{}")}
            is_m3u8 = bool(row["is_m3u8"]) or ".m3u8" in url.lower()

            self.db.update_download(dl_id, status="downloading", error_msg="")
            self._notify(dl_id)

            try:
                if is_m3u8:
                    self._download_m3u8(dl_id, url, dest, headers)
                else:
                    self._download_direct(dl_id, url, dest, headers)
            except Exception as exc:
                if self._cancel_flags.get(dl_id):
                    return
                if self._pause_flags.get(dl_id):
                    self.db.update_download(dl_id, status="paused")
                else:
                    self.db.update_download(dl_id, status="failed", error_msg=str(exc))
                self._notify(dl_id)

    def _download_direct(self, dl_id: int, url: str, dest: str, headers: dict):
        existing = os.path.getsize(dest) if os.path.exists(dest) else 0
        req_headers = dict(headers)
        if existing > 0:
            req_headers["Range"] = f"bytes={existing}-"

        with requests.get(url, headers=req_headers, stream=True, timeout=30) as r:
            if r.status_code == 416 and existing > 0:
                self.db.update_download(dl_id, status="completed", progress=1.0, downloaded_bytes=existing, total_bytes=existing)
                self._notify(dl_id)
                return
            r.raise_for_status()
            mode = "ab" if (r.status_code == 206 and existing > 0) else "wb"
            if mode == "wb":
                existing = 0
            cl = int(r.headers.get("Content-Length") or 0)
            total = existing + cl if cl > 0 else 0
            done = existing
            last_ui = 0.0

            with open(dest, mode) as f:
                for chunk in r.iter_content(chunk_size=128 * 1024):
                    if self._cancel_flags.get(dl_id):
                        return
                    if self._pause_flags.get(dl_id):
                        self.db.update_download(dl_id, status="paused", downloaded_bytes=done, total_bytes=total, progress=(done / total if total else 0))
                        self._notify(dl_id)
                        return
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last_ui >= 0.4:
                        prog = min(1.0, done / total) if total > 0 else 0.0
                        self.db.update_download(dl_id, downloaded_bytes=done, total_bytes=total, progress=prog)
                        self._notify(dl_id)
                        last_ui = now

        self.db.update_download(dl_id, status="completed", progress=1.0, downloaded_bytes=done, total_bytes=done or total)
        self._notify(dl_id)

    def _download_m3u8(self, dl_id: int, url: str, dest: str, headers: dict):
        # Resolve playlist and download segments sequentially into .ts / .mp4 container
        r = requests.get(url, headers=headers, timeout=25)
        r.raise_for_status()
        text = r.text
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

        # Handle master playlist -> pick highest bandwidth variant
        if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
            best_bw = -1
            best_url = None
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                    m = re.search(r"BANDWIDTH=(\d+)", ln)
                    bw = int(m.group(1)) if m else 0
                    if bw >= best_bw:
                        best_bw = bw
                        best_url = urllib.parse.urljoin(url, lines[i + 1])
            if best_url:
                url = best_url
                r = requests.get(url, headers=headers, timeout=25)
                r.raise_for_status()
                lines = [ln.strip() for ln in r.text.splitlines() if ln.strip()]

        segments = [urllib.parse.urljoin(url, ln) for ln in lines if not ln.startswith("#")]
        if not segments:
            # Fallback to yt-dlp if encrypted/complex playlist
            cmd = ["yt-dlp", "-o", dest, url]
            for k, v in headers.items():
                cmd += ["--add-header", f"{k}:{v}"]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr[-300:] or "yt-dlp failed")
            size = os.path.getsize(dest) if os.path.exists(dest) else 0
            self.db.update_download(dl_id, status="completed", progress=1.0, downloaded_bytes=size, total_bytes=size)
            self._notify(dl_id)
            return

        done_bytes = 0
        total_segs = len(segments)
        last_ui = 0.0
        ts_dest = dest if dest.endswith(".ts") else os.path.splitext(dest)[0] + ".ts"
        with open(ts_dest, "wb") as f:
            for idx, seg_url in enumerate(segments):
                if self._cancel_flags.get(dl_id):
                    return
                if self._pause_flags.get(dl_id):
                    self.db.update_download(dl_id, status="paused", file_path=ts_dest, downloaded_bytes=done_bytes, progress=idx / total_segs)
                    self._notify(dl_id)
                    return
                sr = requests.get(seg_url, headers=headers, timeout=25)
                sr.raise_for_status()
                f.write(sr.content)
                done_bytes += len(sr.content)
                now = time.time()
                if now - last_ui >= 0.4 or idx == total_segs - 1:
                    self.db.update_download(dl_id, file_path=ts_dest, downloaded_bytes=done_bytes, progress=(idx + 1) / total_segs)
                    self._notify(dl_id)
                    last_ui = now

        self.db.update_download(dl_id, status="completed", file_path=ts_dest, progress=1.0, downloaded_bytes=done_bytes, total_bytes=done_bytes)
        self._notify(dl_id)
