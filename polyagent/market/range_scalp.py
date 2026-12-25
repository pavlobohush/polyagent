"""Ренж-скальп: вход прямо на снятии у края коридора (11.11, по разборам автора).

Сигнал. Коридор — тот же, что у ренж-бота (и тот же фильтр годности); если детектор коридор потерял (цена вышла за край),
помним последний годный ещё corridor_ttl_h часов. Локальный хай/лой — максимум/минимум предыдущих n_hours закрытых часовых
свечей. Снятие: цена выходит за локальный хай хотя бы на delta, и не позже чем через return_min минут возвращается под
него — в этот момент сигнал (без ожидания слома структуры). Шорт — только у верха коридора: цена на возврате в верхних zone
коридора или выше края; лонг — зеркально у низа. Вынос дальше beyond_max за край коридора — уже не ренж, сигнала нет.

На минутных свечах 07–10.11 (reports/2026-11-11-scripts/d3*.py, выход как у скальп-бота): шорты у верха +0.46% на сделку
(ноутбук, 367) и +0.52% (сервер, 326), за краем ~+0.7%; лонги у низа в эти дни были в минусе из-за обвала 08.11 и в плюсе
09–10.11. В середине коридора снятия ≈ 0 — поэтому только у края.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class EdgeParams:
    n_hours: int = 6               # локальный экстремум: предыдущие 6 закрытых часовых свечей
    delta: float = 0.001           # снятие: выход за экстремум хотя бы на 0.1%
    return_min: float = 30.0       # возврат за снятый уровень — не позже чем через 30 минут
    zone: float = 0.15             # у края: верхние/нижние 15% коридора (и за краем)
    beyond_max: float = 0.03       # вынос дальше 3% за край коридора — это уже не ренж
    corridor_ttl_h: float = 24.0   # коридор, потерянный детектором, помним столько часов


class EdgeSweeps:
    """Ловит снятия у края коридора по тикам. on_tick возвращает сигнал {side, level, ext, lo, hi, place} или None."""

    def __init__(self, p: EdgeParams | None = None):
        self.p = p or EdgeParams()
        self.corridor: dict[str, tuple[float, float, float]] = {}     # монета → (низ, верх, когда коридор видели годным)
        self.levels: dict[str, tuple[int, float, float]] = {}         # монета → (id свечей, локальный хай, локальный лой)
        self.sweep: dict[str, dict] = {}                              # монета → идущее снятие

    def _levels(self, sym: str, bars) -> tuple[float, float] | None:
        key = id(bars)
        cached = self.levels.get(sym)
        if cached and cached[0] == key:
            return cached[1], cached[2]
        closed = bars[:-1]                     # последняя свеча медленного цикла — текущая, незакрытая
        if len(closed) < self.p.n_hours:
            return None
        win = closed[-self.p.n_hours:]
        hi, lo = max(b.h for b in win), min(b.l for b in win)
        self.levels[sym] = (key, hi, lo)
        return hi, lo

    def on_tick(self, sym: str, price: float, now: float, rng, good: bool, bars) -> dict | None:
        if not price:
            return None
        if rng is not None and good:
            self.corridor[sym] = (rng.lo, rng.hi, now)
        cor = self.corridor.get(sym)
        if not cor or now - cor[2] > self.p.corridor_ttl_h * 3600 or not bars:
            self.sweep.pop(sym, None)
            return None
        lo, hi, _ = cor
        lv = self._levels(sym, bars)
        if lv is None or hi <= lo:
            return None
        loc_hi, loc_lo = lv
        sw = self.sweep.get(sym)
        if sw:
            side, level = sw["side"], sw["level"]
            out = price > level * (1 + self.p.delta) if side < 0 else price < level * (1 - self.p.delta)
            if sw.get("expired"):                       # выход затянулся дольше return_min: ждём, пока цена вернётся
                if not out:
                    self.sweep.pop(sym, None)
                return None
            sw["ext"] = max(sw["ext"], price) if side < 0 else min(sw["ext"], price)
            back = price < level if side < 0 else price > level
            if back:
                self.sweep.pop(sym, None)
                return self._signal(sym, side, level, sw["ext"], price, lo, hi, now - sw["t0"])
            if now - sw["t0"] > self.p.return_min * 60:
                sw["expired"] = True
            return None
        if price > loc_hi * (1 + self.p.delta):
            self.sweep[sym] = {"side": -1, "level": loc_hi, "ext": price, "t0": now}
        elif price < loc_lo * (1 - self.p.delta):
            self.sweep[sym] = {"side": 1, "level": loc_lo, "ext": price, "t0": now}
        return None

    def _signal(self, sym: str, side: int, level: float, ext: float, price: float, lo: float, hi: float, dur: float = 0.0) -> dict | None:
        h = hi - lo
        place = (price - lo) / h if side < 0 else (hi - price) / h      # 1 — свой край коридора, больше 1 — за краем
        if place < 1 - self.p.zone:
            return None                                                 # не у края — шум
        if (side < 0 and ext > hi * (1 + self.p.beyond_max)) or (side > 0 and ext < lo * (1 - self.p.beyond_max)):
            return None                                                 # вынесли далеко за коридор — это уже не ренж
        return {"side": side, "level": level, "ext": ext, "lo": lo, "hi": hi, "place": place, "dur": dur}


# ---------- форма входа (23.11.2026) ----------
@dataclass
class ShapeParams:
    """Границы меток формы входа (23.11). Книга берёт все сигналы, как раньше; метки только пишутся в снимок сделки (`edge`),
    и итог книги показывается по ним. Границы — округлённые трети на 989 сделках 12–22.11
    (reports/2026-11-23-scripts/g4_live_labels.py; отчёт reports/2026-11-23-rscalp-forma.md), знак совпадал до и после 18.11:
      монета: шорты +0.80$ на сделку на тихих и −0.02$ на бурных; лонги −1.22$ на тихих и −0.02$ на бурных;
      подход: шорты +0.66$ при ползучем и +0.14$ издалека; лонги −1.14$ при ползучем и −0.07$ издалека;
      снятие: шорты +0.49$ при мелком и −0.02$ при глубоком; у лонгов разницы нет.
    Все эти дни рынок падал — на росте картина может быть другой."""
    atr_quiet: float = 0.014   # монета «тихая»: ATR(14) часа меньше 1.4% цены
    atr_wild: float = 0.019    # «бурная»: от 1.9%
    creep: float = 0.85        # подход «ползучий»: шесть последних часовых закрытий в среднем не дальше 0.85 ATR от снятого уровня
    afar: float = 1.25         # «издалека»: от 1.25 ATR
    deep: float = 0.35         # снятие «глубокое»: цена ушла за уровень на 0.35 ATR и больше


COIN = {"quiet": "тихая монета", "mid": "средняя монета", "wild": "бурная монета"}
APPR = {"creep": "ползучий подход", "normal": "обычный подход", "afar": "подход издалека"}
SWEEP = {"shallow": "мелкое снятие", "deep": "глубокое снятие"}


def edge_shape(level: float, ext: float, price: float, closed, atr_abs: float | None, dur: float = 0.0, p: ShapeParams | None = None) -> dict | None:
    """Метки формы входа для снимка сделки: {'coin', 'appr', 'sweep', 'atr', 'dist', 'depth', 'dur'}; None — данных не хватает.
    closed — закрытые часовые свечи монеты (как в детекторе), atr_abs — ATR(14) по ним в цене, level и ext — снятый уровень и
    вынос из сигнала детектора, dur — сколько секунд цена была за уровнем."""
    p = p or ShapeParams()
    if not level or not price or not atr_abs or atr_abs <= 0 or closed is None or len(closed) < 6:
        return None
    atr = atr_abs / price
    last = closed[-6:]
    dist = sum(abs(b.c / level - 1) for b in last) / len(last) / atr
    depth = abs((ext or level) / level - 1) / atr
    return {"coin": "quiet" if atr < p.atr_quiet else "wild" if atr >= p.atr_wild else "mid",
            "appr": "creep" if dist <= p.creep else "afar" if dist >= p.afar else "normal",
            "sweep": "deep" if depth >= p.deep else "shallow",
            "atr": round(atr, 5), "dist": round(dist, 3), "depth": round(depth, 3), "dur": round(dur)}


def shape_text(e: dict | None) -> str:
    """«тихая монета, ползучий подход, мелкое снятие» — для строки в журнале."""
    if not e:
        return ""
    return ", ".join(x for x in (COIN.get(e.get("coin"), ""), APPR.get(e.get("appr"), ""), SWEEP.get(e.get("sweep"), "")) if x)
