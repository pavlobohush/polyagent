"""Правка записанного фандинга по истории выплат биржи.

22.11.2026: часы ноутбука отставали от биржи на 5.8 с, и бумажные книги с 15–18.11 теряли выплаты фандинга на Binance (шорт
ZKC заплатил по книге 1.30$ вместо 15.84$). Саму причину чинит `paper.settle_funding`; этот модуль исправляет уже записанное.
Как работает. Скрипт сверки (reports/2026-11-22-scripts/e4_make_fix.py) считает по истории выплат биржи, сколько фандинга
на самом деле пришлось на каждую сделку и открытую позицию, и кладёт поправки в DATA_DIR/funding_fix.request. Сканер при
старте, ДО загрузки книг, применяет файл: у сделки меняются `funding`, `pnl` (итог = прежний итог + прежний фандинг − новый)
и `ret`; у открытой позиции — `funding`. Прежние значения сохраняются в таблице paper_funding_fix. Поправка применяется,
только если строка та же (монета, время входа) и её фандинг равен тому, с которым поправка считалась, — второй раз файл
ничего не испортит. Всё одной транзакцией: ошибка — база не тронута.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .paper_archive import BOOKS

REQUEST = "funding_fix.request"
LOG_TABLE = "paper_funding_fix"
TRADE_TABLES = {b[2] for b in BOOKS}
POS_TABLES = {b[3] for b in BOOKS}


def apply_fix(db, path: Path) -> dict:
    """Применить файл поправок; вернуть сводку {trades, positions, skipped, delta: {таблица: на сколько изменился итог}, text}."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    now = time.time()
    res = {"trades": 0, "positions": 0, "skipped": 0, "delta": {}, "funding": 0.0}
    try:
        db.execute(f"CREATE TABLE IF NOT EXISTS {LOG_TABLE} (ts REAL, tbl TEXT, row_id INTEGER, symbol TEXT, entry_ts REAL, "
                   "funding_old REAL, funding_new REAL, pnl_old REAL, pnl_new REAL)")
        for r in data.get("trades", []):
            tbl = r.get("table")
            if tbl not in TRADE_TABLES:
                res["skipped"] += 1
                continue
            cur = db.execute(f"SELECT funding, pnl, notional, symbol, entry_ts FROM {tbl} WHERE id = ?", (r["id"],)).fetchone()
            if (cur is None or cur[3] != r["symbol"] or abs(cur[4] - r["entry_ts"]) > 1e-3
                    or abs((cur[0] or 0.0) - r["funding_old"]) > 1e-9):
                res["skipped"] += 1                              # строка не та или её уже правили
                continue
            f_old, pnl_old, notional = cur[0] or 0.0, cur[1], cur[2]
            f_new = float(r["funding_new"])
            pnl_new = pnl_old + f_old - f_new
            db.execute(f"UPDATE {tbl} SET funding = ?, pnl = ?, ret = ? WHERE id = ?", (f_new, pnl_new, pnl_new / notional if notional else 0.0, r["id"]))
            db.execute(f"INSERT INTO {LOG_TABLE} VALUES (?,?,?,?,?,?,?,?,?)", (now, tbl, r["id"], cur[3], cur[4], f_old, f_new, pnl_old, pnl_new))
            res["trades"] += 1
            res["delta"][tbl] = res["delta"].get(tbl, 0.0) + (pnl_new - pnl_old)
            res["funding"] += f_new - f_old
        for r in data.get("positions", []):
            tbl = r.get("table")
            if tbl not in POS_TABLES:
                res["skipped"] += 1
                continue
            cur = db.execute(f"SELECT funding, entry_ts FROM {tbl} WHERE symbol = ?", (r["symbol"],)).fetchone()
            if cur is None or abs(cur[1] - r["entry_ts"]) > 1e-3 or abs((cur[0] or 0.0) - r["funding_old"]) > 1e-9:
                res["skipped"] += 1                              # позиция закрылась, переоткрылась или успела получить выплату
                continue
            f_new = float(r["funding_new"])
            db.execute(f"UPDATE {tbl} SET funding = ? WHERE symbol = ?", (f_new, r["symbol"]))
            db.execute(f"INSERT INTO {LOG_TABLE} VALUES (?,?,?,?,?,?,?,?,?)", (now, tbl, None, r["symbol"], cur[1], cur[0] or 0.0, f_new, None, None))
            res["positions"] += 1
            res["funding"] += f_new - (cur[0] or 0.0)
        db.commit()
    except Exception:
        db.rollback()
        raise
    total = sum(res["delta"].values())
    res["text"] = (f"💸 фандинг исправлен по истории биржи: сделок {res['trades']}, открытых позиций {res['positions']}, пропущено {res['skipped']}; "
                   f"фандинга дописано {res['funding']:+.2f}$, итог закрытых сделок изменился на {total:+.2f}$ (прежние значения — в таблице {LOG_TABLE})")
    return res
