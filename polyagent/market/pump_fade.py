"""«Разгон тихой монеты»: сигнал для пятой бумажной книги (11.11.2026, запрос автора про бота по малоликвидным монетам).

Что это. Монета обычно тихая: средний суточный оборот за 7 дней до последних суток — от $100 тыс до $2 млн. Её разгоняют:
за 24 часа цена выросла на 10% и больше, а оборот за сутки в 10 раз выше её нормы. Шорт по рынку в момент, когда условие
впервые выполнилось; цель −15%, стоп +25%, не дольше 72 часов (выходы ведёт книга, `paper_scalp.PaperScalp`).

Откуда правило. Бэктест на годе часовых свечей (07.11.2025–07.11.2026), 585 криптомонет, отчёт reports/2026-11-11-analiz.md,
раздел 24: 834 сделки, +3.1% на сделку после комиссий и проскальзывания, +2.2% с фактическим фандингом, 71% в плюсе,
одинаково в обеих половинах года. На монетах с обычным оборотом от $2 млн эффекта нет. Шесть «обычных» стратегий на тех же
тонких монетах убыточны — издержки съедают короткий стоп.

Как считается (всё из того, что сканер уже держит в памяти — часовые свечи с оборотом за 14 дней и тикер):
  норма    = сумма оборота закрытых часовых свечей за 7 суток, которые закончились сутки назад, делённая на 7;
  рост     = цена сейчас / закрытие часа, который закончился 24 часа назад − 1;
  кратность = оборот за 24 часа из тикера / норма.
Сигнал даётся один раз на начало разгона: если условие уже выполнено, когда мы впервые видим монету (старт сканера), это не
начало — ждём, пока оно снимется и выполнится снова. Между сигналами по одной монете — не меньше 48 часов.

Форма разгона (12.11.2026, замечание автора по BLUAI и KGEN). Условие выше не
требует, чтобы разгон шёл сейчас и был резким: оборот за сутки может добрать ×10 через много часов после пика (BLUAI — через
14 часов, на объёме просадки) или набраться ступеньками за полдня (KGEN — шесть часов подряд). На том же годе данных
(отчёт, разделы 29–31) весь плюс — в резких разгонах на кульминации, поэтому два правила пропуска:
  stale — хай последних суток поставлен раньше, чем `max_high_age_h` часов назад (считая от начала часа, в котором он был):
          в бэктесте 167 сделок из 834, −0.2% на сделку;
  creep — за последние сутки больше `max_hot_hours` «горячих» часов (оборот часа от `hot_mult` норм часа): разгон ползучий.
          В бэктесте один горячий час — +5.9% на сделку, два — +3.1%, три — +2.2%, четыре — +0.8%, шесть и больше — −0.5%.
Вместе остаётся 442 сделки из 834, +3.65% на сделку (было +2.24%), в обеих частях года +3.6% и +3.7%.

Две теории сразу (12.11, автор). По
умолчанию форма только помечается (`skip_shape=False`): книга берёт все сигналы, как раньше, а в сигнале стоит
`shape` — '' (резкий), 'stale' или 'creep'. Итог «все входы» — прежнее правило, итог «только резкие» — правило с отбором;
это одни и те же сделки, второй итог — часть первого. С `skip_shape=True` поздние и ползучие не берутся вовсе; пропущенный
сигнал всё равно считается началом разгона: пауза по монете идёт от него, чтобы не войти в тот же разгон позже.

Кандидаты (12.11, автор). Подробную историю стакана биржа не отдаёт (в бесплатном архиве Binance с 2023 года есть только срезы
глубины) — её можно только записать самим. Поэтому детектор отмечает монеты, которые уже
близко к условию (`watch_rise`, `watch_mult` — по умолчанию +7% и ×5), в `watch`; сканер по этому списку заранее закрепляет
монету в сборщике стакана, чтобы подъём, вершина и возврат были записаны целиком, а не с момента сигнала.
"""
from __future__ import annotations

from dataclasses import dataclass

HOUR = 3600.0
STALE_H = 3.0     # свечи не обновлялись дольше — не оцениваем (норма и рост были бы вчерашними)
UNSET = object()  # «замер не передан»: None занят — он значит «оценить нельзя»


