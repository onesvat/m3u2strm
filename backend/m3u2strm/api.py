import fcntl
import re
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import Settings
from .service import Service

TITLE_KEY = re.compile(r"^(series|movie):[1-9][0-9]*$")
PROVIDER_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


class Selection(BaseModel):
    selected: bool
    download: bool = False


class ChannelSelection(BaseModel):
    selected: bool


class CategoryChanges(BaseModel):
    categories: dict[str, bool]


def public(provider, value, field=""):
    if isinstance(value, dict):
        return {key: public(provider, child, key) for key, child in value.items()
                if key not in {"extension", "provider_id", "tmdb", "epg_id"}}
    if isinstance(value, list):
        return [public(provider, child, field) for child in value]
    if not isinstance(value, str):
        return value
    if field in {"artwork", "trailer"}:
        if field == "trailer":
            return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else ""
        return provider.public_asset(value)
    if field in {"key", "parent", "kind"}:
        return value
    return PROVIDER_URL.sub("", provider.scrub(value))


def create_app(settings=None):
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        with (settings.config_dir / ".worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Bu yapılandırma için başka bir m3u2strm işlemi çalışıyor.") from None
            service = Service(settings)
            app.state.service = service
            service.start()
            try:
                yield
            finally:
                service.close()

    app = FastAPI(title="m3u2strm", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def headers(request, call_next):
        origin = request.headers.get("Origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and (
            request.headers.get("Sec-Fetch-Site") == "cross-site" or
            (origin is not None and origin.rstrip("/") != str(request.base_url).rstrip("/"))
        ):
            return JSONResponse({"detail": "İstek kaynağına izin verilmiyor."}, status_code=403)
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def service():
        return app.state.service

    def expose(data):
        return public(service().provider, data)

    def title(key):
        if not TITLE_KEY.fullmatch(key):
            raise HTTPException(404, "Başlık bulunamadı.")
        item = service().catalog.detail(key)
        if not item:
            raise HTTPException(404, "Başlık bulunamadı.")
        return item

    @app.get("/api/catalog")
    def catalog(
        kind: str | None = Query(None, pattern="^(series|movie)$"),
        q: str = Query("", max_length=180), group: str = Query("", max_length=180),
        selected: bool | None = None, year: int | None = Query(None, ge=1900, le=2099),
        rating: float | None = Query(None, ge=0, le=10), quality: str = Query("", max_length=20),
        page: int = Query(1, ge=1, le=100_000), size: int = Query(24, ge=1, le=100),
    ):
        result = service().catalog.page(page=page, size=size, kind=kind, query=q, group=group,
                                        selected=selected, year=year, rating=rating, quality=quality)
        return expose(result)

    @app.get("/api/categories")
    def groups(kind: str | None = Query(None, pattern="^(series|movie|channel)$")):
        return expose(service().catalog.groups(kind))

    @app.get("/api/settings/categories/{kind}")
    def category_settings(kind: Literal["movie", "series", "channel"]):
        return expose(service().catalog.category_settings(kind))

    @app.put("/api/settings/categories/{kind}")
    def set_categories(kind: Literal["movie", "series", "channel"], body: CategoryChanges):
        if not service().catalog.set_categories(kind, body.categories):
            raise HTTPException(404, "Kategori bulunamadı.")
        return expose(service().catalog.category_settings(kind))

    @app.get("/api/titles/{key}")
    def details(key: str):
        return expose(title(key))

    @app.post("/api/titles/{key}/refresh", status_code=202)
    def refresh_title(key: str):
        if not title(key)["active"]:
            raise HTTPException(409, "Başlık sağlayıcı kataloğunda bulunmuyor.")
        if not service().provider.configured:
            raise HTTPException(409, "Xtream ayarları eksik.")
        return {"queued": service().enqueue(key)}

    @app.put("/api/titles/{key}/selection")
    def select(key: str, body: Selection):
        title(key)
        if not service().catalog.select(key, body.selected, body.download):
            raise HTTPException(409, "Başlık şu anda seçilemiyor.")
        service().sync_wake.set()
        return {"selected": body.selected, "download": body.selected and body.download}

    @app.get("/api/recent")
    def recent(page: int = Query(1, ge=1, le=100_000), size: int = Query(24, ge=1, le=50),
               undated: bool = False):
        return expose(service().catalog.recent(page, size, undated))

    @app.get("/api/library")
    def library(page: int = Query(1, ge=1, le=100_000), size: int = Query(24, ge=1, le=100),
                q: str = Query("", max_length=180)):
        return expose(service().catalog.page(page=page, size=size, query=q, library=True))

    @app.delete("/api/library/{key}/files")
    def cleanup(key: str):
        title(key)
        if not service().output.cleanup(key):
            raise HTTPException(409, "Önce kütüphane seçimini kaldır.")
        return {"removed": True}

    @app.get("/api/live/channels")
    def channels(page: int = Query(1, ge=1, le=100_000), size: int = Query(24, ge=1, le=100),
                 q: str = Query("", max_length=180), group: str = Query("", max_length=180),
                 selected: bool | None = None):
        return expose(service().catalog.page(kind="channel", page=page, size=size, query=q,
                                            group=group, selected=selected))

    @app.put("/api/live/channels/{identifier}/selection")
    def select_channel(identifier: int, body: ChannelSelection):
        if not service().catalog.select(f"channel:{identifier}", body.selected):
            raise HTTPException(404, "Kanal bulunamadı.")
        service().sync_wake.set()
        return body

    @app.get("/api/live/channels/{identifier}/guide")
    def guide(identifier: int):
        channel = service().catalog.detail(f"channel:{identifier}")
        if not channel:
            raise HTTPException(404, "Kanal bulunamadı.")
        return expose(service().channel_guide(channel))

    @app.get("/api/downloads")
    def downloads():
        return expose(service().downloads.snapshot())

    @app.get("/api/status")
    def status():
        return expose(service().status())

    @app.post("/api/sync", status_code=202)
    def sync():
        service().sync_wake.set()
        return {"queued": True}

    @app.post("/api/catalog/refresh", status_code=202)
    def refresh():
        if not service().provider.configured:
            raise HTTPException(409, "Xtream ayarları eksik.")
        return {"queued": service().enqueue("refresh")}

    @app.get("/", include_in_schema=False)
    def index():
        home = settings.ui_dir / "index.html"
        if home.is_file():
            return FileResponse(home, headers={"Cache-Control": "no-cache"})
        return PlainTextResponse("Arayüz derlenmedi. Arayüzü derle veya Docker imajını kullan.", status_code=503)

    if (settings.ui_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=settings.ui_dir / "assets"), name="assets")
    return app
