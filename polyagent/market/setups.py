"""Сетапы: ситуации, где сходятся несколько факторов. Бот находит, человек решает.

Факторы — факты о монете: уровни и их снятие (часовые свечи), сжатие и наторгованность, объём и дельта
сделок, OI против цены, фандинг, доля счетов в лонге, положение в коридоре. У каждого вес и уклон
(+1 бычий, −1 медвежий, 0 нейтральный). Сетап — именованная комбинация факторов с итоговым баллом.
"""
from dataclasses import dataclass
from statistics import mean

from .bybit import Bar
from .ranges import Range


@dataclass
class Factor:
    key: str
    family: str      # level | squeeze | flow | position | range
    text: str
    bias: int = 0
    weight: float = 1.0


@dataclass
class Setup:
    symbol: str
    name: str
    bias: int
    score: float
    factors: list[Factor]
    price: float
    ts: float
    model: dict | None = None   # предсказание learn-модели: p_up, exp24, dir, conf (если модель есть)
    lean: float = 0.0           # перевес факторов (сумма bias × weight): знак — направление, модуль — насколько уверенно
    fixed: bool = False         # стрелка задана структурой (снятие края, ложный пробой), а не перевесом факторов — не липкая

    @property
    def texts(self) -> list[str]:
        return [f.text for f in self.factors]


@dataclass
class Inputs:
    bars: list[Bar]                                   # часовые свечи, последняя — текущая незакрытая
    oi_hist: list[tuple[float, float]] | None = None  # (ts, OI) по возрастанию, часовые
    funding: float = 0.0
    buy_ratio: float | None = None
    delta: tuple[float, float, float] | None = None   # (покупки $, продажи $, охват сек)
    rng: Range | None = None
    spike_text: str | None = None                     # свежий всплеск из быстрого слоя


def fmt(x: float) -> str:
    if x >= 1000:
        return f"{x:,.0f}"
    if x >= 100:
        return f"{x:.2f}"
    if x >= 1:
        return f"{x:.4g}"
    return f"{x:.6g}"


# ---------- уровни ----------

LEVEL_DAYS = ((14, 3.0), (7, 2.5), (2, 1.5))   # старшие уровни: дней → вес снятия
TREND_7D = 0.25                                # разгон/слив за 7 дней от этого — тренд: только при нём снятие уровня может быть продолжением
LEVEL_WEIGHT = dict(LEVEL_DAYS)


def level_refs(bars: list[Bar]) -> list[tuple[int, float, float]]:
    """Старшие уровни без последних 6 свечей: [(дней, хай, лой)] для 14, 7 и 2 дней — те же, что проверяет level_factors.
    Сканер держит их у монеты и ловит прокол с возвратом по тику, чтобы карточка появлялась сразу, а не в медленном цикле."""
    closed = bars[:-1]
    out: list[tuple[int, float, float]] = []
    for days, _ in LEVEL_DAYS:
        ref = closed[-(days * 24 + 6):-6]
        if len(ref) < days * 24 * 0.8:
            continue
        out.append((days, max(b.h for b in ref), min(b.l for b in ref)))
    return out


def level_factors(bars: list[Bar]) -> list[Factor]:
    closed = bars[:-1]
    if len(closed) < 54:
        return []
    cur = bars[-1]
    c = cur.c
    recent = bars[-7:]                      # последние 6 закрытых + текущая
    recent_hi, recent_lo = max(b.h for b in recent), min(b.l for b in recent)
    out: list[Factor] = []
    # уровни без последних 6 свечей: 14д, 7д, 2д — берём самый старший, который снят
    for days, hi, lo in level_refs(bars):
        weight = LEVEL_WEIGHT[days]
        # снятие уровня — факт без направления: на истории «снят лой» не давал отскока (−0.7% сверх рынка, t −2.9)
        if recent_hi > hi and c < hi:
            out.append(Factor("sweep_high", "level", f"снят хай {days}д {fmt(hi)} и возврат под него", 0, weight))
            break
        if recent_lo < lo and c > lo:
            out.append(Factor("sweep_low", "level", f"снят лой {days}д {fmt(lo)} и возврат над него", 0, weight))
            break
    dumped = None
    if len(closed) >= 168 and closed[-168].c > 0:
        up7 = c / closed[-168].c - 1
        if up7 >= TREND_7D:
            out.append(Factor("pumped", "level", f"разгон: {up7 * 100:+.0f}% за 7 дней", 0, 1.0))
        elif up7 <= -TREND_7D:                  # слив — зеркало разгона; добавляется в конце, чтобы не глушить «у лоя»/«пробой лоя»
            dumped = Factor("dumped", "level", f"слив: {up7 * 100:+.0f}% за 7 дней", 0, 1.0)
    if not out:
        ref = closed[-174:-6] if len(closed) >= 174 else closed[:-6]
        hi, lo = max(b.h for b in ref), min(b.l for b in ref)
        if c > hi:
            out.append(Factor("breakout_up", "level", f"пробой хая 7д {fmt(hi)} (+{(c / hi - 1) * 100:.1f}%)", 1, 1.5))
        elif c < lo:
            out.append(Factor("breakout_down", "level", f"пробой лоя 7д {fmt(lo)} ({(c / lo - 1) * 100:.1f}%)", -1, 1.5))
        elif c >= hi * 0.985:
            out.append(Factor("at_high", "level", f"у хая 7д {fmt(hi)} ({(c / hi - 1) * 100:.1f}%)", 0, 1.0))
        elif c <= lo * 1.015:
            out.append(Factor("at_low", "level", f"у лоя 7д {fmt(lo)} (+{(c / lo - 1) * 100:.1f}%)", 0, 1.0))
    if dumped:
        out.append(dumped)
    return out


