"""Разбор сделок — тренажёр (просьба автора 09.11).

Автор видит график ровно на момент входа бота — без будущего: закрытые свечи до этой секунды плюс текущая свеча, собранная
из закрытых минуток её корзины — и записывает своё решение: пропустить, лонг или шорт, по рынку или лимиткой, стоп, тейк,
заметка. После «Готово» ему показывают, что сделал бот и чем кончилось, и сразу следующую ситуацию. Записи лежат в
data/learn/reviews.db — это размеченные примеры правильных входов, игнора, стопов и тейков для обучения (этап 3 ROADMAP)."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..lockdb import LockedDB

STEP = {"1": 60, "5": 300, "15": 900, "60": 3600, "240": 14400, "D": 86400}
DECISIONS = ("skip", "long", "short")
ORDERS = ("market", "limit")
BOTS = {"range": "ренж-бот", "setups": "бот по сетапам"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, bot TEXT, symbol TEXT, ts REAL, interval TEXT,
  price REAL, decision TEXT, order_type TEXT, limit_price REAL, stop REAL, take REAL, note TEXT,
  bot_side INTEGER, bot_entry REAL, bot_stop REAL, bot_tp REAL, bot_ret REAL, bot_reason TEXT, setup TEXT, score REAL);
CREATE UNIQUE INDEX IF NOT EXISTS reviews_key ON reviews(bot, symbol, ts);
"""
FIELDS = ("id", "created", "bot", "symbol", "ts", "interval", "price", "decision", "order_type", "limit_price", "stop", "take", "note",
          "bot_side", "bot_entry", "bot_stop", "bot_tp", "bot_ret", "bot_reason", "setup", "score")


class Reviews:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = LockedDB(sqlite3.connect(str(self.path), check_same_thread=False))   # ходят потоки HTTP-сервера
        self.db.executescript(SCHEMA)

    @staticmethod
    def key(bot: str, symbol: str, ts: float) -> str:
        return f"{bot}:{symbol.upper()}:{int(ts)}"

    def add(self, bot: str, symbol: str, ts: float, interval: str, price: float | None, decision: str, order_type: str,
            limit_price: float | None, stop: float | None, take: float | None, note: str, bot_info: dict | None = None) -> dict:
        if decision not in DECISIONS:
            raise ValueError(f"decision: {decision}")
        if order_type not in ORDERS:
            raise ValueError(f"order: {order_type}")
        b = bot_info or {}
        self.db.execute("DELETE FROM reviews WHERE bot=? AND symbol=? AND ts=?", (bot, symbol.upper(), int(ts)))   # перезапись той же ситуации
        cur = self.db.execute(
            "INSERT INTO reviews(created, bot, symbol, ts, interval, price, decision, order_type, limit_price, stop, take, note, "
            "bot_side, bot_entry, bot_stop, bot_tp, bot_ret, bot_reason, setup, score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), bot, symbol.upper(), int(ts), str(interval), price, decision, order_type, limit_price, stop, take, note[:1000],
             b.get("side"), b.get("entry"), b.get("stop"), b.get("tp"), b.get("ret"), b.get("reason"), b.get("setup"), b.get("score")))
        self.db.commit()
        return self.get(cur.lastrowid)

    def get(self, rid: int) -> dict | None:
        r = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM reviews WHERE id=?", (rid,)).fetchone()
        return dict(zip(FIELDS, tuple(r))) if r else None

    def done_keys(self) -> set[str]:
        return {self.key(b, s, t) for b, s, t in self.db.execute("SELECT bot, symbol, ts FROM reviews")}

    def list(self, limit: int = 50) -> list[dict]:
        return [dict(zip(FIELDS, tuple(r))) for r in self.db.execute(f"SELECT {', '.join(FIELDS)} FROM reviews ORDER BY created DESC LIMIT ?", (limit,))]

    def delete(self, rid: int) -> bool:
        n = self.db.execute("DELETE FROM reviews WHERE id=?", (rid,)).rowcount
        self.db.commit()
        return n > 0

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]


def merge_queue(range_trades: list[dict], range_positions: list[dict], setup_trades: list[dict], setup_positions: list[dict],
                done: set[str]) -> list[dict]:
    """Ситуации для разбора: входы обоих ботов (закрытые сделки и открытые позиции), новые первыми, уже разобранные — мимо.
    Одна монета в одну минуту у двух ботов — две ситуации: решения могут отличаться."""
    out = []
    for bot, rows, open_ in (("range", range_trades, False), ("range", range_positions, True),
                             ("setups", setup_trades, False), ("setups", setup_positions, True)):
        for r in rows:
            k = Reviews.key(bot, r["symbol"], r["entry_ts"])
            if k in done:
                continue
            out.append({"key": k, "bot": bot, "symbol": r["symbol"], "ts": float(r["entry_ts"]), "open": open_, "side": int(r["side"]),
                        "entry": r.get("entry"), "exit": r.get("exit"), "ret": r.get("ret"), "reason": r.get("reason"),
                        "stop": r.get("stop"), "tp": r.get("tp"), "lo": r.get("lo"), "hi": r.get("hi"),
                        "setup": r.get("setup"), "score": r.get("score")})
    out.sort(key=lambda s: -s["ts"])
    return out


def bars_until(bars, minute_bars, end_ts: float, step: int) -> list[list]:
    """Свечи «как будто сейчас end_ts»: только закрытые до этой секунды, плюс текущая свеча, собранная из закрытых минуток
    её корзины (будущее внутри свечи не показываем). Возвращает [[ts, o, h, l, c, v], ...] по возрастанию без повторов."""
    out = [[b.ts, b.o, b.h, b.l, b.c, b.v] for b in bars if b.ts + step <= end_ts]
    out.sort(key=lambda b: b[0])
    bucket = (int(end_ts) // step) * step
    if step > 60 and (not out or out[-1][0] < bucket):
        mins = sorted((m for m in minute_bars if bucket <= m.ts and m.ts + 60 <= end_ts), key=lambda m: m.ts)
        if mins:
            out.append([bucket, mins[0].o, max(m.h for m in mins), min(m.l for m in mins), mins[-1].c, sum(m.v for m in mins)])
    return out
