"""Сравнение датасетов двух бирж по одним и тем же монетам.

Цены перпов на Bybit и Binance одни и те же (арбитраж держит их в пределах базисных пунктов), поэтому свечные признаки
и исходы совпадают, а различаются объёмы, OI, доля лонгов и фандинг — то, что описывает позиционирование. Значит,
разница в найденных карточках и их исходах — целиком вклад позиционных данных биржи. Сравниваем в общем окне по
каждой монете (на Binance часть монет залистили позже): сколько карточек нашлось там и там, сколько из них — одна и та же
ситуация (та же монета, тот же сетап, тот же час или в пределах loose_h часов), насколько коррелируют OI/доли между
биржами, и что дали карточки каждой биржи и каждой группы (общие / только одна биржа) за сутки сверх рынка.
"""
import bisect
from collections import defaultdict
from statistics import mean, pstdev

HOUR = 3600
POS_KEYS = ["shorts_building", "longs_building", "long_liquidation", "short_covering", "oi_building", "oi_high",
            "funding_high", "funding_low", "ls_long_crowded", "ls_short_crowded"]
CTX_KEYS = ["oi_d4", "oi_d24", "oi_vs_max48", "lsr", "lsr_d24", "funding", "vol_ratio_24h"]


def _stat(xs: list) -> dict:
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"n": 0}
    m = mean(xs)
    sd = pstdev(xs) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": m, "t": m / (sd / len(xs) ** 0.5) if sd > 0 else 0.0, "win": sum(1 for x in xs if x > 0) / len(xs)}


