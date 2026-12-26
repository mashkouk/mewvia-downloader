"""Configuration for the standalone downloader."""

from __future__ import annotations

from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL


PUBLIC_API_DOWNLOAD_LIMIT = 20 * 1024 * 1024
PUBLIC_API_UPLOAD_LIMIT = 50 * 1024 * 1024
LOCAL_API_FILE_LIMIT = 2_000_000_000
# Mirroring saves straight to server disk; Telegram's 2 GB ceiling does not
# apply. 0 (default) means unlimited, bounded only by actual free disk space.
MIRROR_UNLIMITED = 10**18
TRANSFER_TIMEOUT_LIMIT = 3_600


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    bot_token: str = Field(default="", repr=False)
    bot_username: str = ""
    admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    bot_api_owner_id: int | None = Field(default=None, gt=0)
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    allow_groups: bool = False
    telegram_api_url: str = ""
    telegram_api_cache: str = ""
    telegram_api_cache_max_age: int = Field(default=3600, ge=600)
    redis_url: str = Field(default="", repr=False)
    media_proxy: str = Field(default="", repr=False)
    leech_blocked_ips: Annotated[list[str], NoDecode] = Field(default_factory=list)
    data_dir: Path = Path("data")
    log_level: str = "INFO"
    log_json: bool = False
    max_concurrent_jobs: int = Field(default=3, ge=1, le=32)
    job_timeout: int = Field(default=180, ge=1, le=1800)
    media_download_timeout: int = Field(default=TRANSFER_TIMEOUT_LIMIT, ge=120, le=14_400)
    daily_quota: int = Field(default=0, ge=0)
    throttle_seconds: int = Field(default=2, ge=0)
    direct_download_timeout: int = Field(default=TRANSFER_TIMEOUT_LIMIT, ge=60, le=86_400)
    direct_upload_timeout: int = Field(default=TRANSFER_TIMEOUT_LIMIT, ge=60, le=86_400)
    file_link_base_url: str = ""
    file_link_dir: Path = Path("/var/spool/mewvia-file-links")
    max_private_mb: int = Field(default=0, ge=0, le=2000)
    max_group_mb: int = Field(default=0, ge=0, le=2000)
    max_mirror_mb: int = Field(default=0, ge=0)
    premium_emoji_enabled: bool = False

    @field_validator("media_download_timeout", "direct_download_timeout", "direct_upload_timeout")
    @classmethod
    def cap_transfer_timeout(cls, value: int) -> int:
        return min(value, TRANSFER_TIMEOUT_LIMIT)

    @field_validator("admin_ids", "allowed_user_ids", mode="before")
    @classmethod
    def split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("leech_blocked_ips", mode="before")
    @classmethod
    def parse_blocked_ips(cls, value: list[str] | str) -> list[str]:
        items = value.split(",") if isinstance(value, str) else value
        return [str(ip_address(item.strip())) for item in items if item.strip()]

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir.resolve() / "tmp"

    @property
    def cookie_dir(self) -> Path:
        return self.data_dir.resolve() / "cookies"

    @property
    def database_url(self) -> URL:
        return URL.create("sqlite+aiosqlite", database=str(self.data_dir.resolve() / "bot.sqlite3"))

    @property
    def uses_local_api(self) -> bool:
        return bool(self.telegram_api_url)

    @property
    def bot_api_cache_dir(self) -> Path | None:
        return Path(self.telegram_api_cache) if self.telegram_api_cache else None

    @property
    def download_limit(self) -> int:
        return LOCAL_API_FILE_LIMIT if self.uses_local_api else PUBLIC_API_DOWNLOAD_LIMIT

    @property
    def api_upload_limit(self) -> int:
        return LOCAL_API_FILE_LIMIT if self.uses_local_api else PUBLIC_API_UPLOAD_LIMIT

    @property
    def upload_limit(self) -> int:
        ceiling = self.api_upload_limit
        return min(ceiling, self.max_private_mb * 1_000_000) if self.max_private_mb else ceiling

    @property
    def mirror_limit(self) -> int:
        return self.max_mirror_mb * 1_000_000 if self.max_mirror_mb else MIRROR_UNLIMITED

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.admin_ids


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
