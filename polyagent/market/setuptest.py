"""Проверка сетапов на истории: что делала цена после каждого появления сетапа.

Факторы пересчитываются по часам на исторических данных: свечи, история OI и доли лонгов (Bybit), фандинг.
Дельты сделок и всплесков быстрого слоя в истории нет — считаем без них. Для каждого НОВОГО появления сетапа
(не продолжения) берём доходность через 4/12/24/48 часов в сторону уклона, лучший и худший ход за сутки.
"""
import bisect
import concurrent.futures as cf
import csv
import json
import time
from dataclasses import dataclass
from statistics import mean, pstdev

from .. import config
from .backtest import CACHE, load_bars, load_funding
from .bybit import Bar, Bybit
from .ranges import detect_range
from .setups import Inputs, compute_factors, find_setups

HOUR = 3600
HORIZONS = (4, 12, 24, 48)


@dataclass
class Occurrence:
    symbol: str
    ts: float
    name: str
    bias: int
    score: float
    price: float
    r4: float | None
    r12: float | None
    r24: float | None
    r48: float | None
    mfe24: float | None    # лучший ход вверх за сутки (по максимумам)
    mae24: float | None    # худший ход вниз за сутки (по минимумам)
    factors: list[str]
    m24: float | None = None   # средний ход рынка (всей вселенной) за те же сутки

    def dir(self, r: float | None) -> float | None:
        """Доходность в сторону уклона: для медвежьего знак меняется."""
        return None if r is None else r * self.bias

    @property
    def ex24(self) -> float | None:
        """Избыток над рынком за сутки в сторону уклона: убирает общий дрейф периода."""
        if self.r24 is None or self.m24 is None:
            return None
        return self.bias * (self.r24 - self.m24)

    @property
    def fav(self) -> float | None:   # лучший ход в сторону уклона
        if self.mfe24 is None or self.mae24 is None:
            return None
        return self.mfe24 if self.bias > 0 else -self.mae24

    @property
    def adv(self) -> float | None:   # худший ход против уклона
        if self.mfe24 is None or self.mae24 is None:
            return None
        return self.mae24 if self.bias > 0 else -self.mfe24


# ---------- данные с кэшем ----------

def _cached(name: str, days: float, fetch) -> dict[int, float]:
    CACHE.mkdir(exist_ok=True)
    f = CACHE / f"{name}.json"
    now = time.time()
    start = now - days * 86400
    if f.exists():
        d = {int(k): v for k, v in json.loads(f.read_text()).items()}
        if d and min(d) <= start + 3 * HOUR and now - max(d) < 3 * HOUR:
            return d
    d = fetch(start)
    f.write_text(json.dumps(d))
    return d


def load_oi(api: Bybit, symbol: str, days: float) -> dict[int, float]:
    return _cached(f"{symbol}_oi1h", days, lambda start: api.open_interest_range(symbol, start))


def load_ratio(api: Bybit, symbol: str, days: float) -> dict[int, float]:
    return _cached(f"{symbol}_ratio1h", days, lambda start: api.account_ratio_range(symbol, start))


# ---------- реплей ----------

def replay_symbol(symbol: str, bars: list[Bar], oi: dict[int, float], ratio: dict[int, float],
                  funding: dict[int, float], min_score: float = 4.0, warmup: int = 336, range_every: int = 4,
                  rejoin_h: int = 6) -> list[Occurrence]:
    """Идём по часам; сетап, который был в последние rejoin_h часов, считается продолжением, а не новым."""
    fkeys = sorted(funding)
    occ: list[Occurrence] = []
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
        factors = compute_factors(Inputs(window, oi_hist, fr, ratio.get(t), None, rng, None))
        for s in find_setups(symbol, factors, bar.c, t + HOUR, min_score):
            prev = last_seen.get(s.name)
            last_seen[s.name] = i
            if prev is not None and i - prev <= rejoin_h:
                continue

            def fwd(h: int) -> float | None:
                j = i + h
                return bars[j].c / bar.c - 1 if j < len(bars) else None

            seg = bars[i + 1: i + 25]
            mfe = max(b.h for b in seg) / bar.c - 1 if len(seg) == 24 else None
            mae = min(b.l for b in seg) / bar.c - 1 if len(seg) == 24 else None
            occ.append(Occurrence(symbol, t + HOUR, s.name, s.bias, s.score, bar.c,
                                  fwd(4), fwd(12), fwd(24), fwd(48), mfe, mae, s.texts))
    return occ


