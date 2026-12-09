"""Reconciliation rules. Pure functions: easy to test, no I/O."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .sources import Record

KINDS = {
    "missing_in_1c": ("critical", "Товар продаётся на маркетплейсе, но его нет в 1С"),
    "oversell_risk": ("critical", "На маркетплейсе остаток больше, чем доступно на складе: риск продажи без товара"),
    "price_below_cost": ("critical", "Цена на маркетплейсе ниже себестоимости"),
    "missing_on_mp": ("warning", "Товар есть на складе, но не выставлен на маркетплейсе"),
    "lost_sales": ("warning", "На маркетплейсе остаток меньше, чем на складе: недополученные продажи"),
    "price_mismatch": ("warning", "Цена на маркетплейсе отличается от цены в 1С"),
    "stock_1c_vs_wms": ("warning", "Остаток в 1С не совпадает с фактическим на складе"),
    "missing_in_wms": ("info", "Товар есть в 1С, но не заведён в WMS"),
}


@dataclass
class Discrepancy:
    sku: str
    name: str | None
    kind: str
    details: str
    onec: str | None = None
    wms: str | None = None
    mp: str | None = None
    proposed_price: Decimal | None = None

    @property
    def severity(self) -> str:
        return KINDS[self.kind][0]


def _s(v) -> str | None:
    return None if v is None else str(v)


def reconcile(onec: dict[str, Record], wms: dict[str, Record], mp: dict[str, Record],
              stock_tolerance: int = 0, price_tolerance_pct: Decimal = Decimal(1)) -> list[Discrepancy]:
    out: list[Discrepancy] = []
    for sku in sorted(set(onec) | set(wms) | set(mp)):
        c, w, m = onec.get(sku), wms.get(sku), mp.get(sku)
        name = (c and c.name) or (w and w.name)

        def add(kind, details, **kw):
            out.append(Discrepancy(sku, name, kind, details, _s(c and c.stock), _s(w and w.stock),
                                   _s(m and m.stock), **kw))

        if m and not c:
            add("missing_in_1c", KINDS["missing_in_1c"][1])
        if c and not w:
            add("missing_in_wms", KINDS["missing_in_wms"][1])
        if w and not m and (w.stock or 0) > 0:
            add("missing_on_mp", f"на складе {w.stock} шт.")

        if w and m and m.stock is not None:
            diff = m.stock - (w.stock or 0)
            if diff > stock_tolerance:
                add("oversell_risk", f"маркетплейс {m.stock} шт. > склад {w.stock} шт. (на {diff} больше)")
            elif -diff > stock_tolerance:
                add("lost_sales", f"маркетплейс {m.stock} шт. < склад {w.stock} шт. (на {-diff} меньше)")
        if c and w and c.stock is not None and abs(c.stock - (w.stock or 0)) > stock_tolerance:
            add("stock_1c_vs_wms", f"1С {c.stock} шт., склад {w.stock} шт.")

        if m and m.price is not None and c:
            if c.cost is not None and m.price < c.cost:
                add("price_below_cost", f"цена {m.price} < себестоимость {c.cost}",
                    proposed_price=c.price if c.price and c.price > c.cost else None)
            elif c.price:
                pct = abs(m.price - c.price) / c.price * 100
                if pct > price_tolerance_pct:
                    add("price_mismatch", f"маркетплейс {m.price}, 1С {c.price} (отклонение {pct:.1f}%)",
                        proposed_price=c.price)
    order = {"critical": 0, "warning": 1, "info": 2}
    out.sort(key=lambda d: (order[d.severity], d.kind, d.sku))
    return out


def summary(items: list[Discrepancy]) -> dict:
    by_kind: dict[str, int] = {}
    for d in items:
        by_kind[d.kind] = by_kind.get(d.kind, 0) + 1
    return {"total": len(items), "critical": sum(d.severity == "critical" for d in items),
            "warning": sum(d.severity == "warning" for d in items), "by_kind": by_kind}