def _corr(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 3:
        return 0.0
    mx, my = mean(xs), mean(ys)
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx > 0 and sy > 0 else 0.0


def outcomes(samples: list) -> dict:
    """Исходы в сторону уклона карточки (карточки без уклона только считаются): избыток над рынком и сырой ход за сутки."""
    d = [s for s in samples if s.bias]
    return {"n": len(samples), "directed": len(d),
            "ex24": _stat([s.bias * s.ex24 for s in d if s.ex24 is not None]),
            "r24": _stat([s.bias * s.r24 for s in d if s.r24 is not None]),
            "ex24_s7": _stat([s.bias * s.ex24 for s in d if s.ex24 is not None and s.score >= 7])}


def compare(a: list, b: list, label_a: str = "Bybit", label_b: str = "Binance", min_score: float = 4.0, loose_h: int = 6) -> dict:
    """a, b — Sample двух бирж. Возвращает сводку; `_a`/`_b` — отобранные ситуации (общие монеты, общее окно, балл ≥ min_score)."""
    by_a, by_b = defaultdict(list), defaultdict(list)
    for s in a:
        by_a[s.symbol].append(s)
    for s in b:
        by_b[s.symbol].append(s)
    syms = sorted(set(by_a) & set(by_b))
    A, B = [], []
    for sym in syms:   # общее окно: у монеты, залистенной на второй бирже позже, ранние карточки первой не считаем
        lo = max(min(s.ts for s in by_a[sym]), min(s.ts for s in by_b[sym]))
        hi = min(max(s.ts for s in by_a[sym]), max(s.ts for s in by_b[sym]))
        A += [s for s in by_a[sym] if lo <= s.ts <= hi and s.score >= min_score]
        B += [s for s in by_b[sym] if lo <= s.ts <= hi and s.score >= min_score]
    exact = {(s.symbol, s.ts, s.name) for s in A} & {(s.symbol, s.ts, s.name) for s in B}
    idx_b: dict[tuple[str, str], list] = defaultdict(list)
    for s in B:
        idx_b[(s.symbol, s.name)].append(s)
    for v in idx_b.values():
        v.sort(key=lambda s: s.ts)
    used_b: set[int] = set()
    pairs: list[tuple] = []   # одна и та же ситуация на двух биржах
    for s in sorted(A, key=lambda s: s.ts):
        cands = idx_b.get((s.symbol, s.name), [])
        tss = [c.ts for c in cands]
        i = bisect.bisect_left(tss, s.ts - loose_h * HOUR)
        best = None
        while i < len(cands) and cands[i].ts <= s.ts + loose_h * HOUR:
            c = cands[i]
            if id(c) not in used_b and (best is None or abs(c.ts - s.ts) < abs(best.ts - s.ts)):
                best = c
            i += 1
        if best is not None:
            used_b.add(id(best))
            pairs.append((s, best))
    matched_a = {id(s) for s, _ in pairs}
    only_a = [s for s in A if id(s) not in matched_a]
    only_b = [s for s in B if id(s) not in used_b]

    groups = {f"{label_a}, все": outcomes(A), f"{label_b}, все": outcomes(B),
              f"общие, по {label_a}": outcomes([p[0] for p in pairs]), f"общие, по {label_b}": outcomes([p[1] for p in pairs]),
              f"только {label_a}": outcomes(only_a), f"только {label_b}": outcomes(only_b)}
    names = sorted({s.name for s in A} | {s.name for s in B},
                   key=lambda n: -(sum(1 for s in A if s.name == n) + sum(1 for s in B if s.name == n)))
    by_setup = {n: {"a": outcomes([s for s in A if s.name == n]), "b": outcomes([s for s in B if s.name == n]),
                    "pairs": sum(1 for p in pairs if p[0].name == n)} for n in names}
    feats = {}
    for k in CTX_KEYS:
        xs = [float(p[0].features.get(k, 0.0)) for p in pairs]
        ys = [float(p[1].features.get(k, 0.0)) for p in pairs]
        feats[k] = {"corr": _corr(xs, ys), "mad": mean(abs(x - y) for x, y in zip(xs, ys)) if pairs else 0.0,
                    "mean_a": mean(xs) if xs else 0.0, "mean_b": mean(ys) if ys else 0.0}
    factors = {}
    for k in POS_KEYS:
        fa = [bool(p[0].features.get(k)) for p in pairs]
        fb = [bool(p[1].features.get(k)) for p in pairs]
        factors[k] = {"a": sum(fa), "b": sum(fb), "both": sum(1 for x, y in zip(fa, fb) if x and y),
                      "either": sum(1 for x, y in zip(fa, fb) if x or y)}
    same_ts = [p for p in pairs if p[0].ts == p[1].ts and p[0].ex24 is not None and p[1].ex24 is not None]
    return {"label_a": label_a, "label_b": label_b, "symbols": len(syms), "min_score": min_score, "loose_h": loose_h,
            "n_a": len(A), "n_b": len(B), "pairs": len(pairs), "exact": len(exact), "only_a": len(only_a), "only_b": len(only_b),
            "same_bias": sum(1 for p in pairs if p[0].bias == p[1].bias) / len(pairs) if pairs else 0.0,
            "score_diff": mean(p[1].score - p[0].score for p in pairs) if pairs else 0.0,
            "label_gap": mean(abs(p[0].ex24 - p[1].ex24) for p in same_ts) if same_ts else 0.0,
            "groups": groups, "by_setup": by_setup, "features": feats, "factors": factors, "_a": A, "_b": B}


def _fmt(st: dict, pct: bool = True) -> str:
    if not st.get("n"):
        return "—"
    return f"{st['mean'] * 100:+.2f}% (t {st['t']:.1f}, win {st['win'] * 100:.0f}%, n={st['n']})"


def print_report(r: dict, log=print) -> None:
    a, b = r["label_a"], r["label_b"]
    log(f"сравнение {a} ↔ {b}: {r['symbols']} общих монет, общее окно по каждой, балл ≥ {r['min_score']:g}")
    log(f"  карточек: {a} {r['n_a']} · {b} {r['n_b']} · одна и та же ситуация (монета, сетап, ±{r['loose_h']} ч): {r['pairs']} "
        f"(из них тот же час: {r['exact']}) · только {a}: {r['only_a']} · только {b}: {r['only_b']}")
    if r["pairs"]:
        log(f"  в общих: уклон совпал у {r['same_bias'] * 100:.0f}%, балл {b} − {a} в среднем {r['score_diff']:+.2f}, "
            f"исход за сутки у пары в тот же час расходится на {r['label_gap'] * 100:.2f}% (цены те же)")
        log("  позиционные признаки в общих — корреляция между биржами / средняя разница / среднее " + a + " → " + b + ":")
        for k, f in r["features"].items():
            log(f"    {k:<14} r={f['corr']:.2f}  Δ={f['mad']:.3f}  {f['mean_a']:+.3f} → {f['mean_b']:+.3f}")
        log(f"  позиционные факторы в общих — у {a} / у {b} / оба из тех, где есть хоть у одной:")
        for k, f in r["factors"].items():
            if f["either"]:
                log(f"    {k:<18} {f['a']:>5} / {f['b']:>5} / {f['both'] / f['either'] * 100:3.0f}%")
    log("  исходы в сторону уклона: избыток над рынком за сутки · сырой ход · избыток при балле ≥ 7")
    for g, o in r["groups"].items():
        log(f"    {g:<22} {_fmt(o['ex24']):<42} {_fmt(o['r24']):<42} {_fmt(o['ex24_s7'])}")
    log(f"  по сетапам — n {a} / n {b} / общих; избыток {a} · {b}:")
    for n, d in r["by_setup"].items():
        log(f"    {n:<32} {d['a']['n']:>5} / {d['b']['n']:>5} / {d['pairs']:>5}   {_fmt(d['a']['ex24']):<40} {_fmt(d['b']['ex24'])}")


def paths_side_by_side(ra: dict, rb: dict, label_a: str, label_b: str, log=print) -> None:
    """Две путевые оценки (`paths.evaluate` с одной целью) рядом: группа → R на бирже A и на бирже B."""
    t = ra["targets"][0]
    log(f"путевая оценка рядом: стоп {ra['stop_atr']:g} ATR, {'без цели' if not t else f'цель {t:g}R'}, не дольше {ra['max_h']} ч; "
        f"{label_a} {ra['n']} ситуаций, {label_b} {rb['n']}")
    groups = sorted(set(ra["groups"]) | set(rb["groups"]),
                    key=lambda g: (0 if g == "все" else 1 if g.startswith("балл") else 2, -(ra["groups"].get(g, {}).get(t, {}).get("n", 0))))
    for g in groups:
        cells = []
        for r in (ra, rb):
            s = r["groups"].get(g, {}).get(t) or {}
            cells.append(f"{s['mean_r']:+.2f}R win {s['win'] * 100:.0f}% t {s['t']:.1f} n={s['n']}" if s.get("n") else "—")
        log(f"  {g:<34} {cells[0]:<34} {cells[1]}")