# ---------- оценка ----------

def stats(occs: list[Occurrence]) -> dict:
    directional = [o for o in occs if o.bias != 0]
    out: dict = {"n": len(occs), "n_dir": len(directional)}
    for h in HORIZONS:
        vals = [v for v in (o.dir(getattr(o, f"r{h}")) for o in directional) if v is not None]
        if vals:
            m = mean(vals)
            sd = pstdev(vals) if len(vals) > 1 else 0.0
            out[f"mean{h}"] = m
            out[f"hit{h}"] = sum(v > 0 for v in vals) / len(vals)
            out[f"t{h}"] = m / (sd / len(vals) ** 0.5) if sd else 0.0
            out[f"n{h}"] = len(vals)
    ex = [o.ex24 for o in directional if o.ex24 is not None]
    if ex:
        m = mean(ex)
        sd = pstdev(ex) if len(ex) > 1 else 0.0
        out["ex24"] = m
        out["t_ex24"] = m / (sd / len(ex) ** 0.5) if sd else 0.0
        out["hit_ex24"] = sum(v > 0 for v in ex) / len(ex)
    fav = [o.fav for o in directional if o.fav is not None]
    adv = [o.adv for o in directional if o.adv is not None]
    out["fav"] = mean(fav) if fav else None
    out["adv"] = mean(adv) if adv else None
    return out


def run(symbols: list[str], days: int, min_score: float = 4.0, workers: int = 4, log=print
        ) -> tuple[list[Occurrence], float | None]:
    """Реплей по всем символам. Возвращает появления (с рыночным фоном m24) и средний суточный ход рынка за период."""
    api = Bybit()
    span = days + 15   # +14 дней на разогрев детектора коридоров
    out: list[Occurrence] = []
    market: dict[int, list[float]] = {}

    def job(sym: str):
        try:
            bars = load_bars(api, sym, span)
            fund = load_funding(api, sym, span)
            oi = load_oi(api, sym, span)
            ratio = load_ratio(api, sym, span)
        except Exception as e:
            return sym, None, None, f"{type(e).__name__}: {str(e)[:80]}"
        if len(bars) < 336 + 48:
            return sym, None, None, f"мало истории ({len(bars)} свечей)"
        return sym, replay_symbol(sym, bars, oi, ratio, fund, min_score), bars, None

    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for sym, occ, bars, err in ex.map(job, symbols):
            if err:
                log(f"  {sym}: {err}")
                continue
            out.extend(occ)
            for i in range(336, len(bars) - 24):
                market.setdefault(int(bars[i].ts), []).append(bars[i + 24].c / bars[i].c - 1)
    m_by_ts = {ts: mean(v) for ts, v in market.items() if len(v) >= 3}
    for o in out:
        o.m24 = m_by_ts.get(int(o.ts) - HOUR)
    drift = mean(m_by_ts.values()) if m_by_ts else None
    log(f"реплей {len(symbols)} символов за {time.time() - t0:.0f}s: появлений сетапов {len(out)}")
    return out, drift


