"""Configuration management for soulseek-mcp."""

from __future__ import annotations

from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    slskd_url: str = "http://127.0.0.1:5030"
    slskd_api_key: str = ""
    slskd_auto_start: bool = False
    slskd_bin: str | None = None
    slskd_app_dir: str | None = None
    slskd_start_timeout: float = 25.0
    slskd_search_timeout: float = 12.0
    slskd_http_timeout: float = 15.0

    @field_validator("slskd_url")
    @classmethod
    def _normalize_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("slskd_bin", "slskd_app_dir")
    @classmethod
    def _expand_path(cls, value: str | None) -> str | None:
        if not value:
            return None
        return str(Path(value).expanduser())
