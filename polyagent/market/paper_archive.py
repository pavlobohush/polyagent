"""Архив бумажных книг и учёт с чистого листа (11.11.2026, просьба автора).

Как работает. Файл-запрос DATA_DIR/paper_reset.request (его создаёт `pa paper --reset`) сканер проверяет при старте,
до того как книги загрузятся в память. Если запрос есть:
1. все сделки и открытые позиции всех книг (ренж-бот, по сетапам, скальп, ренж-скальп, разгон) копируются в новую папку
   DATA_DIR/archive/paper-<дата>_<время>/: отдельная база paper.db с теми же таблицами, CSV для Excel по каждой книге
   (сделки и открытые позиции) и summary.md с итогами — открытые позиции в нём оценены по ценам на момент сброса так,
   как если бы их закрыли по рынку (с комиссией и проскальзыванием);
2. копия сверяется с оригиналом по числу строк, и только потом таблицы книг очищаются — одной транзакцией;
3. время сброса пишется в paper_meta (дашборд показывает «учёт с …»), запрос переименовывается в .done.
Если что-то пошло не так, книги не трогаются, а запрос переименовывается в .failed.
Открытые позиции не закрываются фиктивными сделками: в архиве они остаются позициями со своей оценкой."""
from __future__ import annotations

import csv
import sqlite3
import time
from pathlib import Path

from .paper import Costs

REQUEST = "paper_reset.request"
BOOKS = (  # ключ, название, таблица сделок, таблица позиций
    ("range", "Ренж-бот", "paper_trades", "paper_positions"),
    ("setups", "Бумага по сетапам", "paper_setup_trades", "paper_setup_positions"),
    ("scalp", "Скальп-бот", "paper_scalp_trades", "paper_scalp_positions"),
    ("rscalp", "Ренж-скальп", "paper_rscalp_trades", "paper_rscalp_positions"),
    ("pump", "Разгон тихой монеты", "paper_pump_trades", "paper_pump_positions"),
    ("spike", "Всплеск часа", "paper_spike_trades", "paper_spike_positions"),
    ("liqp", "Разгон с ликвидациями", "paper_liqp_trades", "paper_liqp_positions"),
    ("multi", "Мульти-бот", "paper_multi_trades", "paper_multi_positions"),
)
EXTRA = ("paper_setup_flips", "paper_skips")   # кулдауны переворотов книги по сетапам и журнал пропусков — в архив и с нуля
META = "paper_meta"
SCHEMA_META = f"CREATE TABLE IF NOT EXISTS {META} (key TEXT PRIMARY KEY, value TEXT)"


def reset_since(db) -> float | None:
    """Когда начат текущий учёт бумажных книг (последний сброс), или None, если сброса не было."""
    db.execute(SCHEMA_META)
    row = db.execute(f"SELECT value FROM {META} WHERE key='reset_ts'").fetchone()
    try:
        return float(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def _tables(db) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _read(db, table: str) -> tuple[list[str], list[tuple]]:
    cur = db.execute(f"SELECT * FROM {table}")
    cols = [d[0] for d in cur.description]
    return cols, [tuple(r) for r in cur.fetchall()]


# ---------- CSV для Excel: «;», десятичная запятая, UTF-8 с BOM (как data/setups_history.csv) ----------

def _dt(ts) -> str:
    return time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(ts)) if ts else ""


def _n(x, fmt: str = ".8g") -> str:
    if x is None or x == "":
        return ""
    return format(float(x), fmt).replace(".", ",")


def _side(side) -> str:
    return "лонг" if (side or 0) > 0 else "шорт"


