"""Environment-based configuration.

All secrets and environment-specific values come from env vars — see
CLAUDE.md's Hard Constraints. Nothing here is ever hardcoded.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    """Raised when a required environment variable is missing."""


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    database_url: str
    site_tz: ZoneInfo

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            telegram_bot_token=_require("TELEGRAM_BOT_TOKEN"),
            database_url=_require("DATABASE_URL"),
            site_tz=ZoneInfo(os.environ.get("SITE_TZ", "UTC")),
        )
