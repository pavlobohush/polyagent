"""Путевая оценка карточек: не «куда цена через сутки», а что задевается первым — стоп или цель.

Стоп и цели не в процентах, а в волатильности монеты: 1R = k × ATR(14, часовые) на момент ситуации. Для каждой
ситуации из датасета идём по часовым свечам озера после неё: если в одной свече задеты и стоп, и цель — считаем стоп
(консервативно, как в бэктесте). Выход по времени через max_h часов — по закрытию. Так видно, что даёт карточка
трейдеру с нормальным риск-менеджментом, а не абстрактный средний ход.
"""
import bisect
from collections import defaultdict
from dataclasses import dataclass
from statistics import mean, pstdev

from ..market.bybit import Bar

HOUR = 3600


def atr(bars: list[Bar], n: int = 14) -> float:
    """Средний истинный диапазон по последним n закрытым свечам."""
    seg = bars[-n - 1:]
    trs = [max(b.h - b.l, abs(b.h - seg[i - 1].c), abs(b.l - seg[i - 1].c)) for i, b in enumerate(seg) if i > 0]
    return mean(trs) if trs else 0.0


@dataclass
class PathResult:
    outcome: str      # target | stop | time | nodata
    r: float          # результат в R (риск = k × ATR)
    hours: int        # через сколько часов закрылись


def walk(bars_after: list[Bar], entry: float, side: int, risk: float, target_r: float, max_h: int) -> PathResult:
    """Идём по свечам после входа. side +1/−1, risk — размер стопа в цене (1R), target_r — цель в R (0 = без цели)."""
    if risk <= 0 or not bars_after:
        return PathResult("nodata", 0.0, 0)
    stop = entry - side * risk
    target = entry + side * target_r * risk if target_r > 0 else None
    for i, b in enumerate(bars_after[:max_h], 1):
        hit_stop = b.l <= stop if side > 0 else b.h >= stop
        hit_target = target is not None and (b.h >= target if side > 0 else b.l <= target)
        if hit_stop:                      # стоп раньше цели внутри одной свечи
            return PathResult("stop", -1.0, i)
        if hit_target:
            return PathResult("target", target_r, i)
    last = bars_after[min(max_h, len(bars_after)) - 1]
    return PathResult("time", side * (last.c - entry) / risk, min(max_h, len(bars_after)))


def _strat(rs: list[float]) -> dict:
    if not rs:
        return {"n": 0}
    m = mean(rs)
    sd = pstdev(rs) if len(rs) > 1 else 0.0
    return {"n": len(rs), "mean_r": m, "win": sum(1 for r in rs if r > 0) / len(rs), "t": m / (sd / len(rs) ** 0.5) if sd > 0 else 0.0}


