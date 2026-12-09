from decimal import Decimal

import httpx
import pytest

from app import sources
from app.reconcile import reconcile
from app.sources import Record


def kinds(items):
    return {(d.sku, d.kind) for d in items}


def test_rules_on_demo_sources(env):
    cfg, ozon, _ = env
    onec = sources.read_onec(cfg.onec_export_path)
    wms = sources.read_wms(cfg.wms_database_url)
    mp = ozon.read()
    assert onec["KT-100"].stock == 16  # two 1С warehouses summed
    assert wms["MG-200"].stock == 118  # DEFECT zone excluded
    assert mp["PN-400"].stock == 20  # present 22 - reserved 2
    assert len(mp) == 7  # pages of 3+3+1 from the mock: pagination works
    assert kinds(reconcile(onec, wms, mp)) == {
        ("KT-101", "oversell_risk"), ("MG-200", "stock_1c_vs_wms"), ("MG-200", "price_mismatch"),
        ("PN-400", "lost_sales"), ("PN-401", "price_below_cost"), ("TS-500", "missing_on_mp"),
        ("NB-700", "missing_in_wms"), ("MG-201", "missing_in_1c")}


def test_tolerances_and_sorting():
    onec = {"A": Record("A", "a", 10, Decimal(100), Decimal(50))}
    wms = {"A": Record("A", "a", 10)}
    mp = {"A": Record("A", stock=11, price=Decimal("100.5"))}
    assert kinds(reconcile(onec, wms, mp, stock_tolerance=1, price_tolerance_pct=Decimal(1))) == set()
    items = reconcile(onec, wms, {"A": Record("A", stock=12, price=Decimal(40))})
    assert [d.kind for d in items] == ["oversell_risk", "price_below_cost"]  # both critical, sorted by kind
    assert items[1].proposed_price == Decimal(100)


def test_onec_bad_file(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("Артикул;Цена\n1;2\n", encoding="utf-8")
    with pytest.raises(sources.SourceError, match="нет колонок"):
        sources.read_onec(p)
    p.write_text("Номенклатура;Артикул;Остаток;Цена\nX;1;много;2\n", encoding="utf-8")
    with pytest.raises(sources.SourceError, match="строка 2"):
        sources.read_onec(p)
    with pytest.raises(sources.SourceError, match="недоступен"):
        sources.read_onec(tmp_path / "nope.csv")


def test_wms_is_read_only(env):
    cfg, _, _ = env
    from sqlalchemy import create_engine, text
    with create_engine(cfg.wms_database_url).connect() as conn:
        with pytest.raises(Exception, match="readonly"):
            conn.execute(text("DELETE FROM stock"))


def _client(handler):
    c = sources.OzonClient("http://x", "id", "key", backoff=0)
    c.http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    return c


def test_ozon_retries_429_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"items": [], "cursor": ""})
    assert _client(handler)._paged("/v4/product/info/stocks") == []
    assert len(calls) == 3


def test_ozon_gives_up_and_explains():
    with pytest.raises(sources.SourceError, match="503 после 5"):
        _client(lambda r: httpx.Response(503))._post("/p", {})
    with pytest.raises(sources.SourceError, match="Client-Id/Api-Key"):
        _client(lambda r: httpx.Response(403))._post("/p", {})


def test_ozon_repeating_cursor_does_not_loop_forever():
    def handler(request):
        return httpx.Response(200, json={"items": [{"offer_id": "A", "stocks": []}], "cursor": "same"})
    with pytest.raises(sources.SourceError, match="повторяющийся cursor"):
        _client(handler)._paged("/v4/product/info/stocks")
