"""«Всплеск часа»: ранний вход в разгон тихой монеты — шестая бумажная книга (12.11.2026).

Откуда. 12.11 TAIKO за шесть минут выросла на 17% и за пятнадцать вернулась. Час всплеска был в 106 раз больше обычного
часа монеты (такого объёма не было 46 суток), но книга разгона не вошла: её правило сравнивает оборот за СУТКИ с обычными
сутками, а один такой час — это 4.3 суточной нормы при нужных 10. Поэтому заведена отдельная книга.

Правило. Монета тихая (норма оборота $100 тыс – 2 млн в сутки, как в книге разгона), цена за сутки выросла на 10% и больше,
оборот за последние 60 минут — от `hour_mult` (120, до 13.11 — 80) норм часа, а оборот за сутки ещё меньше `day_mult` (10) норм: когда он
набран, это уже сигнал книги разгона, не наш. Шорт по рынку; цель, стоп и срок — как в книге разгона (15% / 25% / 72 часа).

Что на истории (год часовых свечей, отчёт reports/2026-11-11-analiz.md, разделы 41–42): 250 таких входов, +2.05% на сделку
с фандингом, стопов 19% — столько же, сколько у правила книги разгона (+2.24%). Внутри три разные группы, и в момент входа
их не отличить (тишина до всплеска, доля суток в одном часе, проданная часть свечи — проверены, не разделяют):
  всплеск погас, суточный ×10 так и не набрался (TAIKO)   — 51 сделка, +8.33%, стопов 4%;
  разгон пошёл дальше, книга разгона вошла через 1–3 часа — 167 сделок, −0.04% (у книги разгона на них же +2.52%);
  то же, через 4–24 часа                                  — 32 сделки, +3.00% (у книги разгона +0.80%).
Поэтому книга отдельная и книгу разгона не трогает: по каждой монете видно, что дал ранний вход и что дал (или не дал) вход
по правилу суток. Пауза общая с книгой разгона, как в бэктесте: после её сигнала по монете 48 часов сюда не входим.

Порог ×120 (13.11, раздел 48 отчёта). После DNA проверили на минутных свечах, не лучше ли порог ниже ×80. Оказалось наоборот:
оборот часа доходит до 80 норм раньше, чем оборот суток до своих 240, поэтому на резком разгоне эта книга входит первой —
в 417 разгонах из 710, на 21 минуту раньше правила суток и на 1.5% ниже, и такие входы убыточны (−0.72% на сделку; при
×40 — −3.11%, при ×60 — −1.41%). При ×120 ранних входов 310, они в плюсе (+1.97%, в обеих частях года). Часовой бэктест
этого не видел: он считал ранних входов вдвое меньше. Минуток по «погасшим» всплескам нет — их доля при ×120 неизвестна.

Оборот последнего часа. Часовые свечи сканер обновляет раз в круг (около десяти минут), для входа по минутам это поздно.
Тикер приходит каждые пять секунд по всем монетам, в нём оборот за 24 часа. Его прирост за 60 минут — это оборот последнего
часа минус оборот часа, который за это время выпал из суточного окна; то есть оценка снизу. Вторая оценка снизу — оборот
текущей (незакрытой) часовой свечи. Берём большую. Ложного входа от такой оценки не будет, возможно только опоздание: в
первый час после запуска сканера (история тикера ещё короче часа) или если сутки назад на монете тоже был большой час.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .pump_fade import HOUR, UNSET, PumpParams, measure, shape_of


@dataclass
class SpikeParams:
    rise: float = 0.10            # рост за 24 часа, не меньше
    hour_mult: float = 120.0      # оборот последних 60 минут к норме часа (норма суток / 24), не меньше; до 13.11 было 80
    day_mult: float = 10.0        # оборот за сутки к норме: от стольких — это разгон по правилу книги разгона, не наш вход
    min_base: float = 1e5         # норма оборота монеты, $ в сутки: та же полоса, что у книги разгона
    max_base: float = 2e6
    cooldown_h: float = 48.0      # между сигналами по монете — и после сигнала книги разгона тоже
    window_min: float = 60.0      # за сколько минут считаем оборот
    sample_sec: float = 30.0      # как часто запоминаем оборот за сутки из тикера
    watch_rise: float = 0.07      # кандидат (стакан на запись заранее): рост за сутки от стольких...
    watch_hour_mult: float = 40.0  # ...и оборот часа от стольких норм часа; 0 — кандидатов не отмечать


class SpikeFade:
    """Следит за всплеском часа по каждой монете. `pump` — параметры книги разгона: по ним считаются норма, рост и форма
    (одна и та же `measure`). last_signal — время последнего входа по монете (из книги), чтобы пауза переживала перезапуск."""

    def __init__(self, p: SpikeParams | None = None, pump: PumpParams | None = None, last_signal: dict[str, float] | None = None):
        self.p = p or SpikeParams()
        self.pump = pump or PumpParams()
        self.last: dict[str, float] = dict(last_signal or {})
        self.hist: dict[str, deque] = {}        # монета → точки (время, оборот за 24 ч из тикера) за последний час
        self.k: dict[str, float] = {}           # монета → последний замер: оборот часа в нормах часа (для дашборда)
        self.active: set[str] = set()           # условие сейчас выполнено
        self.seen: set[str] = set()             # монеты, которые уже удалось оценить после старта
        self.watch: dict[str, float] = {}       # кандидаты: монета → когда последний раз была близко к условию
        self.watch_info: dict[str, dict] = {}
        # всплесков (сигналов) / условие уже было выполнено на старте / попали в паузу
        self.stats = {"spikes": 0, "late": 0, "cooldown": 0}

    def note(self, symbol: str, turnover24: float, now: float) -> None:
        """Запомнить оборот за 24 часа из тикера. Вызывать на каждом тике по каждой монете — точка пишется раз в sample_sec."""
        if turnover24 is None or turnover24 <= 0:
            return
        h = self.hist.get(symbol)
        if h is None:
            h = self.hist[symbol] = deque()
        if not h or now - h[-1][0] >= self.p.sample_sec:
            h.append((now, float(turnover24)))
        edge = now - self.p.window_min * 60
        while len(h) >= 2 and h[1][0] <= edge:               # слева остаётся одна точка не моложе окна — от неё и считаем
            h.popleft()

    def hour_turnover(self, symbol: str, bars, turnover24: float, now: float) -> float:
        """Оборот за последние window_min минут, оценка снизу: прирост суточного оборота из тикера за окно или оборот текущей
        часовой свечи — что больше."""
        best = 0.0
        h = self.hist.get(symbol)
        if h and turnover24:
            ref = h[0]
            # в тиках был разрыв, и левая точка намного старше окна: прирост от неё — уже не за час, а за всё время разрыва;
            # тогда считаем от первой точки внутри окна (снова оценка снизу)
            if len(h) >= 2 and now - self.p.window_min * 60 - ref[0] > 5 * self.p.sample_sec:
                ref = h[1]
            best = max(0.0, float(turnover24) - ref[1])
        try:
            for b in reversed(bars or []):
                if b.ts <= now < b.ts + HOUR:
                    best = max(best, float(b.turnover or 0.0))
                    break
                if b.ts + HOUR <= now:
                    break
        except (AttributeError, TypeError):
            pass
        return best

    def on_tick(self, symbol: str, bars, price: float, turnover24: float, now: float, m=UNSET, also_last: float = 0.0) -> dict | None:
        """Сигнал {'r24', 'base', 'mult', 'high_age', 'hot', 'shape', 'hour', 'k'} в момент, когда всплеск часа впервые
        выполнил условие; иначе None. m — готовый замер `pump_fade.measure` (сканер считает его один раз на обе книги);
        also_last — когда по этой монете был последний сигнал книги разгона (общая пауза)."""
        self.note(symbol, turnover24, now)
        if m is UNSET:
            m = measure(bars, price, turnover24, now, self.pump)
        if m is None:
            return None
        p = self.p
        hour = self.hour_turnover(symbol, bars, turnover24, now)
        k = hour / (m["base"] / 24)
        self.k[symbol] = k
        band = p.min_base <= m["base"] < p.max_base
        if p.watch_hour_mult and band and m["r24"] >= p.watch_rise and k >= p.watch_hour_mult:
            self.watch[symbol] = now
            self.watch_info[symbol] = {**m, "shape": shape_of(m, self.pump), "price": price, "ts": now, "k": k}
        first = symbol not in self.seen
        self.seen.add(symbol)
        if not (band and m["r24"] >= p.rise and k >= p.hour_mult and m["mult"] < p.day_mult):
            self.active.discard(symbol)
            return None
        if symbol in self.active:
            return None
        self.active.add(symbol)
        if first:                                            # всплеск шёл до нас — когда он начался, не знаем
            self.stats["late"] += 1
            return None
        if now - max(self.last.get(symbol, 0.0), also_last or 0.0) < p.cooldown_h * HOUR:
            self.stats["cooldown"] += 1
            return None
        self.last[symbol] = now
        self.stats["spikes"] += 1
        return {**m, "shape": shape_of(m, self.pump), "hour": hour, "k": k}
