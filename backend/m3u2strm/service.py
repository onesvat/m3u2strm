import logging
import threading
from collections import deque
from pathlib import Path
from queue import Empty, Queue

import requests

from . import epg
from .catalog import Catalog, now
from .downloads import Downloads, allowed_hours
from .media import Output, atomic_write
from .xtream import ProviderError, Xtream

logger = logging.getLogger(__name__)


class Service:
    def __init__(self, settings, provider=None):
        self.settings = settings
        self.catalog = Catalog(settings.config_dir / "catalog.db", settings)
        self.provider = provider or Xtream(settings)
        self.output = Output(self.catalog, settings, self.provider)
        self.downloads = Downloads(settings, self.provider, self.download_blocked, self.download_done)
        self.sync_wake = threading.Event()
        self.stop = threading.Event()
        self.provider_tasks = Queue()
        self.threads = []
        self.flags = threading.Lock()
        self.pending = set()
        self.scan_failures = deque(maxlen=100)
        self.xml_path = settings.config_dir / "provider-guide.xml"
        self.download_completions = Queue()

    def start(self):
        self.catalog.refresh_visibility()
        targets = [self.local_worker, self.provider_worker]
        if self.settings.downloads:
            targets.append(self.downloads.worker)
        for target in targets:
            thread = threading.Thread(target=target, name=target.__name__, daemon=True)
            thread.start()
            self.threads.append(thread)
        if self.settings.downloads:
            self.sync_wake.set()

    def close(self):
        self.stop.set()
        self.downloads.stop.set()
        self.downloads.wake.set()
        self.sync_wake.set()
        self.provider_tasks.put(None)
        for thread in self.threads:
            thread.join(timeout=1)

    def enqueue(self, job):
        with self.flags:
            if job in self.pending:
                return False
            self.pending.add(job)
            self.provider_tasks.put(job)
            return True

    def event(self, message):
        events = self.catalog.state("events", [])
        events.insert(0, {"time": now(), "message": self.provider.scrub(message)})
        self.catalog.set_state("events", events[:20])

    def status(self):
        result = self.catalog.status()
        with self.flags:
            pending = sorted(self.pending)
        problems = [result[field] for field in ("refresh_error", "sync_error") if result[field]]
        # A provider without a guide is normal; losing a guide that used to work is not.
        if result["epg_error"] and self.xml_path.is_file():
            problems.append(result["epg_error"])
        if not self.provider.configured:
            problems.insert(0, "Xtream ayarları eksik.")
        elif not result["last_catalog"]:
            problems.insert(0, "Katalog henüz yenilenmedi.")
        elif self.stale(result["last_catalog"]):
            hours = (now() - result["last_catalog"]) // 3600
            problems.insert(0, f"Katalog {hours} saattir yenilenmedi.")
        if any(not thread.is_alive() for thread in self.threads) and not self.stop.is_set():
            problems.insert(0, "Arka plan işi durdu, uygulamayı yeniden başlat.")
        expires = result["account"].get("expires")
        if expires and expires - now() <= 30 * 86400:
            problems.append("Xtream aboneliği sona erdi." if expires <= now() else "Xtream aboneliği 30 gün içinde sona erecek.")
        return {
            **result, "configured": self.provider.configured, "ok": not problems,
            "problems": problems, "provider_jobs": pending, "automatic_refresh": bool(self.settings.refresh_minutes),
            "downloads_enabled": self.settings.downloads,
        }

    def stale(self, last_catalog):
        if not self.settings.refresh_minutes:
            return False
        limit = max(3 * self.settings.refresh_minutes * 60, 2 * 3600)
        if self.settings.refresh_hours:
            limit += 86400
        return now() - last_catalog > limit

    def failed(self, field, message, error):
        """Report an unexpected error. Reporting must never end the worker that calls it."""
        logger.error("%s %s: %s", message, type(error).__name__, self.provider.scrub(str(error)))
        try:
            self.catalog.set_state(field, message)
            self.event(message)
        except Exception as cause:
            logger.error("The error could not be saved. %s", type(cause).__name__)

    def first_refresh(self, interval):
        """Catch up soon after a restart instead of waiting for a full interval."""
        last = self.catalog.state("last_catalog")
        return min(now() + interval, max(now(), last + interval)) if last else now() + interval

    def provider_worker(self):
        interval = self.settings.refresh_minutes * 60
        try:
            deadline = self.first_refresh(interval)
        except Exception as error:
            deadline = now() + interval
            self.failed("refresh_error", "Katalog durumu okunamadı.", error)
        while not self.stop.is_set():
            try:
                job = self.provider_tasks.get(timeout=1)
            except Empty:
                if interval and now() >= deadline:
                    deadline = now() + interval
                    if allowed_hours(self.settings.refresh_hours) and self.provider.configured:
                        self.enqueue("scheduled")
                continue
            if job is None:
                break
            try:
                if job in {"refresh", "scheduled"}:
                    self.refresh(scheduled=job == "scheduled")
                else:
                    kind, identifier = job.split(":")
                    if kind == "movie":
                        self.catalog.save_movie(job, self.provider.movie(identifier))
                    else:
                        info, episodes = self.provider.series(identifier)
                        self.catalog.save_series(job, info, episodes)
                    self.sync_wake.set()
            except ProviderError as error:
                self.failed("refresh_error", str(error), error)
            except Exception as error:
                self.failed("refresh_error", "Katalog işlemi tamamlanamadı.", error)
            finally:
                with self.flags:
                    self.pending.discard(job)

    def refresh(self, scheduled=False):
        account = self.provider.account()
        self.catalog.set_state("account", account)
        fresh = self.catalog.listing(self.provider.listing())
        self.catalog.set_state("refresh_error", None)
        self.event("Xtream kataloğu güncellendi.")
        if fresh:
            self.event(f"Yeni kategori: {', '.join(fresh[:10])}")
        self.expiry_notice(account)
        self.update_epg()
        self.sync_wake.set()

        self.scan_failures.clear()
        for movie in self.catalog.selected_movies_needing_details():
            if self.stop.is_set() or (scheduled and not allowed_hours(self.settings.refresh_hours)):
                break
            try:
                self.catalog.save_movie(movie["key"], self.provider.movie(movie["provider_id"]))
            except ProviderError as error:
                self.scan_failures.append(str(error))
                if len(self.scan_failures) >= 5:
                    break
        if len(self.scan_failures) >= 5:
            self.sync_wake.set()
            self.catalog.set_state("refresh_error", "Bazı film detayları alınamadı.")
            return
        attempted = set()
        while not self.stop.is_set():
            if scheduled and not allowed_hours(self.settings.refresh_hours):
                break
            batch = self.catalog.candidates(
                50, sweep_age=int(self.settings.full_sweep_hours * 3600), skip=attempted,
                selected_age=(self.settings.selected_recheck_hours * 3600)
                if self.settings.selected_recheck_hours else None,
            )
            if not batch:
                break
            for row in batch:
                if self.stop.is_set() or (scheduled and not allowed_hours(self.settings.refresh_hours)):
                    break
                key = row["key"]
                attempted.add(key)
                try:
                    info, episodes = self.provider.series(row["provider_id"])
                    self.catalog.save_series(key, info, episodes)
                except ProviderError as error:
                    self.catalog.defer_series(key)
                    self.scan_failures.append(str(error))
                if len(self.scan_failures) >= 5:
                    break
            self.sync_wake.set()
            if len(self.scan_failures) >= 5:
                break
        if self.scan_failures:
            self.catalog.set_state("refresh_error", "Bazı başlık detayları alınamadı. Son başarılı kayıtlar korundu.")
        if attempted:
            self.event("Dizi bölümleri güncellendi." if not self.scan_failures else "Dizi taraması eksik tamamlandı.")

    def update_epg(self):
        try:
            source = self.provider.request(xml=True)
            guide = epg.parse(source)
            if guide.find("programme") is None:
                raise ValueError("Xtream rehberinde program yok.")
            atomic_write(self.xml_path, source, mode=0o600)
            self.catalog.set_state("epg_error", None)
        except (ProviderError, OSError, ValueError, SyntaxError):
            if self.xml_path.is_file():
                self.catalog.set_state("epg_error", "Xtream rehberi alınamadı. Önceki rehber kullanılıyor.")
            else:
                self.catalog.set_state("epg_error", "Xtream rehberi yok veya okunamadı.")

    def channel_guide(self, channel):
        primary = None
        secondary = None
        mapping = {}
        try:
            if self.xml_path.is_file():
                primary = epg.parse(self.xml_path.read_bytes())
        except (OSError, ValueError, SyntaxError):
            pass
        try:
            secondary, mapping = epg.fallback(self.settings)
        except (OSError, ValueError, SyntaxError):
            pass
        guide, _ = epg.generate([channel], primary, secondary, mapping)
        return epg.upcoming(epg.parse(guide), epg.channel_id(channel), now())

    def local_worker(self):
        while not self.stop.is_set():
            if not self.sync_wake.wait(1):
                continue
            self.sync_wake.clear()
            if self.stop.wait(0.3):
                break
            self.sync_wake.clear()
            try:
                source = epg.parse(self.xml_path.read_bytes()) if self.xml_path.is_file() else None
                changes = self.output.run(source, self.downloads.sync)
                completed = []
                while not self.download_completions.empty():
                    completed.append(self.download_completions.get_nowait())
                if changes or completed:
                    self.notify(changes, completed)
            except Exception as error:
                self.failed("sync_error", "Yerel senkron tamamlanamadı. Çıktı yollarını ve izinleri kontrol et.", error)

    @staticmethod
    def account_busy(account):
        used, maximum = account.get("active_connections"), account.get("max_connections")
        return used is None or maximum is None or maximum <= 0 or used >= maximum

    def jellyfin_busy(self):
        if not (self.settings.jellyfin_url and self.settings.jellyfin_key):
            return False
        try:
            response = requests.get(f"{self.settings.jellyfin_url}/Sessions",
                                    params={"activeWithinSeconds": 60},
                                    headers=self.jellyfin_headers(), timeout=5, allow_redirects=False)
            if response.status_code != 200:
                return True
            for session in response.json():
                item = session.get("NowPlayingItem") or {}
                path = item.get("Path") or ""
                if item.get("Type") == "TvChannel" or path.endswith(".strm") or "://" in path:
                    return True
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            return True
        return False

    def jellyfin_headers(self):
        return {"Authorization": f'MediaBrowser Token="{self.settings.jellyfin_key}"'}

    def download_blocked(self, preflight):
        if self.jellyfin_busy():
            return "IPTV izleme oturumu veya Jellyfin bağlantısı bekleniyor"
        if preflight:
            try:
                if self.account_busy(self.provider.account()):
                    return "Boş Xtream bağlantısı bekleniyor"
            except ProviderError:
                return "Xtream bağlantısı doğrulanamadı"
        return None

    def download_done(self, name):
        self.download_completions.put(name)
        self.sync_wake.set()

    def expiry_notice(self, account):
        expires = account.get("expires")
        if not expires or expires - now() > 30 * 86400:
            return
        stage = "expired" if expires <= now() else "expiring"
        sent = self.catalog.state("expiration_notice")
        notice = [expires, stage]
        if sent == notice:
            return
        message = "Xtream aboneliği sona erdi." if stage == "expired" else "Xtream aboneliği 30 gün içinde sona erecek."
        if self.send_telegram(message):
            self.catalog.set_state("expiration_notice", notice)

    def notify(self, changes, completed):
        if self.settings.jellyfin_refresh and self.settings.jellyfin_url and self.settings.jellyfin_key:
            try:
                response = requests.post(f"{self.settings.jellyfin_url}/Library/Refresh",
                                         headers=self.jellyfin_headers(), timeout=10, allow_redirects=False)
                if not 200 <= response.status_code < 300:
                    self.event("Jellyfin kütüphane yenilemesi başarısız.")
            except requests.RequestException:
                self.event("Jellyfin kütüphane yenilemesi başarısız.")
        changed = list(changes or [])
        message = f"m3u2strm · {len(changed)} dosya güncellendi."
        if changed:
            message += "\n" + "\n".join(f"• {Path(name).name}" for name in changed[:15])
            if len(changed) > 15:
                message += f"\n• ve {len(changed) - 15} dosya daha"
        if completed:
            message += "\nİndirilenler\n" + "\n".join(completed[:20])
        self.send_telegram(message)

    def send_telegram(self, message):
        if not (self.settings.telegram and self.settings.telegram_token and self.settings.telegram_chat):
            return False
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{self.settings.telegram_token}/sendMessage",
                json={"chat_id": self.settings.telegram_chat, "text": message[:4000]},
                timeout=10, allow_redirects=False,
            )
            if 200 <= response.status_code < 300:
                return True
        except requests.RequestException:
            pass
        self.event("Telegram bildirimi gönderilemedi.")
        return False
