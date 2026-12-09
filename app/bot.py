"""Telegram bot: notifications about reconciliation runs and approval of price fixes.

Uses the plain Bot API over HTTPS (long polling), no framework, so every request is visible and testable.
"""
from __future__ import annotations

import html
import json
import logging
import time
from pathlib import Path

import httpx
from sqlalchemy import desc, select
from sqlalchemy.engine import Engine

from . import service
from .config import Settings
from .db import runs
from .reconcile import KINDS

log = logging.getLogger("sverka.bot")


class Telegram:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        if not token:
            raise ValueError("SVERKA_TELEGRAM_TOKEN не задан")
        self.http = httpx.Client(base_url=f"https://api.telegram.org/bot{token}/", timeout=40, transport=transport)

    def call(self, method: str, files: dict | None = None, **params) -> dict:
        if files:
            r = self.http.post(method, data={k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                             for k, v in params.items()}, files=files)
        else:
            r = self.http.post(method, json=params)
        data = r.json()
        if not data.get("ok"):
            # The token is part of the URL: never log the URL, only the method.
            raise RuntimeError(f"Telegram {method}: {data.get('description')}")
        return data["result"]


def approval_text(a: dict) -> str:
    return (f"<b>Запрос #{a['id']}: изменить цену на Ozon</b>\nАртикул: <code>{html.escape(a['sku'])}</code>\n"
            f"Сейчас: {a['old_value']} → предлагается: <b>{a['new_value']}</b>\n"
            f"Причина: {html.escape(a['reason'])}")


def approval_keyboard(approval_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Утвердить", "callback_data": f"ap:{approval_id}:y"},
                                 {"text": "❌ Отклонить", "callback_data": f"ap:{approval_id}:n"}]]}


def run_text(result: dict) -> str:
    if result["status"] != "ok":
        return f"⚠️ <b>Сверка №{result['run_id']} не выполнена</b>\n{html.escape(result.get('error', ''))}"
    lines = [f"<b>Сверка №{result['run_id']}</b>: 1С {result['onec']}, склад {result['wms']}, Ozon {result['ozon']}",
             f"Расхождений: <b>{result['total']}</b> (критичных {result['critical']}, предупреждений "
             f"{result['warning']})"]
    for kind, n in result["by_kind"].items():
        icon = {"critical": "🔴", "warning": "🟡", "info": "⚪"}[KINDS[kind][0]]
        lines.append(f"{icon} {KINDS[kind][1]}: {n}")
    return "\n".join(lines)


