"""Run a reconciliation, store it, build the report, manage approvals."""
from __future__ import annotations

import json
import logging
from datetime import timedelta, timezone
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, insert, select, update
from sqlalchemy.engine import Engine

from . import sources
from .config import Settings
from .db import approvals, audit_log, discrepancies, runs, utcnow
from .reconcile import KINDS, reconcile, summary

log = logging.getLogger("sverka.service")
STALE_RUN_MINUTES = 30


def audit(conn, actor: str, action: str, **details) -> None:
    conn.execute(insert(audit_log).values(actor=actor, action=action,
                                          details=json.dumps(details, ensure_ascii=False, default=str)))


def run_reconciliation(engine: Engine, cfg: Settings, trigger: str, ozon: sources.OzonClient | None = None) -> dict:
    with engine.begin() as conn:
        # A run left "running" by a crashed process must not block every future run.
        stale = utcnow() - timedelta(minutes=STALE_RUN_MINUTES)
        for r in conn.execute(select(runs.c.id, runs.c.started_at).where(runs.c.status == "running")).all():
            started = r.started_at if r.started_at.tzinfo else r.started_at.replace(tzinfo=timezone.utc)
            if started < stale:
                conn.execute(update(runs).where(runs.c.id == r.id).values(
                    status="failed", finished_at=utcnow(), error="прервана (процесс остановился во время сверки)"))
                log.warning("stale run closed", extra={"run_id": r.id})
            else:
                raise RuntimeError("сверка уже выполняется")
        run_id = conn.execute(insert(runs).values(status="running", trigger=trigger)).inserted_primary_key[0]
    log.info("run started", extra={"run_id": run_id, "trigger": trigger})
    try:
        onec = sources.read_onec(cfg.onec_export_path)
        wms = sources.read_wms(cfg.wms_database_url)
        ozon = ozon or sources.OzonClient(cfg.ozon_base_url, cfg.ozon_client_id, cfg.ozon_api_key)
        mp = ozon.read()
        if not onec or not wms or not mp:  # an empty source is almost always a broken export, not reality
            empty = [n for n, d in (("1С", onec), ("WMS", wms), ("Ozon", mp)) if not d]
            raise sources.SourceError(f"пустой источник: {', '.join(empty)} — сверка остановлена")
        items = reconcile(onec, wms, mp, cfg.stock_tolerance, cfg.price_tolerance_pct)
        counts = {"onec": len(onec), "wms": len(wms), "ozon": len(mp), **summary(items)}
        report = build_report(cfg, run_id, items, counts)
        with engine.begin() as conn:
            if items:
                conn.execute(insert(discrepancies), [{
                    "run_id": run_id, "sku": d.sku, "name": d.name, "kind": d.kind, "severity": d.severity,
                    "details": d.details, "onec_value": d.onec, "wms_value": d.wms, "mp_value": d.mp} for d in items])
            for d in items:
                if d.proposed_price is None:
                    continue
                # One open request per SKU: do not spam approvers with the same fix every hour.
                open_ = conn.execute(select(approvals.c.id).where(and_(
                    approvals.c.sku == d.sku, approvals.c.status == "pending"))).scalar()
                if open_:
                    continue
                mp_price = mp[d.sku].price
                conn.execute(insert(approvals).values(run_id=run_id, sku=d.sku, action="set_price",
                                                      old_value=mp_price, new_value=d.proposed_price,
                                                      reason=d.details))
            conn.execute(update(runs).where(runs.c.id == run_id).values(
                status="ok", finished_at=utcnow(), counts=json.dumps(counts, ensure_ascii=False),
                report_path=str(report)))
            audit(conn, trigger, "run.ok", run_id=run_id, total=counts["total"])
        log.info("run finished", extra={"run_id": run_id, "total": counts["total"], "critical": counts["critical"]})
        return {"run_id": run_id, "status": "ok", **counts}
    except Exception as exc:
        with engine.begin() as conn:
            conn.execute(update(runs).where(runs.c.id == run_id).values(
                status="failed", finished_at=utcnow(), error=str(exc)[:2000]))
            audit(conn, trigger, "run.failed", run_id=run_id, error=str(exc))
        log.exception("run failed", extra={"run_id": run_id})
        return {"run_id": run_id, "status": "failed", "error": str(exc)}