def _trade_csv(path: Path, rows: list[dict]) -> None:
    has_setup = any("setup" in r for r in rows)
    head = ["монета", "сторона", "вход", "выход", "цена входа", "цена выхода", "причина", "сумма $", "итог $", "итог %",
            "R", "риск $", "комиссии $", "фандинг $", "держали, ч", "оборот за сутки $"]
    head += ["сетап", "балл"] if has_setup else ["низ коридора", "верх коридора"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(head)
        for r in rows:
            risk = r.get("risk") or 0.0
            line = [r["symbol"], _side(r["side"]), _dt(r["entry_ts"]), _dt(r["exit_ts"]), _n(r["entry"]), _n(r["exit"]), r["reason"],
                    _n(r["notional"], ".2f"), _n(r["pnl"], ".2f"), _n((r["ret"] or 0) * 100, ".2f"),
                    _n(r["pnl"] / risk, ".2f") if risk > 0 else "", _n(risk, ".2f") if risk > 0 else "",
                    _n(r["fees"], ".2f"), _n(r["funding"], ".2f"), _n((r["exit_ts"] - r["entry_ts"]) / 3600, ".1f"),
                    _n(r.get("turnover") or 0, ".0f")]
            line += [r.get("setup") or "", _n(r.get("score"), "g")] if has_setup else [_n(r.get("lo")), _n(r.get("hi"))]
            w.writerow(line)


def _position_csv(path: Path, rows: list[dict]) -> None:
    has_setup = any("setup" in r for r in rows)
    head = ["монета", "сторона", "вход", "цена входа", "стоп", "цель", "сумма $", "риск $", "цена при сбросе",
            "итог, если закрыть по рынку $", "R", "держали, ч"]
    head += ["сетап", "балл"] if has_setup else ["низ коридора", "верх коридора"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(head)
        for r in rows:
            risk = r.get("risk") or 0.0
            net = r.get("net")
            line = [r["symbol"], _side(r["side"]), _dt(r["entry_ts"]), _n(r["entry"]), _n(r["stop"]), _n(r["tp"]) if r.get("tp") else "",
                    _n(r["notional"], ".2f"), _n(risk, ".2f") if risk > 0 else "", _n(r.get("price")),
                    _n(net, ".2f") if net is not None else "", _n(net / risk, ".2f") if net is not None and risk > 0 else "",
                    _n((r["reset_ts"] - r["entry_ts"]) / 3600, ".1f")]
            line += [r.get("setup") or "", _n(r.get("score"), "g")] if has_setup else [_n(r.get("lo")), _n(r.get("hi"))]
            w.writerow(line)


# ---------- архив и сброс ----------

def _value(pos: dict, price: float | None, c: Costs) -> float | None:
    """Итог открытой позиции, если закрыть её по рынку по цене price: нереализованный результат минус комиссия и проскальзывание."""
    if not price or not pos.get("entry"):
        return None
    unreal = pos["side"] * (price / pos["entry"] - 1) * pos["notional"] - (pos.get("fees") or 0) - (pos.get("funding") or 0)
    return unreal - pos["notional"] * (c.taker + c.slip)


def _new_dir(root: Path, now: float) -> Path:
    base = root / f"paper-{time.strftime('%Y-%m-%d_%H%M', time.localtime(now))}"
    out, i = base, 2
    while out.exists():
        out, i = base.with_name(f"{base.name}-{i}"), i + 1
    out.mkdir(parents=True)
    return out


def archive_and_reset(db, root: Path, prices: dict[str, float] | None = None, c: Costs | None = None,
                      label: str = "", now: float | None = None) -> dict:
    """Сохраняет книги в новую папку внутри root и очищает их. Возвращает итоги по книгам и путь к архиву.
    Бросает исключение до очистки, если копия не сошлась с оригиналом — тогда книги остаются как были."""
    prices, c, now = prices or {}, c or Costs(), now or time.time()
    have = _tables(db)
    tables = [t for _, _, tt, pt in BOOKS for t in (tt, pt) if t in have] + [t for t in EXTRA if t in have]
    data = {t: _read(db, t) for t in tables}
    out = _new_dir(Path(root), now)

    arc = sqlite3.connect(str(out / "paper.db"))
    try:
        for t in tables:
            sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()[0]
            arc.execute(sql)
            cols, rows = data[t]
            arc.executemany(f"INSERT INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows)
        arc.execute("CREATE TABLE reset_meta (key TEXT PRIMARY KEY, value TEXT)")
        arc.executemany("INSERT INTO reset_meta VALUES (?,?)", [("reset_ts", str(now)), ("reset_time", _dt(now)), ("label", label)])
        held = sorted({r[0] for _, _, _, pt in BOOKS if pt in data for r in data[pt][1]})
        arc.execute("CREATE TABLE reset_prices (symbol TEXT PRIMARY KEY, price REAL)")
        arc.executemany("INSERT INTO reset_prices VALUES (?,?)", [(s, prices[s]) for s in held if prices.get(s)])
        arc.commit()
        for t in tables:                                   # копия должна сойтись с оригиналом, иначе ничего не стираем
            got = arc.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            if got != len(data[t][1]):
                raise RuntimeError(f"архив {t}: {got} строк вместо {len(data[t][1])}")
    finally:
        arc.close()

    books, lines = {}, []
    for key, name, tt, pt in BOOKS:
        trades = [dict(zip(data[tt][0], r)) for r in data[tt][1]] if tt in data else []
        positions = [dict(zip(data[pt][0], r)) for r in data[pt][1]] if pt in data else []
        for p in positions:
            p["price"] = prices.get(p["symbol"])
            p["net"] = _value(p, p["price"], c)
            p["reset_ts"] = now
        trades.sort(key=lambda r: r["exit_ts"])
        positions.sort(key=lambda r: r["entry_ts"])
        _trade_csv(out / f"{key}_trades.csv", trades)
        _position_csv(out / f"{key}_open.csv", positions)
        rs = [t["pnl"] / t["risk"] for t in trades if (t.get("risk") or 0) > 0]
        priced = [p for p in positions if p["net"] is not None]
        b = {"name": name, "trades": len(trades), "pnl": sum(t["pnl"] for t in trades), "wins": sum(1 for t in trades if t["pnl"] > 0),
             "r": sum(rs), "n_r": len(rs), "t0": min((t["entry_ts"] for t in trades), default=None),
             "t1": max((t["exit_ts"] for t in trades), default=None), "open": len(positions), "open_priced": len(priced),
             "open_net": sum(p["net"] for p in priced),
             "open_r": sum(p["net"] / p["risk"] for p in priced if (p.get("risk") or 0) > 0)}
        b["total"] = b["pnl"] + b["open_net"]
        books[key] = b
        if not (b["trades"] or b["open"]):
            continue
        lines += [f"## {name}", "",
                  f"- закрытых сделок: {b['trades']}" + (f", с {_dt(b['t0'])[:16]} по {_dt(b['t1'])[:16]}" if b["trades"] else ""),
                  f"- итог закрытых: {b['pnl']:+.2f}$" + (f", {b['r']:+.1f}R (риск известен у {b['n_r']} из {b['trades']})" if b["n_r"] else "")
                  + (f", в плюсе {b['wins']} из {b['trades']} ({b['wins'] / b['trades'] * 100:.0f}%)" if b["trades"] else ""),
                  f"- открытых позиций на момент сброса: {b['open']}"
                  + (f"; если закрыть их по рынку по ценам сброса: {b['open_net']:+.2f}$, {b['open_r']:+.1f}R" if priced else "")
                  + (f" (без цены: {b['open'] - b['open_priced']})" if b["open"] > b["open_priced"] else ""),
                  f"- **вместе: {b['total']:+.2f}$**", ""]
    head = [f"# Бумажные книги до сброса {_dt(now)[:16]}", ""]
    if label:
        head += [f"Метка: {label}", ""]
    head += ["Суммы — при тех правилах, что действовали в момент сделки (размер позиции, цели и стопы менялись по ходу).",
             "Файлы: paper.db — те же таблицы, что были в market.db; *_trades.csv — закрытые сделки; *_open.csv — открытые позиции",
             "с оценкой по ценам сброса (reset_prices в paper.db). CSV открываются в Excel: разделитель «;», десятичная запятая.", ""]
    (out / "summary.md").write_text("\n".join(head + lines), encoding="utf-8")

    db.execute(SCHEMA_META)
    db.commit()
    deleted = {}
    try:
        for t in tables:
            deleted[t] = len(data[t][1])
            db.execute(f"DELETE FROM {t}")
        db.executemany(f"INSERT OR REPLACE INTO {META}(key, value) VALUES (?,?)",
                       [("reset_ts", str(now)), ("reset_archive", str(out)), ("reset_label", label)])
        db.commit()
    except Exception:
        db.rollback()
        raise
    text = (f"🗄 бумажные книги сохранены в {out} и очищены — учёт с {_dt(now)[:16]}: "
            + "; ".join(f"{b['name'].lower()} {b['trades']} сделок ({b['pnl']:+.0f}$) и {b['open']} позиций "
                        f"({b['open_net']:+.0f}$ по ценам сброса)" for b in books.values() if b["trades"] or b["open"]))
    return {"dir": str(out), "books": books, "deleted": deleted, "ts": now, "text": text}
