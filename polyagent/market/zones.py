"""Расчётные зоны для графика: где лежат ликвидации и стопы.

Уровни ликвидаций оцениваются так, как это делают тепловые карты ликвидаций: позиции, открытые за час (прирост OI за этот час,
а без истории OI — условная доля оборота), раскладываются по типичным плечам (10/25/50/100) и ликвидируются на p×(1−1/L+mm)
для лонгов и p×(1+1/L−mm) для шортов (mm — поддерживающая маржа). Уровни, через которые цена уже прошла, сняты — те позиции
ликвидированы. Остаются «магниты» ниже и выше цены. Это оценка, а не данные биржи: чужих позиций никто не публикует.

Стопы биржи тоже не показывают, но классика — равные хаи и лои: кластеры свингов в пределах tol, которые цена ещё не снимала.
Над такими хаями стоят стопы шортов, под лоями — стопы лонгов; чем больше касаний, тем весомее зона.
"""
import math
from collections import defaultdict

HOUR = 3600
TIERS = ((10, 0.35), (25, 0.30), (50, 0.20), (100, 0.15))   # плечо → доля позиций с таким плечом (условно)


def _bucket(price: float, pct: float) -> int:
    return int(round(math.log(price) / math.log(1 + pct)))


def _price(k: int, pct: float) -> float:
    return (1 + pct) ** k


def liq_levels(bars: list, oi: list, price: float, hours: int = 168, bucket_pct: float = 0.002, tiers=TIERS,
               mm: float = 0.004, top: int = 4, max_dist: float = 0.15) -> dict:
    """bars — закрытые часовые свечи по возрастанию, oi — [(unix-секунды, OI в контрактах)] по часам, price — текущая цена.
    Возвращает {'liq_long': [{price, usd, ts, ts_main}], 'liq_short': [...]} — самые тяжёлые ещё не снятые уровни ниже и выше
    цены, usd — оценка объёма позиций, которые там ликвидируются. ts — когда уровень появился: конец первого часа, позиции
    которого легли на этот уровень (прирост OI за час виден, когда час закрылся); ts_main — конец часа с наибольшим вкладом
    (уровень складывается из позиций разных часов, и основная часть может быть свежее первой). Добавлено 16.11.2026."""
    seg = list(bars)[-hours:]
    oi_map = {int(ts): float(v) for ts, v in oi}
    longs: dict[int, float] = defaultdict(float)
    shorts: dict[int, float] = defaultdict(float)
    first: dict[tuple, float] = {}                    # (сторона, корзина) → когда уровень появился
    main: dict[tuple, tuple[float, float]] = {}       # (сторона, корзина) → (наибольший вклад одного часа, его время)

    def put(d: dict, side: str, k: int, w: float, ts: float) -> None:
        d[k] += w
        first.setdefault((side, k), ts)                   # часы идут по возрастанию: первый вклад — самый ранний
        if w > main.get((side, k), (0.0, 0.0))[0]:
            main[(side, k)] = (w, ts)
    for i, b in enumerate(seg):
        t = int(b.ts)
        before, after = oi_map.get(t), oi_map.get(t + HOUR)
        if before is not None and after is not None:
            w = max(0.0, after - before) * b.c          # новые контракты за час × цена = объём открытых позиций, $
        elif oi_map:
            w = 0.0                                       # есть история OI, но не за этот час — не выдумываем
        else:
            w = b.turnover * 0.05                         # без OI: условно 5% оборота часа — новые позиции
        if w <= 0 or b.c <= 0:
            continue
        known = t + HOUR                                  # прирост OI за час виден, когда час закрылся
        later = seg[i + 1:]
        lo_after = min((x.l for x in later), default=float("inf"))
        hi_after = max((x.h for x in later), default=0.0)
        for lev, share in tiers:
            lp = b.c * (1 - 1 / lev + mm)
            sp = b.c * (1 + 1 / lev - mm)
            if lo_after > lp:                             # цена туда ещё не ходила — лонги с этим плечом живы
                put(longs, "L", _bucket(lp, bucket_pct), w * share, known)
            if hi_after < sp:
                put(shorts, "S", _bucket(sp, bucket_pct), w * share, known)

    def pick(d: dict, side: str, below: bool) -> list[dict]:
        rows = [(_price(k, bucket_pct), v, k) for k, v in d.items()]
        rows = [r for r in rows if abs(r[0] / price - 1) <= max_dist and (r[0] < price * 0.999 if below else r[0] > price * 1.001)]
        rows.sort(key=lambda r: -r[1])
        return [{"price": p, "usd": v, "ts": first[(side, k)], "ts_main": main[(side, k)][1]} for p, v, k in rows[:top]]

    return {"liq_long": pick(longs, "L", True), "liq_short": pick(shorts, "S", False)}


def stop_zones(bars: list, price: float, lookback: int = 168, tol: float = 0.003, top: int = 3) -> dict:
    """Равные хаи/лои (свинги в пределах tol), которые цена ещё не снимала: {'stops_above': [{price, n, age_h}], 'stops_below': [...]}.
    n — сколько свингов в кластере, age_h — сколько часов назад был последний. Сначала самые «трогаемые», потом ближние."""
    seg = list(bars)[-lookback:]
    n = len(seg)
    if n < 10 or price <= 0:
        return {"stops_above": [], "stops_below": []}
    # свинг: выше двух соседей слева (строго, чтобы плоский ряд не был сплошными свингами) и не ниже двух справа
    his = [(i, seg[i].h) for i in range(2, n - 2) if seg[i].h > max(seg[i - 2].h, seg[i - 1].h) and seg[i].h >= max(seg[i + 1].h, seg[i + 2].h)]
    los = [(i, seg[i].l) for i in range(2, n - 2) if seg[i].l < min(seg[i - 2].l, seg[i - 1].l) and seg[i].l <= min(seg[i + 1].l, seg[i + 2].l)]
    his = [(i, h) for i, h in his if h > price * 1.001 and not any(x.h > h * (1 + tol) for x in seg[i + 3:])]   # снятый хай — уже не зона
    los = [(i, lo) for i, lo in los if lo < price * 0.999 and not any(x.l < lo * (1 - tol) for x in seg[i + 3:])]

    def clusters(pts: list[tuple[int, float]]) -> list[dict]:
        out: list[dict] = []
        for i, p in sorted(pts, key=lambda q: q[1]):
            if out and abs(p / out[-1]["price"] - 1) <= tol:
                c = out[-1]
                c["n"] += 1
                c["price"] = (c["price"] * (c["n"] - 1) + p) / c["n"]
                c["last_i"] = max(c["last_i"], i)
            else:
                out.append({"price": p, "n": 1, "last_i": i})
        for c in out:
            c["age_h"] = n - 1 - c.pop("last_i")
        out.sort(key=lambda c: (-c["n"], abs(c["price"] / price - 1)))
        return out[:top]

    return {"stops_above": clusters(his), "stops_below": clusters(los)}