# ---------- сжатие и наторгованность ----------

def compression_factors(bars: list[Bar]) -> list[Factor]:
    closed = bars[:-1]
    if len(closed) < 168:
        return []
    days = [closed[i:i + 24] for i in range(len(closed) - 168, len(closed), 24)]
    ranges = [(max(b.h for b in d) - min(b.l for b in d)) / mean(b.c for b in d) for d in days]
    turn = [sum(b.turnover for b in d) for d in days]
    avg_r, avg_t = mean(ranges[:-1]), mean(turn[:-1])
    if avg_r <= 0 or avg_t <= 0:
        return []
    cmp, traded = ranges[-1] / avg_r, turn[-1] / avg_t
    out = []
    if cmp <= 0.5:
        out.append(Factor("compression", "squeeze", f"сжатие: ход за 24ч {ranges[-1] * 100:.1f}% = {cmp * 100:.0f}% от обычного",
                          0, 2.0 if cmp <= 0.35 else 1.5))
        if traded >= 0.8:
            out.append(Factor("traded", "squeeze", f"наторговано: объём 24ч {traded * 100:.0f}% от среднего при узком ходе", 0, 1.0))
    return out


# ---------- объём и дельта ----------

def flow_factors(bars: list[Bar], delta: tuple[float, float, float] | None, spike_text: str | None) -> list[Factor]:
    out = []
    closed = bars[:-1]
    base = 0.0   # обычный оборот за час
    if len(closed) >= 48:
        last = closed[-1]
        base = mean(b.turnover for b in closed[-169:-1])
        if base > 0:
            k = last.turnover / base
            direction = 1 if last.c > last.o else -1 if last.c < last.o else 0
            if k >= 6:
                out.append(Factor("volume_climax", "flow", f"объём за час ×{k:.0f} к среднему ({'вверх' if direction > 0 else 'вниз'})", direction, 2.0))
            elif k >= 3:
                out.append(Factor("volume_spike", "flow", f"объём за час ×{k:.1f} к среднему ({'вверх' if direction > 0 else 'вниз'})", direction, 1.5))
    if delta:
        buy, sell, span = delta
        tot = buy + sell
        usual = base * span / 3600   # сколько эта монета обычно наторговывает за такой охват
        # мелкие сделки не в счёт: если за свой охват лента наторговала меньше обычного, это розничная мелочь,
        # а не крупный игрок — такая дельта ничего не говорит (SNDK: +$37k за 6 мин при обычных $160k)
        if tot >= 50_000 and span > 0 and tot >= usual:
            d = (buy - sell) / tot
            if abs(d) >= 0.25:
                out.append(Factor("delta", "flow",
                                  f"дельта {'+' if d > 0 else '−'}${abs(buy - sell) / 1e3:.0f}k ({d * 100:+.0f}%) за {max(span / 60, 1):.0f} мин: "
                                  f"агрессивные {'покупки' if d > 0 else 'продажи'}", 1 if d > 0 else -1, 1.5))
    if spike_text:
        out.append(Factor("spike", "flow", spike_text, 0, 1.0))
    return out


# ---------- позиционирование ----------

