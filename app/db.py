"""Service database: reconciliation runs, discrepancies, approvals, audit."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (Column, DateTime, ForeignKey, Integer, MetaData, Numeric, String, Table, Text,
                        create_engine, event)
from sqlalchemy.engine import Engine

metadata = MetaData()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


runs = Table(
    "runs", metadata,
    Column("id", Integer, primary_key=True),
    Column("started_at", DateTime(timezone=True), default=utcnow, nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("status", String(20), nullable=False),  # running | ok | failed
    Column("trigger", String(40), nullable=False),  # schedule | telegram:<user> | api
    Column("counts", Text),  # JSON: source sizes and discrepancies by type
    Column("error", Text),
    Column("report_path", String(500)),
)

discrepancies = Table(
    "discrepancies", metadata,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("runs.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("sku", String(100), nullable=False),
    Column("name", String(500)),
    Column("kind", String(40), nullable=False),
    Column("severity", String(10), nullable=False),  # critical | warning | info
    Column("details", Text, nullable=False),
    Column("onec_value", String(50)),
    Column("wms_value", String(50)),
    Column("mp_value", String(50)),
)

approvals = Table(
    "approvals", metadata,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("sku", String(100), nullable=False),
    Column("action", String(40), nullable=False),  # set_price
    Column("old_value", Numeric(14, 2)),
    Column("new_value", Numeric(14, 2), nullable=False),
    Column("reason", Text, nullable=False),
    Column("status", String(20), nullable=False, default="pending"),  # pending|approved|rejected|applied|failed
    Column("decided_by", String(100)),
    Column("decided_at", DateTime(timezone=True)),
    Column("result", Text),
    Column("created_at", DateTime(timezone=True), default=utcnow, nullable=False),
)

audit_log = Table(
    "audit_log", metadata,
    Column("id", Integer, primary_key=True),
    Column("actor", String(100), nullable=False),
    Column("action", String(60), nullable=False),
    Column("details", Text, nullable=False),
    Column("at", DateTime(timezone=True), default=utcnow, nullable=False),
)


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite:///") and "mode=ro" not in url:
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {},
                           pool_pre_ping=not url.startswith("sqlite"))
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk(dbapi_conn, _):
            dbapi_conn.execute("PRAGMA foreign_keys=ON")
    metadata.create_all(engine)
    return engine
