"""Поиск боковиков на свечах и положение цены внутри них.

Боковик = окно последних W свечей, в котором:
  - края взяты по перцентилям (97% максимумов и 3% минимумов), чтобы один прокол их не ломал;
  - почти все закрытия внутри краёв (inside ≥ 95%);
  - нет дрейфа: наклон регрессии за окно меньше 30% высоты коридора;
  - цена не меньше двух раз отдельно подходила к верхнему и к нижнему краю (это коридор, а не клин);
  - ширина разумная: от 3% до 60%.
Из всех окон, прошедших условия, берём лучшее по качеству: больше касаний, меньше дрейфа, длиннее.
"""
from dataclasses import dataclass

from .bybit import Bar


@dataclass
class Range:
    lo: float
    hi: float
    bars: int           # длина окна в свечах
    top_touches: int
    bot_touches: int
    inside: float       # доля закрытий внутри
    drift: float        # дрейф за окно в долях высоты (+ вверх)

    @property
    def quality(self) -> float:
        """Чем больше касаний с обеих сторон, меньше дрейф и длиннее окно, тем выше."""
        return (self.top_touches + self.bot_touches) * (1 - abs(self.drift)) * (self.bars / 24) ** 0.5

    @property
    def mid(self) -> float:
        return (self.hi + self.lo) / 2

    @property
    def width(self) -> float:
        return (self.hi - self.lo) / self.mid

    def pos(self, price: float) -> float:
        """0 — нижний край, 1 — верхний. Может выходить за [0, 1]."""
        return (price - self.lo) / (self.hi - self.lo)

    def zone(self, price: float, zone: float = 0.15, brk: float = 0.004) -> str:
        if price > self.hi * (1 + brk):
            return "break_up"
        if price < self.lo * (1 - brk):
            return "break_down"
        p = self.pos(price)
        return "top" if p >= 1 - zone else "bottom" if p <= zone else "middle"


def percentile(vals: list[float], q: float) -> float:
    s = sorted(vals)
    if not s:
        return 0.0
    k = (len(s) - 1) * q
    i = int(k)
    if i + 1 >= len(s):
        return s[-1]
    return s[i] + (s[i + 1] - s[i]) * (k - i)


def slope(ys: list[float]) -> float:
    """Наклон МНК-прямой, единиц цены на свечу."""
    n = len(ys)
    if n < 2:
        return 0.0
    xm = (n - 1) / 2
    ym = sum(ys) / n
    num = sum((i - xm) * (y - ym) for i, y in enumerate(ys))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den if den else 0.0


def visits(flags: list[bool], gap: int = 3) -> int:
    """Сколько отдельных заходов в зону: подряд идущие True — один заход, новый заход после ≥ gap свечей вне зоны."""
    count = 0
    outside = gap
    for f in flags:
        if f:
            if outside >= gap:
                count += 1
            outside = 0
        else:
            outside += 1
    return count


def detect_range(bars: list[Bar], min_bars: int = 48, max_bars: int = 336, step: int = 4, min_touches: int = 2,
                 zone: float = 0.15, max_drift: float = 0.25, min_inside: float = 0.95, min_width: float = 0.03,
                 max_width: float = 0.6, tolerance: float = 0.03) -> Range | None:
    n = len(bars)
    if n < min_bars:
        return None
    highs = [b.h for b in bars]
    lows = [b.l for b in bars]
    closes = [b.c for b in bars]
    last = closes[-1]
    best: Range | None = None
    for w in range(min(max_bars, n), min_bars - 1, -step):
        h, l, c = highs[-w:], lows[-w:], closes[-w:]
        hi, lo = percentile(h, 0.97), percentile(l, 0.03)
        if hi <= lo or lo <= 0:
            continue
        width = (hi - lo) / ((hi + lo) / 2)
        if not (min_width <= width <= max_width):
            continue
        if sum(lo <= x <= hi for x in c) / w < min_inside:
            continue
        drift = slope(c) * (w - 1) / (hi - lo)
        if abs(drift) > max_drift:
            continue
        band = zone * (hi - lo)
        top = visits([x >= hi - band for x in h])
        bot = visits([x <= lo + band for x in l])
        if top < min_touches or bot < min_touches:
            continue
        if not (lo * (1 - tolerance) <= last <= hi * (1 + tolerance)):  # уже ушла далеко — коридор мёртв
            continue
        r = Range(lo, hi, w, top, bot, sum(lo <= x <= hi for x in c) / w, drift)
        if best is None or r.quality > best.quality:
            best = r
    return best
