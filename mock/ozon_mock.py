"""Local stand-in for the Ozon Seller API (same paths, headers and response shapes) for demos and tests.
Data: mock/ozon_data.json. Run: uvicorn mock.ozon_mock:app --port 8031"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request

DATA = Path(__file__).with_name("ozon_data.json")
PAGE = 3  # small page so pagination is really exercised

app = FastAPI(title="Ozon Seller API mock")


def _check(client_id: str, api_key: str):
    if not client_id or not api_key:
        raise HTTPException(401, {"code": 16, "message": "Client-Id and Api-Key headers are required"})


def _load() -> list[dict]:
    return json.loads(DATA.read_text(encoding="utf-8"))


def _page(items: list[dict], cursor: str, limit: int):
    start = int(cursor or 0)
    size = min(limit, PAGE)
    chunk = items[start:start + size]
    nxt = str(start + size) if start + size < len(items) else ""
    return chunk, nxt


@app.post("/v4/product/info/stocks")
async def stocks(request: Request, client_id: str = Header("", alias="Client-Id"),
                 api_key: str = Header("", alias="Api-Key")):
    _check(client_id, api_key)
    body = await request.json()
    chunk, nxt = _page(_load(), body.get("cursor", ""), body.get("limit", 100))
    return {"items": [{"offer_id": p["offer_id"], "product_id": p["product_id"],
                       "stocks": [{"type": "fbo", "present": p["fbo"], "reserved": p["reserved"]}]} for p in chunk],
            "cursor": nxt, "total": len(_load())}


@app.post("/v5/product/info/prices")
async def prices(request: Request, client_id: str = Header("", alias="Client-Id"),
                 api_key: str = Header("", alias="Api-Key")):
    _check(client_id, api_key)
    body = await request.json()
    chunk, nxt = _page(_load(), body.get("cursor", ""), body.get("limit", 100))
    return {"items": [{"offer_id": p["offer_id"], "product_id": p["product_id"],
                       "price": {"price": p["price"], "currency_code": "RUB"}} for p in chunk],
            "cursor": nxt, "total": len(_load())}


@app.post("/v1/product/import/prices")
async def import_prices(request: Request, client_id: str = Header("", alias="Client-Id"),
                        api_key: str = Header("", alias="Api-Key")):
    _check(client_id, api_key)
    items = _load()
    result = []
    for p in (await request.json())["prices"]:
        target = next((i for i in items if i["offer_id"] == p["offer_id"]), None)
        if target is None:
            result.append({"offer_id": p["offer_id"], "updated": False,
                           "errors": [{"code": "NOT_FOUND", "message": "product not found"}]})
            continue
        target["price"] = p["price"]
        result.append({"offer_id": p["offer_id"], "updated": True, "errors": []})
    DATA.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"result": result}
