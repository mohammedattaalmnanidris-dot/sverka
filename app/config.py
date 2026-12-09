"""Settings from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _ids(raw: str) -> frozenset[int]:
    return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv(
        "SVERKA_DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'sverka.db'}"))
    # Sources
    onec_export_path: Path = field(default_factory=lambda: Path(os.getenv(
        "SVERKA_1C_EXPORT", str(BASE_DIR / "samples" / "1c_export.csv"))))
    wms_database_url: str = field(default_factory=lambda: os.getenv(
        "SVERKA_WMS_URL", f"sqlite:///file:{(BASE_DIR / 'samples' / 'wms.db').as_posix()}?mode=ro&uri=true"))
    ozon_base_url: str = os.getenv("SVERKA_OZON_URL", "http://127.0.0.1:8031")
    ozon_client_id: str = os.getenv("SVERKA_OZON_CLIENT_ID", "demo-client")
    ozon_api_key: str = os.getenv("SVERKA_OZON_API_KEY", "demo-key")
    # Rules
    stock_tolerance: int = int(os.getenv("SVERKA_STOCK_TOLERANCE", "0"))
    price_tolerance_pct: Decimal = Decimal(os.getenv("SVERKA_PRICE_TOLERANCE_PCT", "1"))
    # Applying price fixes to the marketplace: off unless explicitly enabled.
    apply_enabled: bool = os.getenv("SVERKA_APPLY_ENABLED", "0") == "1"
    # Telegram
    telegram_token: str = os.getenv("SVERKA_TELEGRAM_TOKEN", "")
    notify_chat_ids: frozenset[int] = field(default_factory=lambda: _ids(os.getenv("SVERKA_NOTIFY_CHATS", "")))
    approver_ids: frozenset[int] = field(default_factory=lambda: _ids(os.getenv("SVERKA_APPROVERS", "")))
    # Web
    api_key: str = os.getenv("SVERKA_API_KEY", "sverka-demo-key-123")
    reports_dir: Path = field(default_factory=lambda: Path(os.getenv("SVERKA_REPORTS", str(BASE_DIR / "reports"))))
    log_dir: Path = field(default_factory=lambda: Path(os.getenv("SVERKA_LOG_DIR", str(BASE_DIR / "logs"))))
    schedule_minutes: int = int(os.getenv("SVERKA_SCHEDULE_MINUTES", "60"))


settings = Settings()
