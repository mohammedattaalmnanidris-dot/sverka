import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import service
from app.bot import Bot
from app.db import make_engine
from app.main import create_app


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def call(self, method, files=None, **params):
        self.sent.append((method, params, bool(files)))
        return {}

    def texts(self):
        return [p.get("text", "") for m, p, _ in self.sent if m in ("sendMessage", "editMessageText")]


def test_run_report_and_approval_applied_to_ozon(env):
    cfg, ozon, work = env
    engine = make_engine(cfg.database_url)
    res = service.run_reconciliation(engine, cfg, "test", ozon)
    assert res["status"] == "ok" and res["total"] == 8 and res["critical"] == 3

    wb = load_workbook(cfg.reports_dir / f"sverka_{res['run_id']}.xlsx")
    assert wb.sheetnames == ["Сводка", "Расхождения"] and wb["Расхождения"].max_row == 9

    pend = service.pending(engine)
    assert {(a["sku"], Decimal(a["new_value"])) for a in pend} == {("MG-200", Decimal(389)),
                                                                   ("PN-401", Decimal("2809"))}
    # The second run must not duplicate open approval requests.
    service.run_reconciliation(engine, cfg, "test", ozon)
    assert len(service.pending(engine)) == 2

    pn = next(a for a in pend if a["sku"] == "PN-401")
    with pytest.raises(service.ApprovalError, match="нет права"):
        service.decide(engine, cfg, pn["id"], True, 999, "stranger", ozon)
    out = service.decide(engine, cfg, pn["id"], True, 111, "boss", ozon)
    assert out["status"] == "applied"
    data = json.loads((work / "mock" / "ozon_data.json").read_text(encoding="utf-8"))
    assert next(p for p in data if p["offer_id"] == "PN-401")["price"] == "2809.00"
    with pytest.raises(service.ApprovalError, match="уже решено"):  # double click
        service.decide(engine, cfg, pn["id"], True, 111, "boss", ozon)

    # After the fix, the next run no longer reports PN-401 below cost.
    res3 = service.run_reconciliation(engine, cfg, "test", ozon)
    assert "price_below_cost" not in res3["by_kind"]


def test_failed_source_marks_run_failed(env):
    cfg, ozon, _ = env
    cfg.onec_export_path.unlink()
    engine = make_engine(cfg.database_url)
    res = service.run_reconciliation(engine, cfg, "test", ozon)
    assert res["status"] == "failed" and "1С" in res["error"]
    assert service.pending(engine) == []


def test_empty_source_stops_the_run(env):
    cfg, ozon, _ = env
    cfg.onec_export_path.write_text("Номенклатура;Артикул;Остаток;Цена\n", encoding="utf-8")
    res = service.run_reconciliation(make_engine(cfg.database_url), cfg, "test", ozon)
    assert res["status"] == "failed" and "пустой источник: 1С" in res["error"]


def test_bot_commands_access_and_buttons(env):
    cfg, ozon, _ = env
    engine = make_engine(cfg.database_url)
    tg = FakeTelegram()
    bot = Bot(engine, cfg, tg, ozon)

    def msg(uid, text):
        bot.handle({"message": {"chat": {"id": uid}, "from": {"id": uid}, "text": text}})

    msg(555, "/start")
    assert "нет доступа" in tg.texts()[-1]
    msg(555, "/sverka")
    assert tg.texts()[-1].startswith("Нет доступа")

    msg(222, "/sverka")
    methods = [m for m, _, _ in tg.sent]
    assert "sendDocument" in methods  # the xlsx report went to the chat
    buttons = [p for m, p, _ in tg.sent if p.get("reply_markup")]
    assert {p["chat_id"] for p in buttons} == {111}  # approval requests only to approvers

    cb = buttons[0]["reply_markup"]["inline_keyboard"][0][1]["callback_data"]  # "reject"
    bot.handle({"callback_query": {"id": "q1", "from": {"id": 222, "username": "viewer"}, "data": cb,
                                   "message": {"chat": {"id": 222}, "message_id": 5}}})
    assert tg.sent[-1][0] == "answerCallbackQuery" and tg.sent[-1][1]["show_alert"]
    bot.handle({"callback_query": {"id": "q2", "from": {"id": 111, "username": "boss"}, "data": cb,
                                   "message": {"chat": {"id": 111}, "message_id": 6}}})
    assert "отклонено" in tg.texts()[-1]
    msg(222, "/last")
    assert "Сверка №1" in tg.texts()[-1]


def test_web_api(env):
    cfg, ozon, _ = env
    with TestClient(create_app(cfg, ozon)) as c:
        assert c.get("/api/runs").status_code == 401
        h = {"X-API-Key": cfg.api_key}
        run = c.post("/api/runs", headers=h).json()
        assert run["status"] == "ok"
        assert len(c.get(f"/api/runs/{run['run_id']}/discrepancies?severity=critical", headers=h).json()) == 3
        assert c.get(f"/api/runs/{run['run_id']}/report", headers=h).status_code == 200
        for path in ("/health", "/api/runs", "/api/approvals", "/api/audit", "/"):
            assert c.get(path, headers=h).status_code == 200, path


def test_telegram_token_never_reaches_logs(env, caplog):
    import logging

    import httpx

    from app.bot import Telegram
    from app.main import setup_logging
    cfg, _, _ = env
    setup_logging(cfg)
    tg = Telegram("123:SECRET", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": False, "description": "Unauthorized"})))
    with caplog.at_level(logging.DEBUG):
        logging.getLogger().setLevel(logging.INFO)  # as if someone enabled verbose logging globally
        with pytest.raises(RuntimeError, match="Unauthorized"):
            tg.call("getMe")
    assert "SECRET" not in caplog.text


def test_crashed_run_does_not_block_forever(env):
    from datetime import timedelta

    from sqlalchemy import insert

    from app.db import runs, utcnow
    cfg, ozon, _ = env
    engine = make_engine(cfg.database_url)
    with engine.begin() as conn:
        conn.execute(insert(runs).values(status="running", trigger="test", started_at=utcnow()))
    with pytest.raises(RuntimeError, match="уже выполняется"):  # a fresh run really is in progress
        service.run_reconciliation(engine, cfg, "test", ozon)
    with engine.begin() as conn:  # the process died 2 hours ago
        conn.execute(runs.update().values(started_at=utcnow() - timedelta(hours=2)))
    assert service.run_reconciliation(engine, cfg, "test", ozon)["status"] == "ok"
