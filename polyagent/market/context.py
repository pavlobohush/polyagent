"""Контекст суток для входа против движения: насколько сильно цена шла против сделки и «сидит» ли она у края.

Нужен, чтобы пропускать входы, которые по истории 07–11.11 убыточны (разбор ERA 11.11, отчёт reports/2026-11-11-analiz.md, раздел 19):
  * ренж-бот и книга сетапов — вход против хода суток от 10% (шорт после роста, лонг после падения);
  * скальп и ренж-скальп — лонг, когда цена часами прижата к лою суток («поджатие» в продолжение падения).
Считается по тем же часовым свечам, что есть у сканера (`SymbolState.bars`), без запросов к бирже.
"""
from __future__ import annotations

from dataclasses import dataclass

HOUR = 3600.0
STALE_H = 3.0     # свечи старше — контекст неизвестен (лучше не фильтровать, чем фильтровать по вчерашнему)


@dataclass(frozen=True)
class DayContext:
    run: float      # ход цены за 24 ч ПРОТИВ сделки, доля: для шорта — рост, для лонга — падение (минус — входим по ходу)
    hold: float     # доля последних 6 закрытых часов, закрывшихся в «нашей» трети диапазона суток (шорт — верхняя, лонг — нижняя)
    pos: float      # место цены в диапазоне суток со стороны входа: 1 — у края, от которого входим (шорт у хая суток)

    @property
    def hours(self) -> int:
        """Сколько из 6 последних часов цена закрывалась у края."""
        return round(self.hold * 6)


def move4(bars) -> float | None:
    """Ход цены за 4 часа: текущая свеча к закрытию пятой с конца — то же число, что `px4` в снимке входа (journal.py).
    Нужен правилу «вход вдогонку» у книги сетапов (18.11). None — свечей мало или они без цен."""
    try:
        if bars and len(bars) >= 6 and bars[-5].c:
            return bars[-1].c / bars[-5].c - 1
    except (AttributeError, TypeError, IndexError):
        pass
    return None


def day_context(bars, price: float, side: int, now: float | None = None) -> DayContext | None:
    """bars — часовые свечи по возрастанию времени; последняя может быть текущей, незакрытой.
    Возвращает None, если истории меньше суток, свечи устарели или диапазон вырожден."""
    if not bars or not price or side not in (1, -1):
        return None
    try:
        closed = [b for b in bars if b.ts + HOUR <= now] if now is not None else list(bars[:-1])
        if len(closed) < 24:
            return None
        if now is not None and now - (closed[-1].ts + HOUR) > STALE_H * HOUR:
            return None
        day = closed[-24:]
        hi = max(max(b.h for b in day), price)
        lo = min(min(b.l for b in day), price)
        ref = day[0].o
    except (AttributeError, TypeError):
        return None
    if hi <= lo or not ref or ref <= 0:
        return None
    place = lambda p: (p - lo) / (hi - lo)   # noqa: E731
    last = day[-6:]
    if side < 0:
        hold = sum(1 for b in last if place(b.c) >= 2 / 3) / len(last)
        pos = place(price)
    else:
        hold = sum(1 for b in last if place(b.c) <= 1 / 3) / len(last)
        pos = 1 - place(price)
    return DayContext(run=-side * (price / ref - 1), hold=hold, pos=pos)
