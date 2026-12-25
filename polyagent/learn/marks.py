"""Метки автора на графике. Хранятся в data/learn/marks.db, показываются на графиках,
экспортируются с признаками на момент метки — это размеченные примеры для обучения (этап 3 ROADMAP).
"""
import csv
import json
import sqlite3

from ..lockdb import LockedDB
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS marks (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, symbol TEXT, ts REAL, price REAL,
  interval TEXT, side INTEGER, kind TEXT, note TEXT, source TEXT DEFAULT 'user');
CREATE INDEX IF NOT EXISTS marks_sym ON marks(symbol, ts);
"""
KINDS = ["вкат после закола хая", "вкат после закола лоя", "набор лимитом", "спуф", "вынос стопов", "пробой с ретестом",
         "набор шортов", "капитуляция", "стена держит", "другое"]


class Marks:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = LockedDB(sqlite3.connect(str(self.path), check_same_thread=False))   # /api/marks ходит из потоков HTTP-сервера
        self.db.executescript(SCHEMA)

    def add(self, symbol: str, ts: float, price: float, interval: str = "60", side: int = 0, kind: str = "", note: str = "",
            source: str = "user") -> dict:
        cur = self.db.execute("INSERT INTO marks(created, symbol, ts, price, interval, side, kind, note, source) VALUES (?,?,?,?,?,?,?,?,?)",
                              (time.time(), symbol.upper(), float(ts), float(price), str(interval), int(side), kind[:60], note[:500], source))
        self.db.commit()
        return self.get(cur.lastrowid)

    def get(self, mark_id: int) -> dict | None:
        r = self.db.execute("SELECT id, created, symbol, ts, price, interval, side, kind, note, source FROM marks WHERE id=?", (mark_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, symbol: str | None = None, limit: int = 300, since: float | None = None) -> list[dict]:
        q, args = "SELECT id, created, symbol, ts, price, interval, side, kind, note, source FROM marks", []
        conds = []
        if symbol:
            conds.append("symbol=?")
            args.append(symbol.upper())
        if since is not None:
            conds.append("ts>=?")
            args.append(since)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        return [self._row(r) for r in self.db.execute(q + " ORDER BY ts DESC LIMIT ?", args + [limit])]

    def delete(self, mark_id: int) -> bool:
        n = self.db.execute("DELETE FROM marks WHERE id=?", (mark_id,)).rowcount
        self.db.commit()
        return n > 0

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM marks").fetchone()[0]

    @staticmethod
    def _row(r) -> dict:
        return {"id": r[0], "created": r[1], "symbol": r[2], "ts": r[3], "price": r[4], "interval": r[5], "side": r[6], "kind": r[7],
                "note": r[8], "source": r[9]}


def mark_features(lake, mark: dict) -> dict | None:
    """Признаки сканера на момент метки (по часовым свечам озера до метки, OI/доля лонгов/фандинг) + что было после:
    ход через 1/4/24 ч. None, если истории нет."""
    import bisect
    from ..market.ranges import detect_range
    from ..market.setups import Inputs, compute_factors
    from .dataset import HOUR, make_features
    bars = lake.load(mark["symbol"], "60")
    if len(bars) < 400:
        return None
    ts_list = [int(b.ts) for b in bars]
    i = bisect.bisect_right(ts_list, mark["ts"]) - 1     # последняя свеча, начавшаяся не позже метки
    if i < 336:
        return None
    window = bars[i - 335: i + 1]
    t = int(bars[i].ts)
    oi = lake.aux(mark["symbol"], "oi", t - 48 * HOUR, t + 1)
    lsr = lake.aux(mark["symbol"], "lsr", t - 25 * HOUR, t + 1)
    fund = lake.aux(mark["symbol"], "funding", t - 3 * 86400, t + 1)
    fkeys = sorted(fund)
    fr = fund[fkeys[-1]] if fkeys else 0.0
    oi_hist = [(ts, oi[ts]) for ts in sorted(oi)]
    rng = detect_range(window)
    factors = compute_factors(Inputs(window, oi_hist, fr, lsr.get(t), None, rng, None))
    btc = {int(b.ts): b.c for b in lake.load("BTCUSDT", "60", t - 25 * HOUR, t + 1)}
    b4 = btc[t] / btc[t - 4 * HOUR] - 1 if t in btc and (t - 4 * HOUR) in btc else 0.0
    b24 = btc[t] / btc[t - 24 * HOUR] - 1 if t in btc and (t - 24 * HOUR) in btc else 0.0
    feats = make_features(window, factors, rng, oi_hist, lsr.get(t), lsr.get(t - 24 * HOUR), fr, fr, b4, b24, mark["ts"])
    after = {}
    for h in (1, 4, 24):
        j = i + h
        if j < len(bars):
            after[f"r{h}"] = bars[j].c / bars[i].c - 1
    return {**feats, "factors": [f.key for f in factors], **after}


def export(marks: Marks, lake, path: Path | str) -> int:
    """CSV с метками и признаками на их момент — для обучения на размеченных автором ситуациях."""
    rows = []
    for m in marks.list(limit=100000):
        f = mark_features(lake, m) or {}
        rows.append({**m, **{k: (json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v) for k, v in f.items()}})
    if not rows:
        return 0
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=keys, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows)
