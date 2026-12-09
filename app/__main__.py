"""Command line.

  python -m app run-once     one reconciliation, prints the summary (for cron / manual check)
  python -m app worker       scheduler + Telegram bot in one process (production)
  python -m app bot          only the Telegram bot
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time

from . import service
from .bot import Bot, Telegram
from .config import settings
from .db import make_engine
from .main import setup_logging

log = logging.getLogger("sverka.cli")


def main(argv: list[str]) -> int:
    setup_logging(settings)
    engine = make_engine(settings.database_url)
    cmd = argv[0] if argv else "run-once"
    if cmd == "run-once":
        result = service.run_reconciliation(engine, settings, "cli")
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result["status"] == "ok" else 1
    try:
        bot = Bot(engine, settings, Telegram(settings.telegram_token))
    except ValueError as exc:  # missing token: say what to set instead of a traceback
        print(f"Ошибка настройки: {exc}. См. .env.example", file=sys.stderr)
        return 2
    if cmd == "bot":
        bot.poll_forever()
    elif cmd == "worker":
        threading.Thread(target=bot.poll_forever, daemon=True, name="bot").start()
        while True:
            try:
                bot.notify_run(service.run_reconciliation(engine, settings, "schedule"))
            except RuntimeError as exc:  # previous run still going
                log.warning("scheduled run skipped", extra={"reason": str(exc)})
            time.sleep(settings.schedule_minutes * 60)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
