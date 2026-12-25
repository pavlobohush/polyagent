"""Дозапись поля в снимки признаков (колонка ctx) уже существующих сделок и открытых позиций.

23.11.2026: у ренж-скальпа появились метки формы входа (`edge`: монета, подход, снятие). Новые сделки получают их на входе;
прошлым сделкам метки посчитаны задним числом по свечам (reports/2026-11-23-scripts/g4_live_labels.py) — тем же расчётом,
что работает вживую. Этот модуль кладёт их в базу.

Файл DATA_DIR/ctx_patch.request: {"key": "edge", "trades": [{"table", "id", "symbol", "entry_ts", "value"}],
"positions": [{"table", "symbol", "entry_ts", "value"}]}. Сканер применяет его при старте, ДО загрузки книг (их состояние
потом живёт в памяти), одной транзакцией. Поле дописывается, только если строка та же (монета, время входа) и такого поля в
снимке ещё нет: живую разметку файл не затирает, повторное применение ничего не меняет. Деньги и уровни сделок не трогаются.
"""
from __future__ import annotations

import json
from pathlib import Path

from .paper_archive import BOOKS

REQUEST = "ctx_patch.request"
TRADE_TABLES = {b[2] for b in BOOKS}
POS_TABLES = {b[3] for b in BOOKS}


def _with_key(ctx_json, key: str, value):
    """Снимок с дописанным полем или None, если поле уже есть либо снимок не разобрать."""
    try:
        c = json.loads(ctx_json) if ctx_json else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(c, dict) or key in c:
        return None
    c[key] = value
    return json.dumps(c, ensure_ascii=False, separators=(",", ":"))


def apply_patch(db, path: Path) -> dict:
    """Применить файл; вернуть {key, trades, positions, skipped, text}."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    key = data["key"]
    if not isinstance(key, str) or not key:
        raise ValueError("нет имени поля")
    res = {"key": key, "trades": 0, "positions": 0, "skipped": 0}
    try:
        for r in data.get("trades", []):
            tbl = r.get("table")
            if tbl not in TRADE_TABLES:
                res["skipped"] += 1
                continue
            cur = db.execute(f"SELECT ctx, symbol, entry_ts FROM {tbl} WHERE id = ?", (r["id"],)).fetchone()
            new = _with_key(cur[0], key, r["value"]) if cur and cur[1] == r["symbol"] and abs(cur[2] - r["entry_ts"]) <= 1e-3 else None
            if new is None:
                res["skipped"] += 1
                continue
            db.execute(f"UPDATE {tbl} SET ctx = ? WHERE id = ?", (new, r["id"]))
            res["trades"] += 1
        for r in data.get("positions", []):
            tbl = r.get("table")
            if tbl not in POS_TABLES:
                res["skipped"] += 1
                continue
            cur = db.execute(f"SELECT ctx, entry_ts FROM {tbl} WHERE symbol = ?", (r["symbol"],)).fetchone()
            new = _with_key(cur[0], key, r["value"]) if cur and abs(cur[1] - r["entry_ts"]) <= 1e-3 else None
            if new is None:
                res["skipped"] += 1
                continue
            db.execute(f"UPDATE {tbl} SET ctx = ? WHERE symbol = ?", (new, r["symbol"]))
            res["positions"] += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    res["text"] = (f"🏷 в снимки дописано поле «{key}»: сделок {res['trades']}, открытых позиций {res['positions']}, "
                   f"пропущено {res['skipped']} (поле уже есть или строка другая)")
    return res
