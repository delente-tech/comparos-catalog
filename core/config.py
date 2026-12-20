"""Runtime settings loaded from environment (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


@dataclass(frozen=True)
class Settings:
    database_url: str = _env("DATABASE_URL", f"sqlite:///{ROOT / 'ingest.db'}")

    http_user_agent: str = _env("HTTP_USER_AGENT", "ComparesIngestBot/0.1 (+https://compares.in)")
    http_delay_seconds: float = float(_env("HTTP_DELAY_SECONDS", "3"))
    http_timeout_seconds: float = float(_env("HTTP_TIMEOUT_SECONDS", "20"))

    ai_base_url: str = _env("AI_BASE_URL")
    ai_model: str = _env("AI_MODEL")
    ai_api_key: str = _env("AI_API_KEY")

    api_base_url: str = _env("API_BASE_URL")
    api_token: str = _env("API_TOKEN")


settings = Settings()
