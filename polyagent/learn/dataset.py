"""Датасет из озера: каждая ситуация (сетап сканера на истории) → признаки на момент ситуации → что было после.

Признаки считаются только из данных до момента ситуации (свечи до текущего часа включительно, OI/доля лонгов/
фандинг до него же), метки — строго после: ход через 4/12/24/48 ч, лучший и худший ход за сутки, ход рынка за те же
сутки (чтобы считать избыток над рынком). Та же функция make_features() используется и в живом сканере, поэтому
модель видит в проде ровно то, на чём училась.
"""
import bisect
import concurrent.futures as cf
import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean

from ..market.bybit import Bar
from ..market.ranges import Range, detect_range
from ..market.setups import Factor, Inputs, compute_factors, find_setups

HOUR = 3600
FACTOR_KEYS = ["sweep_high", "sweep_low", "pumped", "breakout_up", "breakout_down", "at_high", "at_low", "compression", "traded",
               "volume_climax", "volume_spike", "delta", "spike", "shorts_building", "longs_building", "long_liquidation",
               "short_covering", "oi_building", "oi_high", "funding_high", "funding_low", "ls_long_crowded", "ls_short_crowded",
               "fake_break_up", "fake_break_down", "range_top", "range_bottom", "range_break_up", "range_break_down"]
CONTEXT_KEYS = ["ret_1h", "ret_4h", "ret_24h", "ret_7d", "range_24h", "compress", "vol_ratio_24h", "pos_7d", "pos_14d",
                "dist_high_7d", "dist_low_7d", "funding", "funding_3d", "lsr", "lsr_d24", "oi_d4", "oi_d24", "oi_vs_max48",
                "in_range", "range_pos", "range_width", "range_days", "btc_ret_4h", "btc_ret_24h", "hour", "dow"]