@dataclass
class PumpParams:
    rise: float = 0.10          # рост за 24 часа, не меньше
    mult: float = 10.0          # оборот за сутки к норме, не меньше
    min_base: float = 1e5       # норма оборота: от $100 тыс в сутки (ниже — мёртвый стакан)...
    max_base: float = 2e6       # ...и до $2 млн (выше эффекта нет)
    base_days: int = 7          # норма — среднее за столько суток до последних 24 часов
    cooldown_h: float = 48.0    # между сигналами по одной монете
    max_high_age_h: float = 3.0  # хай суток поставлен не раньше стольких часов назад (от начала его часа); 0 — не проверять
    hot_mult: float = 20.0      # «горячий» час: оборот часа от стольких норм часа (норма часа = норма суток / 24)
    max_hot_hours: int = 3      # горячих часов за сутки не больше; 0 — не проверять
    skip_shape: bool = False    # False — поздние и ползучие разгоны берём, но помечаем (обе теории сразу); True — пропускаем
    watch_rise: float = 0.07    # кандидат в разгон (для записи стакана заранее): рост за сутки от стольких...
    watch_mult: float = 5.0     # ...и оборот к норме от стольких; 0 — кандидатов не отмечать


def measure(bars, price: float, turnover24: float, now: float, p: PumpParams) -> dict | None:
    """Рост, норма и кратность оборота; форма разгона — возраст хая суток и число горячих часов.
    None — оценить нельзя: мало истории, свечи устарели или нет оборота."""
    if not bars or not price or price <= 0:
        return None
    try:
        closed = [b for b in bars if b.ts + HOUR <= now]
        need = (p.base_days + 1) * 24
        if len(closed) < need or now - (closed[-1].ts + HOUR) > STALE_H * HOUR:
            return None
        base = sum(b.turnover or 0.0 for b in closed[-need:-24]) / p.base_days
        ref = closed[-25].c                                  # закрытие часа, закончившегося 24 часа назад (от последнего закрытого)
        day = closed[-24:] + [b for b in bars if b.ts <= now < b.ts + HOUR]      # последние сутки: 24 закрытых часа и текущий
        top = max(day, key=lambda b: (b.h, b.ts))            # час с хаем суток; при равенстве — более поздний
        high_ts = now if price >= top.h else top.ts          # цена сейчас на хае или выше — хай ставится в эту минуту
        hot = sum(1 for b in day if base > 0 and (b.turnover or 0.0) >= p.hot_mult * base / 24)
    except (AttributeError, TypeError, IndexError):
        return None
    if base <= 0 or not ref or ref <= 0:
        return None
    return {"r24": price / ref - 1, "base": base, "mult": (turnover24 or 0.0) / base, "high_age": max(0.0, (now - high_ts) / HOUR), "hot": hot}


def atr_reading(bars, now: float, price: float, n: int = 14, base_days: int = 7) -> dict:
    """ATR часа на момент сигнала, в долях цены, — тем же способом, что в бэктесте (отчёт, раздел 44; запрос автора 12.11). atr_in — средний истинный диапазон последних n часов,
    считая текущий; atr_x — во сколько раз он выше обычного (среднее за base_days суток, которые кончились сутки назад).
    На годе истории стоп и цель в ATR хуже фиксированных 25% и 15%, а вот сам ATR на входе делит поздние и ползучие
    разгоны: при atr_in до 3.5% они в плюсе (+2.0% на сделку), от 3.5% — в минусе (−0.8%). Пишется в снимок сделки для
    проверки на живых; на вход не влияет. Пустой словарь — истории мало."""
    try:
        closed = [b for b in bars if b.ts + HOUR <= now]
        m = len(closed)
        if m < (base_days + 1) * 24 + 1 or not price or price <= 0:
            return {}
        tr = lambda i: max(closed[i].h - closed[i].l, abs(closed[i].h - closed[i - 1].c), abs(closed[i].l - closed[i - 1].c))
        live = [b for b in bars if b.ts <= now < b.ts + HOUR]
        trs = [tr(i) for i in (range(m - (n - 1), m) if live else range(m - n, m))]
        if live:                                             # текущий час: его хай и лой дополняем ценой сейчас (свечи приходят раз в круг)
            hi, lo, pc = max(live[0].h, price), min(live[0].l, price), closed[-1].c
            trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
        atr_in = sum(trs) / len(trs) / price
        i0, i1 = m - (base_days + 1) * 24, m - 24
        norm = sum(tr(i) / closed[i].c for i in range(i0, i1) if closed[i].c) / (i1 - i0)
    except (AttributeError, TypeError, IndexError, ValueError, ZeroDivisionError):
        return {}
    if atr_in <= 0 or norm <= 0:
        return {}
    return {"atr_in": round(atr_in, 4), "atr_x": round(atr_in / norm, 2)}


