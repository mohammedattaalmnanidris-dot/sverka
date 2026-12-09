"""Web dashboard + API. Run: uvicorn app.main:app --port 8030"""
from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import desc, select
from starlette.concurrency import run_in_threadpool

from . import service
from .config import BASE_DIR, Settings, settings
from .db import approvals, audit_log, discrepancies, make_engine, runs


class JsonFormatter(logging.Formatter):
    _skip = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}

    def format(self, record):
        data = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
                "logger": record.name, "msg": record.getMessage()}
        data.update({k: v for k, v in record.__dict__.items() if k not in self._skip})
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def setup_logging(cfg: Settings) -> None:
    # httpx logs every request URL at INFO; the Telegram bot token is part of that URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    root = logging.getLogger("sverka")
    if root.handlers:
        return
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(), logging.handlers.RotatingFileHandler(
            cfg.log_dir / "sverka.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")):
        h.setFormatter(JsonFormatter())
        root.addHandler(h)


def create_app(cfg: Settings = settings, ozon=None) -> FastAPI:
    setup_logging(cfg)
    engine = make_engine(cfg.database_url)
    app = FastAPI(title="Сверка 1С / склад / Ozon", version="1.0.0")

    def auth(x_api_key: str = Header(default="")):
        if x_api_key != cfg.api_key:
            raise HTTPException(401, "нужен ключ X-API-Key")

    @app.get("/health")
    def health():
        with engine.connect() as conn:
            last = conn.execute(select(runs.c.status, runs.c.finished_at).order_by(desc(runs.c.id)).limit(1)).first()
        return {"status": "ok", "last_run": last.status if last else None}

    @app.post("/api/runs", dependencies=[Depends(auth)])
    async def start_run():
        try:  # sources are blocking (files, DB, HTTP): keep the event loop free
            return await run_in_threadpool(service.run_reconciliation, engine, cfg, "api", ozon)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/api/runs", dependencies=[Depends(auth)])
    def list_runs():
        with engine.connect() as conn:
            rows = conn.execute(select(runs).order_by(desc(runs.c.id)).limit(50)).mappings().all()
        return [{**dict(r), "counts": json.loads(r["counts"]) if r["counts"] else None} for r in rows]

    @app.get("/api/runs/{run_id}/discrepancies", dependencies=[Depends(auth)])
    def run_items(run_id: int, severity: str | None = Query(default=None, pattern="^(critical|warning|info)$")):
        q = select(discrepancies).where(discrepancies.c.run_id == run_id).order_by(discrepancies.c.id)
        if severity:
            q = q.where(discrepancies.c.severity == severity)
        with engine.connect() as conn:
            return [dict(r) for r in conn.execute(q).mappings()]

    @app.get("/api/runs/{run_id}/report", dependencies=[Depends(auth)])
    def report(run_id: int):
        with engine.connect() as conn:
            path = conn.execute(select(runs.c.report_path).where(runs.c.id == run_id)).scalar()
        if not path or not Path(path).exists():
            raise HTTPException(404, "отчёт не найден")
        # Serve only files from the reports folder, whatever is stored in the DB.
        if Path(path).resolve().parent != cfg.reports_dir.resolve():
            raise HTTPException(403, "недопустимый путь отчёта")
        return FileResponse(path, filename=Path(path).name)

    @app.get("/api/approvals", dependencies=[Depends(auth)])
    def list_approvals():
        with engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(approvals).order_by(desc(approvals.c.id)).limit(200))
                    .mappings()]

    @app.get("/api/audit", dependencies=[Depends(auth)])
    def audit():
        with engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(audit_log).order_by(desc(audit_log.c.id)).limit(200))
                    .mappings()]

    @app.get("/")
    def index():
        return FileResponse(BASE_DIR / "web" / "index.html")

    app.state.engine = engine
    return app


app = create_app()
