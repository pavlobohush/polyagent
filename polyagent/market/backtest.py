"""Бэктест ренж-бота на часовых свечах Bybit. Данные кэшируются в data/cache."""
import concurrent.futures as cf
import json
import time
from pathlib import Path

from .. import config
from .bybit import Bar, Bybit
from .paper import Costs, Params, Trade, simulate_symbol, summarize

CACHE = config.DATA_DIR / "cache"
HOUR = 3600


def load_bars(api: Bybit, symbol: str, days: float, interval: str = "60") -> list[Bar]:
    """Закрытые свечи за `days` дней; кэш переиспользуется, если покрывает период и моложе 2 часов."""
    CACHE.mkdir(exist_ok=True)
    f: Path = CACHE / f"{symbol}_{interval}.json"
    now = time.time()
    start = now - days * 86400
    if f.exists():
        bars = [Bar(*b) for b in json.loads(f.read_text())]
        if bars and bars[0].ts <= start + 2 * HOUR and now - bars[-1].ts < 2 * HOUR:
            return [b for b in bars if b.ts >= start and b.ts + HOUR <= now]
    bars = api.klines_range(symbol, interval, start)
    f.write_text(json.dumps([[b.ts, b.o, b.h, b.l, b.c, b.v, b.turnover] for b in bars]))
    return [b for b in bars if b.ts + HOUR <= now]


def load_funding(api: Bybit, symbol: str, days: float) -> dict[int, float]:
    CACHE.mkdir(exist_ok=True)
    f: Path = CACHE / f"{symbol}_funding.json"
    now = time.time()
    start = now - days * 86400
    if f.exists():
        d = {int(k): v for k, v in json.loads(f.read_text()).items()}
        if d and min(d) <= start + 8 * HOUR and now - max(d) < 9 * HOUR:
            return d
    d = api.funding_history(symbol, start)
    f.write_text(json.dumps(d))
    return d


def run(symbols: list[str], days: int, p: Params, c: Costs, notional: float = 100.0, workers: int = 4,
        log=print) -> dict[str, list[Trade]]:
    """Симуляция по каждому символу; +14 дней данных на разогрев детектора."""
    api = Bybit()
    results: dict[str, list[Trade]] = {}

    def job(sym: str):
        try:
            bars = load_bars(api, sym, days + p.warmup / 24 + 1)
            fund = load_funding(api, sym, days + p.warmup / 24 + 1)
        except Exception as e:
            return sym, None, f"{type(e).__name__}: {str(e)[:80]}"
        if len(bars) <= p.warmup + 24:
            return sym, None, f"мало истории ({len(bars)} свечей)"
        return sym, simulate_symbol(sym, bars, fund, p, c, notional), None

    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for sym, trades, err in ex.map(job, symbols):
            if err:
                log(f"  {sym}: {err}")
            else:
                results[sym] = trades
    log(f"симуляция {len(results)} символов за {time.time() - t0:.0f}s")
    return results


def report(results: dict[str, list[Trade]], p: Params, c: Costs, notional: float, days: int, log=print) -> dict:
    trades = [t for ts in results.values() for t in ts]
    s = summarize(trades)
    log(f"\nпараметры: зона {p.zone}, цель {p.tp_pos} высоты, стоп {p.stop_frac} высоты за краем, "
        f"до {p.max_hold_h:.0f} ч, коридор ≥ {p.min_bars / 24:.0f} дн, касаний ≥ {p.min_touches}, ширина ≥ {p.min_width * 100:.0f}%")
    log(f"издержки: тейкер {c.taker * 100:.3f}%, мейкер {c.maker * 100:.3f}%, проскальзывание {c.slip * 100:.2f}%, "
        f"фандинг по истории; ${notional:.0f} на сделку; {len(results)} символов, {days} дней")
    if not s["n"]:
        log("сделок нет")
        return s
    cap = s["max_conc"] * notional
    log(f"\nсделок {s['n']}, винрейт {s['win_rate'] * 100:.0f}%, средняя {s['avg_ret'] * 100:+.2f}%, "
        f"медиана {s['med_ret'] * 100:+.2f}%, итог {s['total']:+.0f}$, профит-фактор {s['pf']:.2f}, "
        f"макс. просадка {s['max_dd']:.0f}$, среднее удержание {s['avg_hold_h']:.0f} ч")
    log(f"одновременно до {s['max_conc']} позиций → капитал ~{cap:.0f}$, доходность на него {s['total'] / cap * 100:+.1f}% "
        f"за {days} дн; комиссии {s['fees']:.0f}$, фандинг {s['funding']:+.0f}$")
    h1, h2 = s["halves"]
    log(f"первая половина: {h1['n']} сделок, {h1['pnl']:+.0f}$, винрейт {h1['win_rate'] * 100:.0f}%  |  "
        f"вторая: {h2['n']} сделок, {h2['pnl']:+.0f}$, винрейт {h2['win_rate'] * 100:.0f}%")
    log("причины выхода: " + ", ".join(f"{k} {v}" for k, v in sorted(s["reasons"].items(), key=lambda kv: -kv[1])))
    log("стороны: " + " | ".join(f"{k}: {v['n']} сделок, {v['pnl']:+.0f}$, винрейт {v['win_rate'] * 100:.0f}%"
                                 for k, v in s["sides"].items()))
    per = sorted(((sym, summarize(ts)) for sym, ts in results.items() if ts), key=lambda kv: -kv[1]["total"])
    log(f"\n{'символ':14}{'сделок':>7}{'винрейт':>9}{'итог $':>8}{'ср. %':>8}  причины")
    for sym, ss in per[:12] + ([("…", None)] if len(per) > 17 else []) + per[-5:] if len(per) > 17 else per:
        if ss is None:
            log("…")
            continue
        log(f"{sym:14}{ss['n']:>7}{ss['win_rate'] * 100:>8.0f}%{ss['total']:>8.0f}{ss['avg_ret'] * 100:>+8.2f}  "
            + ", ".join(f"{k} {v}" for k, v in ss["reasons"].items()))
    log("\nоговорки: вселенная — сегодняшние ликвидные монеты (ошибка выжившего); исполнение по свечам "
        "оптимистичнее реального; стоп в свече со стопом и целью считается первым; одна стратегия без подгонки.")
    return s