def is_pump(m: dict | None, p: PumpParams) -> bool:
    return bool(m) and p.min_base <= m["base"] < p.max_base and m["r24"] >= p.rise and m["mult"] >= p.mult


def shape_of(m: dict, p: PumpParams) -> str:
    """Форма разгона: '' — резкий на кульминации, 'stale' — хай суток старый, 'creep' — ползучий (много горячих часов)."""
    if p.max_high_age_h and m.get("high_age", 0.0) > p.max_high_age_h:
        return "stale"
    if p.max_hot_hours and m.get("hot", 0) > p.max_hot_hours:
        return "creep"
    return ""


class PumpFade:
    """Следит за началом разгона по каждой монете. last_signal — время последнего входа по монете (из книги), чтобы пауза
    переживала перезапуск. on_skip(symbol, reason, m, price, now) — начало разгона, пропущенное по форме (для журнала);
    вызывается только при `skip_shape=True`."""

    def __init__(self, p: PumpParams | None = None, last_signal: dict[str, float] | None = None, on_skip=None):
        self.p = p or PumpParams()
        self.last: dict[str, float] = dict(last_signal or {})
        self.active: set[str] = set()       # монеты, у которых условие сейчас выполнено (разгон идёт)
        self.seen: set[str] = set()         # монеты, которые уже удалось оценить после старта
        self.watch: dict[str, float] = {}   # кандидаты в разгон: монета → когда последний раз была близко к условию
        self.watch_info: dict[str, dict] = {}   # ...и что тогда было: рост, кратность, норма, возраст хая, горячие часы, форма (для дашборда)
        self.on_skip = on_skip
        # начал разгонов / уже шли на старте / попали в паузу / из начал: хай суток старый / ползучий разгон
        self.stats = {"pumps": 0, "late": 0, "cooldown": 0, "stale": 0, "creep": 0}

    def on_tick(self, symbol: str, bars, price: float, turnover24: float, now: float, m=UNSET) -> dict | None:
        """Сигнал {'r24', 'base', 'mult', 'high_age', 'hot', 'shape'} в момент, когда разгон начался; иначе None.
        При `skip_shape=True` поздний и ползучий разгон сигнала не дают (уходят в on_skip).
        m — уже посчитанный замер `measure` (сканер считает его один раз на эту книгу и на «всплеск часа»)."""
        if m is UNSET:
            m = measure(bars, price, turnover24, now, self.p)
        if m is None:
            return None
        if self.p.watch_mult and self.p.min_base <= m["base"] < self.p.max_base and m["r24"] >= self.p.watch_rise and m["mult"] >= self.p.watch_mult:
            self.watch[symbol] = now                         # ещё не разгон, но уже близко: сканер заранее возьмёт её стакан на запись
            self.watch_info[symbol] = {**m, "shape": shape_of(m, self.p), "price": price, "ts": now}
        first = symbol not in self.seen
        self.seen.add(symbol)
        if not is_pump(m, self.p):
            self.active.discard(symbol)
            return None
        if symbol in self.active:
            return None
        self.active.add(symbol)
        if first:                                            # разгон начался до нас — в бэктесте такого входа нет
            self.stats["late"] += 1
            return None
        if now - self.last.get(symbol, 0.0) < self.p.cooldown_h * HOUR:
            self.stats["cooldown"] += 1
            return None
        self.last[symbol] = now                              # пауза идёт и от пропущенного начала: тот же разгон позже не берём
        self.stats["pumps"] += 1
        m["shape"] = shape_of(m, self.p)
        if m["shape"]:
            self.stats[m["shape"]] += 1
            if self.p.skip_shape:
                if self.on_skip:
                    self.on_skip(symbol, m["shape"], m, price, now)
                return None
        return m
