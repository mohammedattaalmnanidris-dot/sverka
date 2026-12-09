"""Three data sources, each normalised to {sku: Record}.

1С      — CSV export of stock and prices («Номенклатура;Артикул;Остаток;Цена;Себестоимость»), Windows-1251.
WMS     — warehouse database, read through a read-only connection with a parameterised query.
Ozon    — Seller API over HTTPS: stocks and prices, cursor pagination, retries on 429/5xx.
"""
from __future__ import annotations

import csv
import io
import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
from sqlalchemy import create_engine, text

log = logging.getLogger("sverka.sources")


class SourceError(RuntimeError):
    """A source could not be read; the run must fail loudly instead of reporting half the data."""


@dataclass
class Record:
    sku: str
    name: str | None = None
    stock: int | None = None
    price: Decimal | None = None
    cost: Decimal | None = None


def _money(value: str) -> Decimal | None:
    v = (value or "").replace(" ", "").replace(" ", "").replace(",", ".")
    if not v:
        return None
    try:
        return Decimal(v).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ValueError(f"не число: {value!r}") from None


# ---------------- 1С ----------------

def read_onec(path: Path) -> dict[str, Record]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SourceError(f"1С: файл выгрузки недоступен: {exc}") from exc
    try:
        text_ = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text_ = raw.decode("cp1251")
    reader = csv.DictReader(io.StringIO(text_), delimiter=";")
    need = {"Артикул", "Номенклатура", "Остаток", "Цена"}
    if not reader.fieldnames or not need <= set(reader.fieldnames):
        raise SourceError(f"1С: в выгрузке нет колонок {sorted(need - set(reader.fieldnames or []))}")
    out: dict[str, Record] = {}
    for line_no, row in enumerate(reader, start=2):
        sku = (row["Артикул"] or "").strip()
        if not sku:
            continue
        try:
            stock = int(Decimal((row["Остаток"] or "0").replace(",", ".").replace(" ", "")))
            rec = Record(sku, row["Номенклатура"].strip(), stock, _money(row["Цена"]),
                         _money(row.get("Себестоимость") or ""))
        except (ValueError, InvalidOperation) as exc:
            raise SourceError(f"1С: строка {line_no} ({sku}): {exc}") from exc
        if sku in out:  # 1С can list one SKU per warehouse: sum stock
            out[sku].stock = (out[sku].stock or 0) + stock
        else:
            out[sku] = rec
    log.info("1c loaded", extra={"items": len(out)})
    return out


# ---------------- WMS ----------------

WMS_QUERY = text("""
    SELECT i.sku, i.name, COALESCE(SUM(s.qty - s.reserved), 0) AS available
    FROM items i LEFT JOIN stock s ON s.item_id = i.id AND s.zone <> :excluded_zone
    GROUP BY i.sku, i.name
""")


def read_wms(url: str) -> dict[str, Record]:
    try:
        engine = create_engine(url)
        with engine.connect() as conn:
            rows = conn.execute(WMS_QUERY, {"excluded_zone": "DEFECT"}).all()
        engine.dispose()
    except Exception as exc:
        raise SourceError(f"WMS: {exc.__class__.__name__}: {exc}") from exc
    out = {r.sku: Record(r.sku, r.name, int(r.available)) for r in rows}
    log.info("wms loaded", extra={"items": len(out)})
    return out


# ---------------- Ozon Seller API ----------------

class OzonClient:
    """Minimal Ozon Seller API client. Endpoints and fields follow the public docs
    (docs.ozon.ru/api/seller); versions are configurable because Ozon moves them."""
    STOCKS = "/v4/product/info/stocks"
    PRICES = "/v5/product/info/prices"
    IMPORT_PRICES = "/v1/product/import/prices"

    def __init__(self, base_url: str, client_id: str, api_key: str, transport: httpx.BaseTransport | None = None,
                 retries: int = 4, backoff: float = 0.5):
        self.http = httpx.Client(base_url=base_url, timeout=httpx.Timeout(20, connect=5), transport=transport,
                                 headers={"Client-Id": client_id, "Api-Key": api_key})
        self.retries, self.backoff = retries, backoff

    def _post(self, path: str, body: dict) -> dict:
        for attempt in range(self.retries + 1):
            try:
                r = self.http.post(path, json=body)
            except httpx.TransportError as exc:
                if attempt == self.retries:
                    raise SourceError(f"Ozon {path}: нет соединения ({exc.__class__.__name__})") from exc
                time.sleep(self.backoff * 2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.retries:
                    raise SourceError(f"Ozon {path}: HTTP {r.status_code} после {attempt + 1} попыток")
                wait = float(r.headers.get("Retry-After", self.backoff * 2 ** attempt))
                log.warning("ozon retry", extra={"path": path, "status": r.status_code, "wait": wait})
                time.sleep(wait)
                continue
            if r.status_code in (401, 403):
                raise SourceError(f"Ozon {path}: доступ запрещён ({r.status_code}) — проверьте Client-Id/Api-Key")
            if r.status_code >= 400:
                raise SourceError(f"Ozon {path}: HTTP {r.status_code}: {r.text[:300]}")
            return r.json()
        raise AssertionError("unreachable")

    def _paged(self, path: str) -> list[dict]:
        items, cursor, seen = [], "", set()
        while True:
            data = self._post(path, {"filter": {"visibility": "ALL"}, "cursor": cursor, "limit": 1000})
            items.extend(data.get("items", []))
            cursor = data.get("cursor") or ""
            if not cursor or not data.get("items"):
                return items
            if cursor in seen:  # protects from an endless loop if the API repeats a cursor
                raise SourceError(f"Ozon {path}: повторяющийся cursor")
            seen.add(cursor)

    def read(self) -> dict[str, Record]:
        out: dict[str, Record] = {}
        for it in self._paged(self.STOCKS):
            present = sum(int(s.get("present", 0)) - int(s.get("reserved", 0)) for s in it.get("stocks", []))
            out[it["offer_id"]] = Record(it["offer_id"], stock=present)
        for it in self._paged(self.PRICES):
            rec = out.setdefault(it["offer_id"], Record(it["offer_id"]))
            rec.price = Decimal(str(it["price"]["price"])).quantize(Decimal("0.01"))
        log.info("ozon loaded", extra={"items": len(out)})
        return out

    def set_price(self, sku: str, price: Decimal) -> dict:
        data = self._post(self.IMPORT_PRICES, {"prices": [
            {"offer_id": sku, "price": str(price), "old_price": "0", "currency_code": "RUB"}]})
        result = (data.get("result") or [{}])[0]
        if not result.get("updated"):
            raise SourceError(f"Ozon отклонил цену для {sku}: {result.get('errors')}")
        return result
