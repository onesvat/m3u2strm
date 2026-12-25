import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .media import MEDIA_EXTENSIONS, atomic_write, digest, media_exists


def allowed_hours(value, current=None):
    if not value:
        return True
    start, end = (int(part) for part in value.split("-"))
    if not 0 <= start <= 23 or not 0 <= end <= 24:
        raise ValueError("Saat aralığı HH-HH biçiminde olmalı.")
    hour = time.localtime().tm_hour if current is None else current
    return (start == end or start <= hour < end) if start <= end else (hour >= start or hour < end)


class Deferred(Exception):
    pass


class Downloads:
    def __init__(self, settings, provider, available, on_done):
        self.settings = settings
        self.provider = provider
        self.available = available
        self.on_done = on_done
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.jobs = {}
        self.history = []
        self.cooldown = {}
        self.current = None
        self.state = "Bekliyor" if settings.downloads else "Kapalı"

    def sync(self, jobs):
        with self.lock:
            self.jobs = {job[0]: job for job in jobs} if self.settings.downloads else {}
        self.wake.set()

    def snapshot(self):
        with self.lock:
            current = dict(self.current) if self.current else None
            return {
                "enabled": self.settings.downloads, "state": self.state, "current": current,
                "queue": [job[3] for job in self.jobs.values()
                          if not current or job[0] != current["key"]],
                "history": list(self.history),
            }

    def worker(self):
        while not self.stop.is_set():
            with self.lock:
                job = next((job for key, job in self.jobs.items()
                            if self.cooldown.get(key, 0) < time.monotonic()), None)
            if not job:
                self.wake.wait(10)
                self.wake.clear()
                continue
            key, path, url, name = job
            result = None
            try:
                self.check(key, path, preflight=True)
                if not media_exists(path):
                    self.transfer(key, path, url, name)
                result = "Tamamlandı"
                with self.lock:
                    self.jobs.pop(key, None)
                    self.cooldown.pop(key, None)
                self.on_done(name)
            except Deferred as error:
                self.state = str(error)
                self.cooldown[key] = time.monotonic() + 30
            except (requests.RequestException, OSError, ValueError):
                result = "İndirme başarısız"
                self.cooldown[key] = time.monotonic() + 300
            finally:
                with self.lock:
                    if result:
                        self.state = result
                        self.history.insert(0, {"name": name, "result": result, "time": int(time.time())})
                        del self.history[30:]
                    self.current = None

    def check(self, key, path, *, preflight=False):
        with self.lock:
            active = key in self.jobs
        if self.stop.is_set() or not active:
            raise Deferred("İndirme duraklatıldı")
        if not allowed_hours(self.settings.download_hours):
            raise Deferred("İndirme saatini bekliyor")
        if shutil.disk_usage(path.parent).free < self.settings.download_min_free_gb * 1024**3:
            raise Deferred("Disk alanı yetersiz")
        reason = self.available(preflight)
        if reason:
            raise Deferred(reason)

    def transfer(self, key, strm, url, name):
        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix not in MEDIA_EXTENSIONS:
            raise ValueError("İndirme dosya türü desteklenmiyor.")
        target = strm.with_suffix(suffix)
        part = target.with_name(target.name + ".part")
        identity = part.with_name(part.name + ".json")
        if any(path.is_symlink() for path in (part, identity, target)):
            raise ValueError("İndirme yolunda sembolik bağlantı var.")
        url_hash = digest(url.encode())
        previous = {}
        if part.is_file() and identity.is_file():
            try:
                previous = json.loads(identity.read_text())
                if not isinstance(previous, dict):
                    previous = {}
            except (ValueError, OSError):
                pass
        validator = previous.get("validator")
        offset = part.stat().st_size if previous.get("url") == url_hash and validator and part.is_file() else 0
        headers = {"Accept-Encoding": "identity", "User-Agent": self.settings.user_agent}
        if offset:
            headers.update({"Range": f"bytes={offset}-", "If-Range": validator})
        with self.provider.connection, requests.get(url, headers=headers, stream=True, timeout=(10, 20)) as response:
            response.raise_for_status()
            if response.status_code not in (200, 206) or response.headers.get(
                "Content-Type", ""
            ).lower().startswith(("text/", "application/json", "application/xml")):
                raise ValueError("Sağlayıcı medya dosyası döndürmedi.")
            current_validator = response.headers.get("ETag") or response.headers.get("Last-Modified")
            if current_validator and current_validator.startswith("W/"):
                current_validator = response.headers.get("Last-Modified")
            if response.status_code == 206:
                content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if not offset or not content_range or int(content_range[1]) != offset or current_validator != validator:
                    identity.unlink(missing_ok=True)
                    raise ValueError("İndirme devam noktası uyuşmuyor.")
                total = int(content_range[3])
            else:
                offset = 0
                total = int(response.headers.get("Content-Length") or 0)
                # Invalidate previous resume metadata before truncating the file.
                identity.unlink(missing_ok=True)
            start = last_check = time.monotonic()
            downloaded = offset
            with part.open("ab" if offset else "wb") as file:
                atomic_write(identity, json.dumps({"url": url_hash, "validator": current_validator}).encode())
                for chunk in response.iter_content(1024 * 1024):
                    if self.stop.is_set():
                        raise Deferred("İndirme duraklatıldı")
                    if not chunk:
                        continue
                    file.write(chunk)
                    downloaded += len(chunk)
                    with self.lock:
                        self.state = "İndiriliyor"
                        self.current = {"key": key, "name": name, "downloaded": downloaded, "total": total}
                    elapsed = time.monotonic() - start
                    if self.settings.download_speed_kbps:
                        delays = (downloaded - offset) / (self.settings.download_speed_kbps * 1024) - elapsed
                        if self.stop.wait(max(0, delays)):
                            raise Deferred("İndirme duraklatıldı")
                    if time.monotonic() - last_check >= 10:
                        self.check(key, strm)
                        last_check = time.monotonic()
                file.flush()
                os.fsync(file.fileno())
            if not downloaded or (total and downloaded != total):
                raise ValueError("Medya dosyası eksik.")
            self.check(key, strm)
            if not target.exists():
                os.link(part, target)
            part.unlink(missing_ok=True)
            identity.unlink(missing_ok=True)