def position_factors(bars: list[Bar], oi_hist: list[tuple[float, float]] | None, funding: float,
                     buy_ratio: float | None) -> list[Factor]:
    out = []
    if oi_hist and len(oi_hist) >= 5 and len(bars) >= 6 and oi_hist[-5][1] > 0:
        oi_now = oi_hist[-1][1]
        doi = oi_now / oi_hist[-5][1] - 1
        px = bars[-1].c / bars[-5].c - 1
        if doi >= 0.03 and px <= -0.01:
            out.append(Factor("shorts_building", "position", f"OI {doi * 100:+.1f}% за 4ч при цене {px * 100:+.1f}%: набирают шорт", -1, 1.5))
        elif doi >= 0.03 and px >= 0.01:   # на истории направления не давало (−0.2% за сутки, n=441)
            out.append(Factor("longs_building", "position", f"OI {doi * 100:+.1f}% за 4ч при цене {px * 100:+.1f}%: набирают лонг", 0, 1.5))
        elif doi <= -0.03 and px <= -0.01:
            out.append(Factor("long_liquidation", "position", f"OI {doi * 100:+.1f}% за 4ч при цене {px * 100:+.1f}%: вынос лонгов", 1, 1.5))
        elif doi <= -0.03 and px >= 0.01:
            out.append(Factor("short_covering", "position", f"OI {doi * 100:+.1f}% за 4ч при цене {px * 100:+.1f}%: закрытие шортов", -1, 1.0))
        elif doi >= 0.03:
            out.append(Factor("oi_building", "position", f"OI {doi * 100:+.1f}% за 4ч при цене на месте: позиции набирают", 0, 1.0))
        mx = max(o for _, o in oi_hist)
        if len(oi_hist) >= 24 and oi_now >= 0.98 * mx:
            out.append(Factor("oi_high", "position", f"OI на максимуме за {len(oi_hist)} ч", 0, 1.0))
    if funding >= 0.0003:
        out.append(Factor("funding_high", "position", f"фандинг {funding * 100:+.3f}%: лонги платят", -1, 1.5 if funding >= 0.0006 else 1.0))
    elif funding <= -0.0002:
        # отрицательный фандинг — НЕ топливо для сквиза: на истории при фандинге ≤ −0.1% монета падала ещё на 6% за сутки.
        # Шорт здесь обычно набирает тот, кто двигает монету, а не толпа.
        out.append(Factor("funding_low", "position", f"фандинг {funding * 100:+.3f}%: шорты платят и не выходят", -1,
                          1.5 if funding <= -0.001 else 1.0))
    if buy_ratio is not None:
        if buy_ratio >= 0.70:
            out.append(Factor("ls_long_crowded", "position", f"{buy_ratio * 100:.0f}% счетов в лонге", -1, 1.0))
        elif buy_ratio <= 0.40:
            out.append(Factor("ls_short_crowded", "position", f"только {buy_ratio * 100:.0f}% счетов в лонге", 0, 1.0))
    return out


# ---------- коридор ----------

# Ложный пробой «в игре», пока цена остаётся в своей половине коридора. Ушла за середину — сигнал отыгран, и это уже не
# ложный пробой, а обычное положение в коридоре (11.11, автор по INJ: прокол низа был вечером 10.11, а в 02:43 цена у верха
# коридора снимала 2-дневный хай — бот одновременно писал «Снят хай ↓» и «Ложный пробой вниз ↑», и скальп-бот купил у хая).
FAKE_BREAK_MAX_POS = 0.5


def range_factors(bars: list[Bar], rng: Range | None) -> list[Factor]:
    if not rng or not bars:
        return []
    c = bars[-1].c
    recent = bars[-12:]
    hi12, lo12 = max(b.h for b in recent), min(b.l for b in recent)
    desc = f"коридор {fmt(rng.lo)}–{fmt(rng.hi)} ({rng.bars / 24:.0f} дн, касаний {rng.top_touches}/{rng.bot_touches})"
    pos = rng.pos(c)
    if hi12 > rng.hi * 1.004 and c < rng.hi and pos >= 1 - FAKE_BREAK_MAX_POS:   # сам по себе направления не даёт (на истории ≈ 0)
        return [Factor("fake_break_up", "range", f"ложный пробой верха, {desc}", 0, 2.0)]
    if lo12 < rng.lo * 0.996 and c > rng.lo and pos <= FAKE_BREAK_MAX_POS:
        return [Factor("fake_break_down", "range", f"ложный пробой низа, {desc}", 0, 2.0)]
    zone = rng.zone(c)
    if zone == "top":
        return [Factor("range_top", "range", f"верх коридора, {desc}", 0, 1.0)]
    if zone == "bottom":
        return [Factor("range_bottom", "range", f"низ коридора, {desc}", 0, 1.0)]
    if zone == "break_up":
        return [Factor("range_break_up", "range", f"пробой вверх, {desc}", 1, 1.5)]
    if zone == "break_down":
        return [Factor("range_break_down", "range", f"пробой вниз, {desc}", -1, 1.5)]
    return []


