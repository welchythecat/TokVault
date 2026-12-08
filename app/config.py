"""Application settings, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Identity ---------------------------------------------------------
    app_name: str = "TokVault"
    base_url: str = "http://localhost:8000"
    environment: Literal["development", "production", "test"] = "development"
    secret_key: str = "dev-only-change-me"

    # --- Datastores -------------------------------------------------------
    database_url: str = "postgresql+psycopg://tokvault:tokvault@localhost:5432/tokvault"
    redis_url: str = "redis://localhost:6379/0"
    meili_url: str = "http://localhost:7700"
    meili_master_key: str = "tokvault-dev-key"

    # --- Object storage ---------------------------------------------------
    s3_endpoint_url: str = "http://localhost:9000"
    s3_public_endpoint_url: str | None = None
    s3_access_key: str = "tokvault"
    s3_secret_key: str = "tokvault-secret"
    s3_region: str = "us-east-1"
    s3_bucket_hot: str = "tokvault-hot"
    s3_bucket_cold: str = "tokvault-cold"
    # Objects untouched for this many days are moved to the cold bucket.
    cold_after_days: int = 90

    # --- External tooling -------------------------------------------------
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    ytdlp_bin: str = "yt-dlp"
    whisper_model: str = "base"
    whisper_device: str = "cpu"
    # The download worker does not transcribe inline; the transcription worker does it.
    transcribe_inline: bool = False

    # --- Extractor --------------------------------------------------------
    # TokVault identifies itself honestly to TikTok. Set this to a browser UA only if
    # you have verified that the target refuses the honest UA for public content.
    extractor_user_agent: str = "TokVault/0.1 (+https://tokvault.example; preservation bot)"
    extractor_timeout_seconds: int = 30
    extractor_max_retries: int = 2
    # The headless browser is only needed for the sound listing route.
    enable_browser_extractor: bool = True

    # --- Archive policy ---------------------------------------------------
    max_comments: int = 50
    max_comment_replies: int = 200
    max_carousel_images: int = 60
    render_slideshow_video: bool = True
    max_archive_per_ip_per_day: int = 20
    archive_dedup_window_hours: int = 24
    max_watches_per_user: int = 25
    watch_poll_min_minutes: int = 60
    tracker_max_posts_per_day: int = 20
    # Hashtag/sound trackers are admin-only unless this is switched on.
    trackers_open_to_users: bool = False

    # --- Mirroring --------------------------------------------------------
    mirror_enabled: bool = False
    mirror_per_request_default: bool = True
    ia_access_key: str = ""
    ia_secret_key: str = ""
    ia_collection: str = "opensource"
    wayback_save_enabled: bool = False

    # --- Signing ----------------------------------------------------------
    signing_key_path: str = "data/signing_key.pem"

    # --- Auth -------------------------------------------------------------
    session_cookie_name: str = "tokvault_session"
    # Only enable behind a reverse proxy you control: it makes the app believe
    # X-Forwarded-For, which anonymous rate limiting is keyed on.
    trust_proxy: bool = False
    # Anonymous submissions require a proof-of-work solution when true.
    require_pow_for_anonymous: bool = True
    pow_difficulty: int = 16
    oauth_google_client_id: str = ""
    oauth_google_client_secret: str = ""
    oauth_github_client_id: str = ""
    oauth_github_client_secret: str = ""
    admin_emails: list[str] = Field(default_factory=list)

    # --- Rate limiting ----------------------------------------------------
    api_rate_limit_per_minute: int = 120
    anonymous_archive_rate_per_hour: int = 10

    @field_validator("admin_emails", mode="before")
    @classmethod
    def _split_emails(cls, v: object) -> object:
        if isinstance(v, str):
            return [e.strip().lower() for e in v.split(",") if e.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
