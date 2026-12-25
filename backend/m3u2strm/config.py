import os
from dataclasses import dataclass, field
from pathlib import Path


def env_flag(name):
    return os.getenv(name, "").strip().lower() in {"true", "1", "yes"}


@dataclass(frozen=True)
class Settings:
    config_dir: Path = Path("config")
    output_dir: Path = Path("vods")
    ui_dir: Path = Path("ui/dist")
    xtream_url: str = ""
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    exclude_groups: tuple[str, ...] = ()
    live_groups: tuple[str, ...] = ()
    user_agent: str = "VLC/3.0.20 LibVLC/3.0.20"
    live_extension: str = "ts"
    refresh_minutes: int = 0
    refresh_hours: str = ""
    selected_recheck_hours: float = 2
    full_sweep_hours: float = 24
    downloads: bool = False
    download_hours: str = ""
    download_min_free_gb: float = 20
    download_speed_kbps: int = 0
    jellyfin_refresh: bool = False
    jellyfin_url: str = ""
    jellyfin_key: str = field(default="", repr=False)
    telegram: bool = False
    telegram_token: str = field(default="", repr=False)
    telegram_chat: str = ""
    epg_fallback: Path | None = None
    epg_mapping: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8476

    @classmethod
    def from_env(cls):
        def groups(name):
            return tuple(value.strip() for value in os.getenv(name, "").split(",") if value.strip())

        def optional_path(name):
            value = os.getenv(name)
            return Path(value) if value else None

        return cls(
            config_dir=Path(os.getenv("CONFIG_DIR", "config")),
            output_dir=Path(os.getenv("OUTPUT_DIR", "vods")),
            ui_dir=Path(os.getenv("UI_DIR", "ui/dist")),
            xtream_url=os.getenv("XTREAM_URL", ""),
            username=os.getenv("XTREAM_USERNAME", ""),
            password=os.getenv("XTREAM_PASSWORD", ""),
            exclude_groups=groups("EXCLUDE_GROUPS"),
            live_groups=groups("LIVE_GROUPS"),
            user_agent=os.getenv("XTREAM_USER_AGENT", "VLC/3.0.20 LibVLC/3.0.20"),
            live_extension=os.getenv("LIVE_EXTENSION", "ts"),
            refresh_minutes=max(0, int(os.getenv("REFRESH_INTERVAL_MINUTES", "0"))),
            refresh_hours=os.getenv("REFRESH_HOURS", ""),
            selected_recheck_hours=max(0.0, float(os.getenv("SELECTED_RECHECK_HOURS", "2") or 0)),
            full_sweep_hours=max(1.0, float(os.getenv("FULL_SWEEP_HOURS", "24") or 24)),
            downloads=env_flag("DOWNLOADS_ENABLED"),
            download_hours=os.getenv("DOWNLOAD_HOURS", ""),
            download_min_free_gb=max(0, float(os.getenv("DOWNLOAD_MIN_FREE_GB", "20"))),
            download_speed_kbps=max(0, int(os.getenv("DOWNLOAD_SPEED_LIMIT_KBPS", "0"))),
            jellyfin_refresh=env_flag("JELLYFIN_REFRESH_ENABLED"),
            jellyfin_url=os.getenv("JELLYFIN_URL", "").rstrip("/"),
            jellyfin_key=os.getenv("JELLYFIN_API_KEY", ""),
            telegram=env_flag("TELEGRAM_ENABLED"),
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat=os.getenv("TELEGRAM_CHAT_ID", ""),
            epg_fallback=optional_path("EPG_FALLBACK_FILE"),
            epg_mapping=optional_path("EPG_CHANNEL_MAP"),
            host=os.getenv("WEB_UI_HOST", "127.0.0.1"),
            port=int(os.getenv("WEB_UI_PORT", "8476")),
        )