def compute_factors(inp: Inputs) -> list[Factor]:
    return (level_factors(inp.bars) + range_factors(inp.bars, inp.rng) + compression_factors(inp.bars)
            + position_factors(inp.bars, inp.oi_hist, inp.funding, inp.buy_ratio)
            + flow_factors(inp.bars, inp.delta, inp.spike_text))


# ---------- сетапы ----------

def find_setups(symbol: str, factors: list[Factor], price: float, ts: float, min_score: float = 4.0, lean_min: float = 1.0,
                rng: Range | None = None) -> list[Setup]:
    """lean_min — минимальный перевес факторов (сумма bias × weight), чтобы у карточки вообще было направление: при перевесе в
    полфактора стрелка болталась бы от любого импульса, а бумажный бот — вместе с ней. rng — коридор монеты, если он есть:
    в боковике снятие края и ложный пробой — только разворот."""
    keys = {f.key: f for f in factors}
    total = sum(f.weight for f in factors)
    bias_sum = sum(f.bias * f.weight for f in factors)
    out: list[Setup] = []

    def make(name: str, bias: int, lead: str, lean_v: float | None = None, fixed: bool = False) -> None:
        ordered = [keys[lead]] + [f for f in factors if f.key != lead]
        out.append(Setup(symbol, name, bias, round(total, 1), ordered, price, ts,
                         lean=round(bias_sum if lean_v is None else lean_v, 2), fixed=fixed))

    others = lambda k: any(f.key != k for f in factors)   # noqa: E731
    lean = 1 if bias_sum >= lean_min else -1 if bias_sum <= -lean_min else 0   # направление задают факторы позиционирования и потока

    def structural(kind: str) -> tuple[int, float]:
        """Стрелка «Снят лой/хай» и «Ложного пробоя» (правило автора 08.11). По умолчанию разворот: снят лой → вверх, снят хай → вниз.
        Продолжение — только вне боковика, при тренде туда же (слив/разгон ≥ 25% за 7 дней или пробой коридора/уровня в ту же
        сторону) и если остальные факторы тоже клонят туда. Возвращает (bias, lean): при развороте против факторов уверенность
        минимальная (lean_min) — стрелку это не меняет, но и липкости ей не добавляет."""
        low = kind in ("sweep_low", "fake_break_down")
        rev = 1 if low else -1
        trend_keys = ("dumped", "range_break_down", "breakout_down") if low else ("pumped", "range_break_up", "breakout_up")
        in_range = rng is not None and not ("range_break_down" in keys or "range_break_up" in keys)
        if not in_range and lean == -rev and any(k in keys for k in trend_keys):
            return -rev, bias_sum                                         # продолжение при тренде
        agree = bias_sum * rev > 0
        return rev, rev * (max(lean_min, abs(bias_sum)) if agree else lean_min)

    near_high = any(k in keys for k in ("at_high", "breakout_up", "sweep_high", "range_top", "fake_break_up", "pumped"))
    for key, name in (("sweep_high", "Снят хай"), ("sweep_low", "Снят лой"),
                      ("fake_break_up", "Ложный пробой вверх"), ("fake_break_down", "Ложный пробой вниз")):
        if key in keys and others(key):
            b, lv = structural(key)
            make(name, b, key, lv, fixed=True)
    if "compression" in keys:
        lvl = next((k for k in ("breakout_up", "at_high", "range_top", "breakout_down", "at_low", "range_bottom") if k in keys), None)
        if lvl:
            name = "Сжатие у уровня" + (", наторговано" if "traded" in keys else "")
            make(name, 1 if lvl in ("breakout_up", "at_high", "range_top") else -1, "compression")
    crowd_long = [k for k in ("funding_high", "ls_long_crowded", "longs_building") if k in keys]
    crowd_short = [k for k in ("funding_low", "ls_short_crowded", "shorts_building") if k in keys]
    if len(crowd_long) >= 2 and "oi_high" in keys:
        make("Лонги перегружены", -1, crowd_long[0])
    if len(crowd_short) >= 2 and "oi_high" in keys:
        # шорт набирает тот, кто двигает монету: на истории −1.9% за сутки, после разгона −2.7%, при фандинге ≤ −0.1% −6.4%
        make("Набор шортов после разгона" if near_high else "Набор шортов", -1, crowd_short[0])
    if "long_liquidation" in keys and ("volume_climax" in keys or "volume_spike" in keys):
        make("Капитуляция лонгов", 1, "long_liquidation")
    if not out and len({f.family for f in factors}) >= 3 and total >= min_score + 1:
        make("Сходятся факторы", lean, factors[0].key)
    return [s for s in out if s.score >= min_score]