def write_stats(occs: list[Occurrence], path, days: int, n_symbols: int, drift: float | None) -> None:
    """Сводка по видам сетапов для дашборда (карточки показывают, как сетап вёл себя на истории)."""
    names = {o.name for o in occs}
    data = {n: stats([o for o in occs if o.name == n]) for n in names}
    data["_all"] = stats(occs)
    data["_meta"] = {"generated": time.time(), "days": days, "symbols": n_symbols, "drift24": drift}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def write_csv(occs: list[Occurrence], path) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["символ", "время UTC", "сетап", "уклон", "балл", "цена", "4ч %", "12ч %", "24ч %", "48ч %",
                    "рынок 24ч %", "избыток 24ч %", "лучший ход 24ч %", "худший ход 24ч %", "факторы"])
        for o in sorted(occs, key=lambda o: o.ts):
            pc = lambda v: "" if v is None else f"{v * 100:.2f}".replace(".", ",")   # noqa: E731
            w.writerow([o.symbol, time.strftime("%Y-%m-%d %H:%M", time.gmtime(o.ts)), o.name,
                        {1: "бычий", -1: "медвежий"}.get(o.bias, "нейтр."), f"{o.score:.1f}".replace(".", ","),
                        f"{o.price:.6g}".replace(".", ","), pc(o.r4), pc(o.r12), pc(o.r24), pc(o.r48),
                        pc(o.m24), pc(o.ex24), pc(o.fav), pc(o.adv), " | ".join(o.factors)])


def report(occs: list[Occurrence], days: int, n_symbols: int, drift: float | None = None, log=print) -> dict:
    if not occs:
        log("сетапов на истории не найдено")
        return {}
    log(f"\n{n_symbols} монет, {days} дней, порог балла {config.SETUP_MIN_SCORE:g}; доходность — в сторону уклона сетапа "
        f"(для медвежьего знак перевёрнут), без комиссий")
    if drift is not None:
        log(f"фон рынка за период: средний ход за сутки {drift * 100:+.2f}% — колонка «изб.» это доходность сверх него")
    names = sorted({o.name for o in occs}, key=lambda n: -sum(1 for o in occs if o.name == n))
    head = (f"{'сетап':30}{'n':>5}{'4ч':>8}{'12ч':>8}{'24ч':>8}{'48ч':>8}{'24ч изб.':>10}{'t изб.':>7}"
            f"{'попад.':>8}{'лучш.24ч':>10}{'худш.24ч':>10}")
    log(head)

    def line(label: str, s: dict) -> str:
        if not s.get("n_dir"):
            return f"{label:30}{s.get('n', 0):>5}   (без направления)"
        cell = lambda h: f"{s[f'mean{h}'] * 100:+7.2f}%" if f"mean{h}" in s else f"{'—':>8}"  # noqa: E731
        ex = f"{s['ex24'] * 100:+9.2f}%{s['t_ex24']:>7.1f}" if "ex24" in s else f"{'—':>10}{'—':>7}"
        return (f"{label:30}{s['n_dir']:>5}{cell(4)}{cell(12)}{cell(24)}{cell(48)}{ex}"
                f"{s.get('hit24', 0) * 100:>7.0f}%"
                f"{(s['fav'] or 0) * 100:>+9.2f}%{(s['adv'] or 0) * 100:>+9.2f}%")

    for n in names:
        log(line(n, stats([o for o in occs if o.name == n])))
    log(line("ВСЕ направленные", stats(occs)))
    log("\nпо баллу:")
    for lo, hi in ((4, 5.5), (5.5, 7), (7, 99)):
        part = [o for o in occs if lo <= o.score < hi]
        if part:
            log(line(f"  балл {lo:g}–{hi:g}" if hi < 99 else f"  балл ≥ {lo:g}", stats(part)))
    log("\nпо уклону:")
    for b, label in ((1, "  бычьи"), (-1, "  медвежьи")):
        part = [o for o in occs if o.bias == b]
        if part:
            log(line(label, stats(part)))
    log("\nкак читать: 24ч = средняя доходность через сутки в сторону уклона; изб. = она же сверх хода всего рынка за те же "
        "сутки (убирает общий тренд периода); t изб. > 2 по модулю — похоже на не случайность, < 1 — шум; попад. = доля "
        "положительных за сутки; лучший/худший ход — средний максимум в сторону уклона и против него за сутки.")
    return {n: stats([o for o in occs if o.name == n]) for n in names}
