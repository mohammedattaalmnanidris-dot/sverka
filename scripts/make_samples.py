"""Create demo sources: 1С CSV export, WMS SQLite database, Ozon mock data.
Each SKU is set up to trigger one known rule, so the expected report is known in advance."""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
(ROOT / "samples").mkdir(exist_ok=True)

# sku, name, 1С stock (by warehouse), 1С price, cost, WMS stock by zone, Ozon (fbo, reserved, price) or None
ITEMS = [
    ("KT-100", "Чайник электрический 1.7 л", [10, 6], "1 869,00", "1 399,00", {"A": 14, "B": 2}, (16, 0, 1869)),
    ("KT-101", "Чайник стеклянный 1.8 л", [4], "2 419,00", "1 790,00", {"A": 4}, (9, 0, 2419)),       # oversell
    ("MG-200", "Кружка керамическая 350 мл", [120], "389,00", "189,90", {"A": 118, "DEFECT": 5},
     (118, 0, 349)),                                                                                  # 1С≠WMS, price
    ("BL-300", "Блендер погружной 800 Вт", [0], "3 990,00", "2 990,00", {"A": 0}, (0, 0, 3990)),
    ("PN-400", "Сковорода 26 см", [25], "1 809,00", "1 350,00", {"A": 25}, (22, 2, 1809)),           # lost sales
    ("PN-401", "Сковорода гриль 28 см", [20], "2 809,00", "2 100,50", {"A": 20}, (20, 0, 1990)),      # below cost
    ("TS-500", "Тостер на 2 ломтика", [7], "2 199,00", "1 590,00", {"A": 7}, None),                   # not on Ozon
    ("NB-700", "Набор ножей 5 предметов", [5], "1 590,00", "1 200,00", None, None),                    # not in WMS
]
ONLY_OZON = [("MG-201", 3, 0, 599)]                                                                    # not in 1С

lines = ["Номенклатура;Артикул;Склад;Остаток;Цена;Себестоимость"]
for sku, name, stocks, price, cost, _, _ in ITEMS:
    for i, s in enumerate(stocks):
        lines.append(f"{name};{sku};Склад {i + 1};{s};{price};{cost}")
(ROOT / "samples" / "1c_export.csv").write_bytes(("\r\n".join(lines) + "\r\n").encode("cp1251"))

db = ROOT / "samples" / "wms.db"
db.unlink(missing_ok=True)
con = sqlite3.connect(db)
con.executescript("""
CREATE TABLE items (id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL);
CREATE TABLE stock (item_id INTEGER REFERENCES items(id), zone TEXT NOT NULL, qty INTEGER NOT NULL,
                    reserved INTEGER NOT NULL DEFAULT 0);
""")
for sku, name, _, _, _, zones, _ in ITEMS:
    if zones is None:
        continue
    item_id = con.execute("INSERT INTO items (sku, name) VALUES (?, ?)", (sku, name)).lastrowid
    for zone, qty in zones.items():
        con.execute("INSERT INTO stock VALUES (?, ?, ?, 0)", (item_id, zone, qty))
con.commit()
con.close()

ozon = []
pid = 100500
for sku, _, _, _, _, _, oz in ITEMS:
    if oz:
        pid += 1
        ozon.append({"offer_id": sku, "product_id": pid, "fbo": oz[0], "reserved": oz[1], "price": str(oz[2])})
for sku, fbo, res, price in ONLY_OZON:
    pid += 1
    ozon.append({"offer_id": sku, "product_id": pid, "fbo": fbo, "reserved": res, "price": str(price)})
(ROOT / "mock" / "ozon_data.json").write_text(json.dumps(ozon, ensure_ascii=False, indent=1), encoding="utf-8")
print("samples ready:", ROOT / "samples")