def build_report(cfg: Settings, run_id: int, items, counts: dict):
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Сводка"
    ws.append([f"Сверка №{run_id}", utcnow().strftime("%d.%m.%Y %H:%M UTC")])
    ws.append([])
    for label, key in (("Позиций в 1С", "onec"), ("Позиций в WMS", "wms"), ("Позиций на Ozon", "ozon"),
                       ("Всего расхождений", "total"), ("Критичных", "critical"), ("Предупреждений", "warning")):
        ws.append([label, counts[key]])
    ws.append([])
    ws.append(["Тип расхождения", "Важность", "Количество"])
    for kind, n in counts["by_kind"].items():
        ws.append([KINDS[kind][1], KINDS[kind][0], n])
    ws.column_dimensions["A"].width = 70

    det = wb.create_sheet("Расхождения")
    head = ["Важность", "Артикул", "Наименование", "Тип", "Описание", "1С", "Склад", "Ozon", "Предлагаемая цена"]
    det.append(head)
    for c in det[1]:
        c.font = Font(bold=True)
    fill = {"critical": PatternFill("solid", fgColor="F8D7DA"), "warning": PatternFill("solid", fgColor="FFF3CD")}
    for d in items:
        det.append([d.severity, d.sku, d.name, KINDS[d.kind][1], d.details, d.onec, d.wms, d.mp,
                    float(d.proposed_price) if d.proposed_price is not None else None])
        if d.severity in fill:
            for c in det[det.max_row]:
                c.fill = fill[d.severity]
    for i, w in enumerate((10, 14, 36, 50, 50, 8, 8, 8, 16), start=1):
        det.column_dimensions[get_column_letter(i)].width = w
    det.auto_filter.ref = det.dimensions
    det.freeze_panes = "A2"
    path = cfg.reports_dir / f"sverka_{run_id}.xlsx"
    wb.save(path)
    return path


class ApprovalError(Exception):
    pass


def decide(engine: Engine, cfg: Settings, approval_id: int, approve: bool, actor_id: int, actor_name: str,
           ozon: sources.OzonClient | None = None) -> dict:
    """Approve or reject a price fix. Only listed approvers; a decision is final (double clicks are safe)."""
    if actor_id not in cfg.approver_ids:
        with engine.begin() as conn:
            audit(conn, f"tg:{actor_id}", "approval.denied", approval_id=approval_id)
        raise ApprovalError("у вас нет права утверждать изменения")
    actor = f"{actor_name} (tg:{actor_id})"
    with engine.begin() as conn:
        res = conn.execute(update(approvals).where(and_(approvals.c.id == approval_id,
                                                        approvals.c.status == "pending"))
                           .values(status="approved" if approve else "rejected", decided_by=actor,
                                   decided_at=utcnow()))
        row = conn.execute(select(approvals).where(approvals.c.id == approval_id)).mappings().first()
        if row is None:
            raise ApprovalError("запрос не найден")
        if not res.rowcount:  # someone else (or the same person, twice) already decided
            raise ApprovalError(f"уже решено: {row['status']} ({row['decided_by']})")
        audit(conn, actor, "approval.approve" if approve else "approval.reject", approval_id=approval_id,
              sku=row["sku"], new_value=row["new_value"])
    if not approve:
        return {**dict(row), "status": "rejected"}
    if not cfg.apply_enabled:
        result, status = "утверждено; применение к Ozon выключено (SVERKA_APPLY_ENABLED=0)", "approved"
    else:
        try:
            ozon = ozon or sources.OzonClient(cfg.ozon_base_url, cfg.ozon_client_id, cfg.ozon_api_key)
            ozon.set_price(row["sku"], Decimal(row["new_value"]))
            result, status = "цена обновлена на Ozon", "applied"
        except sources.SourceError as exc:
            result, status = f"ошибка применения: {exc}", "failed"
    with engine.begin() as conn:
        conn.execute(update(approvals).where(approvals.c.id == approval_id).values(status=status, result=result))
        audit(conn, actor, f"approval.{status}", approval_id=approval_id, result=result)
    return {**dict(row), "status": status, "result": result}


def pending(engine: Engine) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(approvals).where(approvals.c.status == "pending")
                                              .order_by(approvals.c.id)).mappings()]