def evaluate(samples, lake, stop_atr: float = 1.5, targets=(1.0, 2.0, 3.0, 0.0), max_h: int = 48, min_score: float = 4.0,
             log=print) -> dict:
    """samples — Sample из датасета (symbol, ts = закрытие свечи ситуации, bias, score, name, price).
    Возвращает по группам (балл / сетап) статистику в R для каждой цели: 0 = только стоп и выход по времени."""
    by_sym: dict[str, list] = defaultdict(list)
    for s in samples:
        if s.bias != 0 and s.score >= min_score:
            by_sym[s.symbol].append(s)
    groups: dict[str, dict[float, list[float]]] = defaultdict(lambda: defaultdict(list))
    outcomes: dict[float, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    n_done = 0
    for sym, ss in by_sym.items():
        bars = lake.load(sym, "60")
        if len(bars) < 100:
            continue
        ts_list = [int(b.ts) for b in bars]
        for s in ss:
            # ситуация закрылась в s.ts → свеча с ts = s.ts - 3600 последняя известная; дальше — будущее
            i = bisect.bisect_right(ts_list, s.ts - HOUR)   # индекс первой свечи после сигнальной
            if i < 20 or i >= len(bars):
                continue
            risk = stop_atr * atr(bars[max(0, i - 15):i])
            entry = bars[i - 1].c
            after = bars[i:i + max_h]
            if risk <= 0 or len(after) < 2:
                continue
            n_done += 1
            keys = ["все"] + [f"балл ≥ {b}" for b in (6, 7, 8, 9) if s.score >= b] + [f"сетап {s.name}"]
            for t in targets:
                pr = walk(after, entry, s.bias, risk, t, max_h)
                outcomes[t][pr.outcome] += 1
                for k in keys:
                    groups[k][t].append(pr.r)
    return {"n": n_done, "stop_atr": stop_atr, "targets": list(targets), "max_h": max_h,
            "groups": {g: {t: _strat(rs) for t, rs in d.items()} for g, d in groups.items()},
            "outcomes": {t: dict(v) for t, v in outcomes.items()}}


def print_report(r: dict, log=print) -> None:
    log(f"путевая оценка: {r['n']} ситуаций с уклоном, стоп {r['stop_atr']:g} ATR(14ч), выход не позже {r['max_h']} ч; "
        f"цифры в R (1R = стоп), «цель 0» = без цели, только стоп и время")
    hdr = "  " + f"{'группа':<34}" + "".join(f"{('цель ' + (f'{t:g}R' if t else '0')):>26}" for t in r["targets"])
    log(hdr)
    order = sorted(r["groups"], key=lambda g: (0 if g == "все" else 1 if g.startswith("балл") else 2, -r["groups"][g][r["targets"][0]].get("n", 0)))
    for g in order:
        cells = []
        for t in r["targets"]:
            s = r["groups"][g].get(t) or {}
            cells.append(f"{s['mean_r']:+.2f}R win {s['win'] * 100:.0f}% t {s['t']:.1f} n={s['n']}" if s.get("n") else "—")
        log("  " + f"{g:<34}" + "".join(f"{c:>26}" for c in cells))
    for t, v in r["outcomes"].items():
        tot = sum(v.values()) or 1
        log(f"  исходы при цели {t:g}: " + ", ".join(f"{k} {n / tot * 100:.0f}%" for k, n in sorted(v.items())))


# ---------- без стопа: только тейк, первое плечо ----------

COST = 0.0021   # тейкер на входе и выходе 2 × 0.055% + проскальзывание 2 × 0.05%


def walk_nostop(bars_after: list[Bar], entry: float, side: int, target: float | None, max_h: int) -> tuple[str, float, float, int]:
    """Без стопа: выход по цели (цена) или по времени. Возвращает (исход, чистый результат в долях, худшая просадка по пути
    в долях — отрицательное число, часов)."""
    mae = 0.0
    for i, b in enumerate(bars_after[:max_h], 1):
        worst = b.l / entry - 1 if side > 0 else 1 - b.h / entry   # худший ход против позиции внутри свечи
        mae = min(mae, worst)
        if target is not None and ((b.h >= target) if side > 0 else (b.l <= target)):
            return "target", side * (target / entry - 1) - COST, mae, i
    last = bars_after[min(max_h, len(bars_after)) - 1]
    return "time", side * (last.c / entry - 1) - COST, mae, min(max_h, len(bars_after))


def evaluate_nostop(samples, lake, targets_atr=(1.0, 2.0, 3.0, 5.0), targets_pct=(0.03, 0.05, 0.10), max_h: int = 48,
                    min_score: float = 4.0) -> dict:
    """Для каждой карточки с уклоном: вход по закрытию сигнальной свечи, выход только по тейку или по времени."""
    by_sym: dict[str, list] = defaultdict(list)
    for s in samples:
        if s.bias != 0 and s.score >= min_score:
            by_sym[s.symbol].append(s)
    specs = [(f"тейк {t:g} ATR", "atr", t) for t in targets_atr] + [(f"тейк {p * 100:g}%", "pct", p) for p in targets_pct] + [("без тейка (время)", "none", 0.0)]
    acc: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))   # группа → спец → список (ret, mae, hit, hours)
    n_done = 0
    for sym, ss in by_sym.items():
        bars = lake.load(sym, "60")
        if len(bars) < 100:
            continue
        ts_list = [int(b.ts) for b in bars]
        for s in ss:
            i = bisect.bisect_right(ts_list, s.ts - HOUR)
            if i < 20 or i + 2 >= len(bars):
                continue
            a = atr(bars[max(0, i - 15):i])
            entry = bars[i - 1].c
            after = bars[i:i + max_h]
            if a <= 0 or len(after) < 2:
                continue
            n_done += 1
            keys = ["все"] + [f"балл ≥ {b}" for b in (6, 7, 8, 9) if s.score >= b] + [f"сетап {s.name}"]
            for name, kind, v in specs:
                target = None if kind == "none" else entry + s.bias * (v * a if kind == "atr" else v * entry)
                outcome, ret, mae, hours = walk_nostop(after, entry, s.bias, target, max_h)
                for k in keys:
                    acc[k][name].append((ret, mae, outcome == "target", hours))
    def summ(rows):
        if not rows:
            return {"n": 0}
        rets = [r[0] for r in rows]
        maes = sorted(r[1] for r in rows)
        m = mean(rets)
        sd = pstdev(rets) if len(rets) > 1 else 0.0
        return {"n": len(rows), "mean": m, "t": m / (sd / len(rets) ** 0.5) if sd > 0 else 0.0, "hit": sum(r[2] for r in rows) / len(rows),
                "mae_med": maes[len(maes) // 2], "mae_p90": maes[int(len(maes) * 0.1)], "deep10": sum(1 for x in maes if x <= -0.10) / len(maes),
                "hours": mean(r[3] for r in rows)}
    return {"n": n_done, "max_h": max_h, "specs": [n for n, _, _ in specs],
            "groups": {g: {name: summ(rows) for name, rows in d.items()} for g, d in acc.items()}}


def print_nostop(r: dict, log=print) -> None:
    log(f"без стопа, первое плечо: {r['n']} карточек с уклоном, выход по тейку или через {r['max_h']} ч; чистыми после издержек {COST * 100:.2f}%;"
        f" «просадка» — худший ход против позиции до выхода (медиана / худшие 10% / доля глубже −10%)")
    order = sorted(r["groups"], key=lambda g: (0 if g == "все" else 1 if g.startswith("балл") else 2, -r["groups"][g][r["specs"][0]].get("n", 0)))
    for g in order:
        log(f"  {g}  (n={r['groups'][g][r['specs'][0]].get('n', 0)})")
        for name in r["specs"]:
            s = r["groups"][g].get(name) or {}
            if not s.get("n"):
                continue
            log(f"    {name:<20} тейк взят {s['hit'] * 100:3.0f}% · средняя {s['mean'] * 100:+.2f}% (t {s['t']:.1f}) · "
                f"просадка {s['mae_med'] * 100:.1f}% / {s['mae_p90'] * 100:.1f}% / глубже −10%: {s['deep10'] * 100:.0f}% · держали {s['hours']:.0f} ч")