SETUP_NAMES = ["Снят хай", "Снят лой", "Ложный пробой вверх", "Ложный пробой вниз", "Сжатие у уровня", "Сжатие у уровня, наторговано",
               "Лонги перегружены", "Набор шортов", "Набор шортов после разгона", "Капитуляция лонгов", "Сходятся факторы"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (symbol TEXT, ts INTEGER, name TEXT, bias INTEGER, score REAL, price REAL, features TEXT,
  r4 REAL, r12 REAL, r24 REAL, r48 REAL, mfe24 REAL, mae24 REAL, m24 REAL, PRIMARY KEY (symbol, ts, name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS market (ts INTEGER PRIMARY KEY, r24 REAL, n INTEGER);
"""


def _safe(a: float, b: float) -> float:
    return a / b - 1 if b else 0.0


def make_features(window: list[Bar], factors: list[Factor], rng: Range | None, oi_hist: list[tuple[float, float]],
                  lsr: float | None, lsr_24h_ago: float | None, funding: float, funding_3d: float,
                  btc_ret_4h: float, btc_ret_24h: float, ts: float) -> dict[str, float]:
    """Признаки ситуации. window — закрытые часовые свечи до текущего часа включительно (последняя = текущая)."""
    c = window[-1].c
    f: dict[str, float] = {k: 0.0 for k in FACTOR_KEYS}
    for x in factors:
        if x.key in f:
            f[x.key] = max(f[x.key], x.weight)
    last24, last7d, last14d = window[-24:], window[-168:], window[-336:]
    hi7, lo7 = max(b.h for b in last7d), min(b.l for b in last7d)
    hi14, lo14 = max(b.h for b in last14d), min(b.l for b in last14d)
    days = [window[i:i + 24] for i in range(len(window) - 168, len(window), 24)] if len(window) >= 168 else []
    day_ranges = [(max(b.h for b in d) - min(b.l for b in d)) / mean(b.c for b in d) for d in days] if days else []
    day_turn = [sum(b.turnover for b in d) for d in days] if days else []
    r24 = (max(b.h for b in last24) - min(b.l for b in last24)) / c
    oi_vals = [v for _, v in oi_hist]
    oi_now = oi_vals[-1] if oi_vals else 0.0
    f.update({
        "ret_1h": _safe(c, window[-2].c) if len(window) > 1 else 0.0,
        "ret_4h": _safe(c, window[-5].c) if len(window) > 4 else 0.0,
        "ret_24h": _safe(c, window[-25].c) if len(window) > 24 else 0.0,
        "ret_7d": _safe(c, window[-169].c) if len(window) > 168 else 0.0,
        "range_24h": r24,
        "compress": r24 / mean(day_ranges[:-1]) if len(day_ranges) > 1 and mean(day_ranges[:-1]) > 0 else 1.0,
        "vol_ratio_24h": day_turn[-1] / mean(day_turn[:-1]) if len(day_turn) > 1 and mean(day_turn[:-1]) > 0 else 1.0,
        "pos_7d": (c - lo7) / (hi7 - lo7) if hi7 > lo7 else 0.5,
        "pos_14d": (c - lo14) / (hi14 - lo14) if hi14 > lo14 else 0.5,
        "dist_high_7d": _safe(hi7, c),
        "dist_low_7d": _safe(c, lo7),
        "funding": funding,
        "funding_3d": funding_3d,
        "lsr": lsr if lsr is not None else 0.5,
        "lsr_d24": (lsr - lsr_24h_ago) if lsr is not None and lsr_24h_ago is not None else 0.0,
        "oi_d4": _safe(oi_now, oi_vals[-5]) if len(oi_vals) > 4 else 0.0,
        "oi_d24": _safe(oi_now, oi_vals[-25]) if len(oi_vals) > 24 else 0.0,
        "oi_vs_max48": oi_now / max(oi_vals) if oi_vals and max(oi_vals) > 0 else 1.0,
        "in_range": 1.0 if rng else 0.0,
        "range_pos": rng.pos(c) if rng else 0.5,
        "range_width": rng.width if rng else 0.0,
        "range_days": rng.bars / 24 if rng else 0.0,
        "btc_ret_4h": btc_ret_4h,
        "btc_ret_24h": btc_ret_24h,
        "hour": float(time.gmtime(ts).tm_hour),
        "dow": float(time.gmtime(ts).tm_wday),
    })
    return f


@dataclass
class Sample:
    symbol: str
    ts: int
    name: str
    bias: int
    score: float
    price: float
    features: dict
    r4: float | None = None
    r12: float | None = None
    r24: float | None = None
    r48: float | None = None
    mfe24: float | None = None
    mae24: float | None = None
    m24: float | None = None

    @property
    def ex24(self) -> float | None:
        return None if self.r24 is None or self.m24 is None else self.r24 - self.m24


def replay(symbol: str, bars: list[Bar], oi: dict[int, float], lsr: dict[int, float], funding: dict[int, float],
           btc: dict[int, float], min_score: float = 4.0, warmup: int = 336, range_every: int = 4, rejoin_h: int = 6) -> list[Sample]:
    """Проход по часам одной монеты. Ситуация = новое появление сетапа (не продолжение в пределах rejoin_h)."""
    fkeys = sorted(funding)
    out: list[Sample] = []
    last_seen: dict[str, int] = {}
    rng = None
    for i in range(warmup, len(bars)):
        bar = bars[i]
        t = int(bar.ts)
        window = bars[i - warmup + 1: i + 1]
        if (i - warmup) % range_every == 0:
            rng = detect_range(window)
        oi_hist = [(ts, oi[ts]) for ts in range(t - 47 * HOUR, t + 1, HOUR) if ts in oi]
        k = bisect.bisect_right(fkeys, t + HOUR) - 1
        fr = funding[fkeys[k]] if k >= 0 else 0.0
        f3 = [funding[fkeys[j]] for j in range(max(0, k - 8), k + 1)] if k >= 0 else []
        factors = compute_factors(Inputs(window, oi_hist, fr, lsr.get(t), None, rng, None))
        setups = find_setups(symbol, factors, bar.c, t + HOUR, min_score)
        if not setups:
            continue
        feats = make_features(window, factors, rng, oi_hist, lsr.get(t), lsr.get(t - 24 * HOUR), fr, mean(f3) if f3 else fr,
                              _safe(btc.get(t, 0.0), btc.get(t - 4 * HOUR, 0.0)) if btc.get(t - 4 * HOUR) else 0.0,
                              _safe(btc.get(t, 0.0), btc.get(t - 24 * HOUR, 0.0)) if btc.get(t - 24 * HOUR) else 0.0, t + HOUR)

        def fwd(h: int) -> float | None:
            j = i + h
            return bars[j].c / bar.c - 1 if j < len(bars) else None

        seg = bars[i + 1: i + 25]
        mfe = max(b.h for b in seg) / bar.c - 1 if len(seg) == 24 else None
        mae = min(b.l for b in seg) / bar.c - 1 if len(seg) == 24 else None
        for s in setups:
            prev = last_seen.get(s.name)
            last_seen[s.name] = i
            if prev is not None and i - prev <= rejoin_h:
                continue
            out.append(Sample(symbol, t + HOUR, s.name, s.bias, s.score, bar.c, {**feats, "score": s.score, "bias": float(s.bias)},
                              fwd(4), fwd(12), fwd(24), fwd(48), mfe, mae))
    return out


# ---------- сборка из озера ----------

class Dataset:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.executescript("PRAGMA journal_mode=WAL;" + SCHEMA)

    def add(self, samples: list[Sample]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO samples(symbol, ts, name, bias, score, price, features, r4, r12, r24, r48, mfe24, mae24, m24) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(s.symbol, s.ts, s.name, s.bias, s.score, s.price, json.dumps(s.features), s.r4, s.r12, s.r24, s.r48, s.mfe24, s.mae24, s.m24)
             for s in samples])
        self.db.commit()

    def set_market(self, market: dict[int, tuple[float, int]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO market(ts, r24, n) VALUES (?,?,?)", [(ts, r, n) for ts, (r, n) in market.items()])
        self.db.execute("UPDATE samples SET m24 = (SELECT r24 FROM market WHERE market.ts = samples.ts)")
        self.db.commit()

    def load(self, with_labels: bool = True) -> list[Sample]:
        q = "SELECT symbol, ts, name, bias, score, price, features, r4, r12, r24, r48, mfe24, mae24, m24 FROM samples"
        if with_labels:
            q += " WHERE r24 IS NOT NULL AND m24 IS NOT NULL"
        return [Sample(r[0], r[1], r[2], r[3], r[4], r[5], json.loads(r[6]), *r[7:]) for r in self.db.execute(q + " ORDER BY ts")]

    def status(self) -> dict:
        r = self.db.execute("SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(ts), MAX(ts), SUM(r24 IS NOT NULL AND m24 IS NOT NULL) FROM samples").fetchone()
        by = {k: n for k, n in self.db.execute("SELECT name, COUNT(*) FROM samples GROUP BY name ORDER BY 2 DESC")}
        return {"samples": r[0], "symbols": r[1], "first": r[2], "last": r[3], "labeled": r[4], "by_name": by}


def market_r24(closes_by_symbol: dict[str, dict[int, float]], min_symbols: int = 3) -> dict[int, tuple[float, int]]:
    """Средний ход вселенной за следующие сутки по каждому часу: {ts: (r24, n)}."""
    acc: dict[int, list[float]] = {}
    for closes in closes_by_symbol.values():
        for ts, c in closes.items():
            n = closes.get(ts + 24 * HOUR)
            if c and n:
                acc.setdefault(ts, []).append(n / c - 1)
    return {ts: (mean(v), len(v)) for ts, v in acc.items() if len(v) >= min_symbols}


def _job(args) -> tuple[str, list[Sample], dict]:
    symbol, bars, oi, lsr, funding, btc, min_score = args
    try:
        samples = replay(symbol, bars, oi, lsr, funding, btc, min_score)
    except Exception as e:   # одна монета не валит сборку
        return symbol, [], {"error": f"{type(e).__name__}: {str(e)[:80]}"}
    return symbol, samples, {}


def market_from_lake(lake, start: float, min_symbols: int = 3) -> dict[int, tuple[float, int]]:
    """Средний ход вселенной за следующие сутки по каждому часу — по всем монетам озера с часовыми свечами."""
    acc: dict[int, list[float]] = {}
    rows = lake.db.execute("SELECT symbol, ts, c FROM k WHERE iv='60' AND ts>=? ORDER BY symbol, ts", (int(start),))
    cur, closes = None, {}
    def flush():
        for ts, c in closes.items():
            n = closes.get(ts + 24 * HOUR)
            if c and n:
                acc.setdefault(ts + HOUR, []).append(n / c - 1)   # ключ — момент закрытия свечи, как ts у Sample
    for sym, ts, c in rows:
        if sym != cur:
            flush()
            cur, closes = sym, {}
        closes[int(ts)] = c
    flush()
    return {ts: (mean(v), len(v)) for ts, v in acc.items() if len(v) >= min_symbols}


def build(lake, out_path: Path | str, symbols: list[str], days: int, min_score: float = 4.0, workers: int = 4, log=print,
          skip_done: bool = False) -> dict:
    """Собирает датасет: по каждой монете реплей факторов на часовых свечах озера, потом ход рынка и избыток.
    Можно запускать частями (skip_done пропускает монеты, которые уже в датасете): фон рынка всегда считается по всему озеру."""
    now = time.time()
    start = now - (days + 15) * 86400
    btc_bars = lake.load("BTCUSDT", "60", start=start)
    btc = {int(b.ts): b.c for b in btc_bars}
    ds = Dataset(out_path)
    if skip_done:
        have = {r[0] for r in ds.db.execute("SELECT DISTINCT symbol FROM samples")}
        symbols = [s for s in symbols if s not in have]
    total, t0 = 0, time.time()
    jobs = []
    for sym in symbols:
        bars = lake.load(sym, "60", start=start)
        if len(bars) < 400:
            continue
        jobs.append((sym, bars, lake.aux(sym, "oi", start), lake.aux(sym, "lsr", start), lake.aux(sym, "funding", start), btc, min_score))
    log(f"датасет: {len(jobs)} монет с историей ≥ 400 ч, {workers} процессов")
    done = 0
    if jobs:
        with cf.ProcessPoolExecutor(max_workers=workers) as ex:
            for sym, samples, extra in ex.map(_job, jobs, chunksize=1):
                done += 1
                if "error" in extra:
                    log(f"! {sym}: {extra['error']}")
                    continue
                ds.add(samples)
                total += len(samples)
                if done % 5 == 0 or done == len(jobs):
                    log(f"{time.strftime('%H:%M:%S')} датасет: {done}/{len(jobs)} монет, +{total} ситуаций, {time.time() - t0:.0f}s")
    log("фон рынка по всему озеру…")
    ds.set_market(market_from_lake(lake, start))
    st = ds.status()
    log(f"готово: {st['samples']} ситуаций по {st['symbols']} монетам, с метками {st['labeled']}")
    return st
