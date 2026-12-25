from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""

    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_model: str = "gemini-3.5-flash-lite"

    enable_eval_hooks: bool = False
    eval_message_deadline_seconds: float = 24.0
    ops_console_password: str = ""
    database_url: str = "sqlite:///./data/ndr_rescue.db"

    poll_interval_seconds: int = 30
    reminder_after_seconds: int = 1800
    ops_handoff_after_seconds: int = 3600

    ops_contact_phone: str = "+91-1800-000-0000"
    ops_contact_email: str = "ops@dellivery.example"
    webhook_secret: str = ""

    demo_drop_one_write_response: bool = False


def tenant_id_from_key(api_key: str) -> str:
    """Derive a non-secret deterministic tenant identifier from an API key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def hash_phone(phone: str | None) -> str | None:
    """Normalize and SHA-256 hash a phone number for cross-shipment suppression."""
    if not phone:
        return None
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    if len(digits) >= 10:
        digits = digits[-10:]
    if not digits:
        return None
    return hashlib.sha256(digits.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


_BRANDS_PATH = Path(__file__).resolve().parents[1] / "config" / "brands.json"


def load_all_brand_configs() -> dict[str, dict[str, Any]]:
    if not _BRANDS_PATH.exists():
        return {}
    try:
        data = json.loads(_BRANDS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_brand_config(brand: str) -> dict[str, Any]:
    data = load_all_brand_configs()
    default_cfg = dict(data.get("Default") or {})
    brand_cfg = data.get(brand) or {}
    if isinstance(brand_cfg, dict):
        default_cfg.update(brand_cfg)
    return default_cfg


def save_brand_config(brand: str, config: dict[str, Any]) -> dict[str, Any]:
    data = load_all_brand_configs()
    data[brand] = config
    _BRANDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    _BRANDS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return config