class Bot:
    def __init__(self, engine: Engine, cfg: Settings, tg: Telegram, ozon=None):
        self.engine, self.cfg, self.tg, self.ozon = engine, cfg, tg, ozon
        self.allowed = cfg.notify_chat_ids | cfg.approver_ids

    # ----- outgoing -----
    def notify_run(self, result: dict) -> None:
        report = None
        if result["status"] == "ok":
            with self.engine.connect() as conn:
                report = conn.execute(select(runs.c.report_path).where(runs.c.id == result["run_id"])).scalar()
        for chat in self.cfg.notify_chat_ids | self.cfg.approver_ids:
            try:
                self.tg.call("sendMessage", chat_id=chat, text=run_text(result), parse_mode="HTML")
                if report and Path(report).exists():
                    with open(report, "rb") as f:
                        self.tg.call("sendDocument", chat_id=chat, files={"document": (Path(report).name, f)})
            except Exception:
                log.exception("notify failed", extra={"chat": chat})
        self.send_pending()

    def send_pending(self, only_chat: int | None = None) -> int:
        items = service.pending(self.engine)
        for a in items:
            for chat in ([only_chat] if only_chat else self.cfg.approver_ids):
                self.tg.call("sendMessage", chat_id=chat, text=approval_text(a), parse_mode="HTML",
                             reply_markup=approval_keyboard(a["id"]))
        return len(items)

    # ----- incoming -----
    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            return self._callback(update["callback_query"])
        msg = update.get("message") or {}
        chat, user = msg.get("chat", {}).get("id"), msg.get("from", {})
        text = (msg.get("text") or "").strip()
        if not chat or not text.startswith("/"):
            return
        cmd = text.split()[0].split("@")[0]
        if cmd == "/start":
            role = ("утверждающий" if user.get("id") in self.cfg.approver_ids
                    else "получатель отчётов" if user.get("id") in self.allowed else "нет доступа")
            self.tg.call("sendMessage", chat_id=chat, text=(
                f"Бот сверки остатков и цен.\nВаш id: <code>{user.get('id')}</code>, роль: {role}.\n"
                "Команды: /sverka — запустить сверку, /last — последняя сверка, /pending — ждут решения."),
                parse_mode="HTML")
            return
        if user.get("id") not in self.allowed:
            self.tg.call("sendMessage", chat_id=chat, text="Нет доступа. Передайте администратору ваш id из /start.")
            log.warning("denied", extra={"user": user.get("id"), "cmd": cmd})
            return
        if cmd == "/sverka":
            self.tg.call("sendMessage", chat_id=chat, text="Запускаю сверку…")
            try:
                result = service.run_reconciliation(self.engine, self.cfg, f"telegram:{user.get('id')}", self.ozon)
            except RuntimeError as exc:
                self.tg.call("sendMessage", chat_id=chat, text=f"Не запущено: {exc}")
                return
            self.notify_run(result)
        elif cmd == "/last":
            with self.engine.connect() as conn:
                r = conn.execute(select(runs).order_by(desc(runs.c.id)).limit(1)).mappings().first()
            if not r:
                text_ = "Сверок ещё не было."
            elif r["status"] == "ok":
                text_ = run_text({"run_id": r["id"], "status": "ok", **json.loads(r["counts"])})
            else:
                text_ = run_text({"run_id": r["id"], "status": r["status"], "error": r["error"] or "выполняется"})
            self.tg.call("sendMessage", chat_id=chat, text=text_, parse_mode="HTML")
        elif cmd == "/pending":
            if not self.send_pending(only_chat=chat):
                self.tg.call("sendMessage", chat_id=chat, text="Нет запросов, ожидающих решения.")
        else:
            self.tg.call("sendMessage", chat_id=chat, text="Неизвестная команда. /start — список команд.")

    def _callback(self, cq: dict) -> None:
        user, data = cq.get("from", {}), cq.get("data", "")
        try:
            _, sid, verdict = data.split(":")
            res = service.decide(self.engine, self.cfg, int(sid), verdict == "y", user.get("id"),
                                 user.get("username") or user.get("first_name") or "?", self.ozon)
        except service.ApprovalError as exc:
            self.tg.call("answerCallbackQuery", callback_query_id=cq["id"], text=str(exc), show_alert=True)
            return
        except ValueError:
            self.tg.call("answerCallbackQuery", callback_query_id=cq["id"], text="Неверная кнопка")
            return
        status = {"approved": "✅ утверждено", "applied": "✅ утверждено и применено", "rejected": "❌ отклонено",
                  "failed": "⚠️ утверждено, но не применено"}[res["status"]]
        self.tg.call("answerCallbackQuery", callback_query_id=cq["id"], text=status)
        msg = cq.get("message")
        if msg:  # replace the buttons with the decision so nobody presses them again
            self.tg.call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
                         text=approval_text(res) + f"\n\n<b>{status}</b> — {html.escape(res['decided_by'] or '')}"
                         + (f"\n{html.escape(res['result'])}" if res.get("result") else ""))

    def poll_forever(self) -> None:
        offset = 0
        log.info("bot polling started")
        while True:
            try:
                updates = self.tg.call("getUpdates", offset=offset, timeout=25,
                                       allowed_updates=["message", "callback_query"])
            except Exception:
                log.exception("getUpdates failed, retry in 5 s")
                time.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1  # acknowledge first: one bad update must not block the queue
                try:
                    self.handle(u)
                except Exception:
                    log.exception("update failed", extra={"update_id": u["update_id"]})
