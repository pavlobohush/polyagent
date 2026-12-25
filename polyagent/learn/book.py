"""Стакан и лента: чистые структуры без сети, чтобы их можно было проверить тестами.

Book — локальная копия стакана по снапшотам и дельтам Bybit; считает глубину, перекос и крупные заявки («стены»).
WallTracker — следит за стенами во времени: когда появилась, сколько жила, исполнили её или сняли.
TradeAgg — агрегирует ленту: минутные покупки/продажи, крупные сделки, выносы по рынку (всплески за 10 с).
"""
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, field
from statistics import median

# Полосы расстояния от середины стакана для подробной записи (доли цены): у цены шаг 0.05%, дальше реже, до 10%.
# 12.11.2026, разбор разгона PRL: цену на +16% подняли без перевеса рыночных покупок — игрок работал лимитными заявками,
# а это видно только в стакане, по тому, как стоят и переставляются заявки у цены.
LADDER_EDGES = (0.0005, 0.001, 0.0015, 0.002, 0.003, 0.004, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.03, 0.04, 0.06, 0.10)


class Book:
    def __init__(self, symbol: str):
        self.symbol = symbol
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.ts = 0.0
        self.ready = False

    def apply(self, kind: str, data: dict, ts: float) -> None:
        """kind: snapshot | delta. Размер "0" в дельте = уровень убрать."""
        if kind == "snapshot":
            self.bids.clear()
            self.asks.clear()
            self.ready = True
        for side, levels in ((self.bids, data.get("b") or []), (self.asks, data.get("a") or [])):
            for p, s in levels:
                p, s = float(p), float(s)
                if s <= 0:
                    side.pop(p, None)
                else:
                    side[p] = s
        self.ts = ts

    def best(self) -> tuple[float, float] | None:
        if not self.bids or not self.asks:
            return None
        return max(self.bids), min(self.asks)

    def mid(self) -> float | None:
        b = self.best()
        return (b[0] + b[1]) / 2 if b else None

    def depth_usd(self, pct: float) -> tuple[float, float]:
        """Долларовая глубина в пределах pct от середины: (биды, аски)."""
        m = self.mid()
        if not m:
            return 0.0, 0.0
        lo, hi = m * (1 - pct), m * (1 + pct)
        return (sum(p * s for p, s in self.bids.items() if p >= lo), sum(p * s for p, s in self.asks.items() if p <= hi))

    def stats(self) -> dict | None:
        b = self.best()
        if not b:
            return None
        bid, ask = b
        m = (bid + ask) / 2
        b1, a1 = self.depth_usd(0.01)
        b2, a2 = self.depth_usd(0.02)
        return {"mid": m, "spread_bps": (ask - bid) / m * 1e4, "bid_1pct": b1, "ask_1pct": a1, "bid_2pct": b2, "ask_2pct": a2,
                "imb_1pct": (b1 - a1) / (b1 + a1) if b1 + a1 > 0 else 0.0}

    def ladder(self, edges: tuple = None) -> dict | None:
        """Лестница стакана для подробной записи: лучшие бид и аск с их объёмом в $ и долларовый объём по полосам расстояния
        от середины (границы полос — доли цены, см. LADDER_EDGES: у цены мелко, дальше крупнее). Полоса k — уровни дальше
        границы k−1 и не дальше границы k; всё, что за последней границей, не пишется."""
        b = self.best()
        if not b:
            return None
        edges = edges or LADDER_EDGES
        bid, ask = b
        m = (bid + ask) / 2
        bids, asks = [0.0] * len(edges), [0.0] * len(edges)
        for levels, acc, sign in ((self.bids, bids, -1.0), (self.asks, asks, 1.0)):
            for p, s in levels.items():
                dist = sign * (p / m - 1)
                if dist > edges[-1]:
                    continue
                acc[bisect_left(edges, dist)] += p * s
        return {"mid": m, "bid": bid, "bid_usd": bid * self.bids[bid], "ask": ask, "ask_usd": ask * self.asks[ask], "bids": bids, "asks": asks}

    def walls(self, min_usd: float, ratio: float, pct: float = 0.02, depth_frac: float = 0.03) -> list[tuple[str, float, float, float]]:
        """Крупные заявки в пределах pct от середины: ≥ min_usd, ≥ depth_frac от всей глубины стороны в пределах pct
        (на BTC $300k — обычный уровень, на мелкой монете — стена) и ≥ ratio × медианного уровня. → [(side, price, size, usd)]."""
        m = self.mid()
        if not m:
            return []
        out = []
        for side, levels, ok in (("bid", self.bids, lambda p: p >= m * (1 - pct)), ("ask", self.asks, lambda p: p <= m * (1 + pct))):
            vals = [(p, s, p * s) for p, s in levels.items() if ok(p)]
            if len(vals) < 5:
                continue
            med = median(u for _, _, u in vals)
            floor = max(min_usd, depth_frac * sum(u for _, _, u in vals))
            for p, s, u in vals:
                if u >= floor and u >= ratio * max(med, 1.0):
                    out.append((side, p, s, u))
        return out


@dataclass
class Wall:
    symbol: str
    side: str
    price: float
    usd_max: float
    first_ts: float
    last_ts: float
    mid_first: float
    seen: int = 1
    announced: bool = False


class WallTracker:
    """Стена живёт, пока уровень остаётся крупным. Исчезла — смотрим, прошла ли цена сквозь уровень:
    да → «filled» (её съели), нет → «pulled» (сняли; похоже на спуфинг, если жила недолго)."""

    def __init__(self, min_usd: float, ratio: float, pct: float = 0.02, depth_frac: float = 0.03):
        self.min_usd, self.ratio, self.pct, self.depth_frac = min_usd, ratio, pct, depth_frac
        self.active: dict[tuple[str, str, float], Wall] = {}

    def update(self, book: Book, ts: float) -> list[dict]:
        """Вызывать на каждом срезе. Возвращает закрытые стены (события для базы)."""
        m = book.mid()
        if not m:
            return []
        now_walls = {(book.symbol, side, p): (s, u) for side, p, s, u in book.walls(self.min_usd, self.ratio, self.pct, self.depth_frac)}
        for key, (s, u) in now_walls.items():
            w = self.active.get(key)
            if w:
                w.last_ts, w.usd_max, w.seen = ts, max(w.usd_max, u), w.seen + 1
            else:
                self.active[key] = Wall(key[0], key[1], key[2], u, ts, ts, m)
        closed = []
        for key in [k for k in self.active if k not in now_walls]:
            w = self.active.pop(key)
            crossed = (m <= w.price) if w.side == "bid" else (m >= w.price)
            closed.append({"symbol": w.symbol, "side": w.side, "price": w.price, "usd_max": w.usd_max, "first_ts": w.first_ts,
                           "last_ts": w.last_ts, "life_s": w.last_ts - w.first_ts, "outcome": "filled" if crossed else "pulled",
                           "mid_first": w.mid_first, "mid_end": m, "seen": w.seen})
        return closed


@dataclass
class Minute:
    ts: int
    buy_usd: float = 0.0
    sell_usd: float = 0.0
    n: int = 0
    big_n: int = 0
    max_usd: float = 0.0
    vol: float = 0.0
    pv: float = 0.0

    @property
    def vwap(self) -> float:
        return self.pv / self.vol if self.vol else 0.0


@dataclass
class Campaign:
    """Перетягивание: кто-то двигает монету по рынку в одну сторону, объёмом в разы больше обычного."""
    side: str                 # Buy — тянут вверх, Sell — вниз
    start_ts: float
    start_price: float
    threshold: float          # порог старта, $ за минуту
    cum_usd: float = 0.0      # влито по рынку в свою сторону с начала
    cum_against: float = 0.0
    peak_rate: float = 0.0    # максимум потока за 30 с
    last_rate: float = 0.0
    last_price: float = 0.0
    wave: int = 1
    fading_sent: bool = False
    big_sent: bool = False    # дошло до «крупного» (camp_big) — это уже в Telegram
    quiet_since: float | None = None

    def state(self, now: float, typical_minute: float) -> dict:
        return {"side": self.side, "start_ts": self.start_ts, "duration_s": now - self.start_ts, "cum_usd": self.cum_usd,
                "cum_against": self.cum_against, "rate30": self.last_rate, "peak_rate30": self.peak_rate, "start_price": self.start_price,
                "last_price": self.last_price, "change": (self.last_price / self.start_price - 1) if self.start_price else 0.0,
                "wave": self.wave, "fading": self.fading_sent, "big": self.big_sent, "ratio": self.cum_usd / max(typical_minute, 1.0)}


class _Window:
    """Скользящее окно по сделкам: суммы покупок и продаж за последние sec секунд, O(1) на сделку.
    Раньше каждая сделка заново пробегала все сделки за 90 с — на ликвидной монете это было 55% CPU коллектора (профиль 08.11)."""
    __slots__ = ("sec", "q", "buy", "sell")

    def __init__(self, sec: float):
        self.sec, self.q, self.buy, self.sell = sec, deque(), 0.0, 0.0

    def add(self, ts: float, side: str, usd: float) -> None:
        self.q.append((ts, side, usd))
        if side == "Buy":
            self.buy += usd
        else:
            self.sell += usd
        # Чистим старое сразу (16.11.2026): раньше окно чистилось только в at(), а at() для 30-секундного окна вызывается лишь
        # во время «перетягивания». Между ними окно копило все сделки монеты — за 46 часов работы сканер съел 12.8 ГБ памяти.
        self.at(ts)

    def at(self, ts: float) -> tuple[float, float]:
        """Выкинуть устаревшее (t < ts − sec) и вернуть (покупки, продажи) — то же, что честный пробег по сделкам с t ≥ ts − sec."""
        q, edge = self.q, ts - self.sec
        while q and q[0][0] < edge:
            _, side, usd = q.popleft()
            if side == "Buy":
                self.buy -= usd
            else:
                self.sell -= usd
        if not q:                                     # окно опустело — сбрасываем накопленную ошибку сложения float
            self.buy = self.sell = 0.0
        return max(self.buy, 0.0), max(self.sell, 0.0)


class TradeAgg:
    """Лента одной монеты: минутные агрегаты, крупные сделки, выносы, перетягивание — всё относительно ЕЁ обычного оборота.

    «Крупная» сделка — не $50k для всех, а ≥ big_mult × медианной сделки этой монеты (с нижней планкой big_floor).
    Вынос — ≥ burst_ratio к обычному 10-секундному обороту и ≥ burst_mult обычных минут. Перетягивание — за 60 с
    односторонний поток ≥ camp_mult обычных минут (и ≥ camp_floor) при доле ≥ 70%.
    """

    def __init__(self, symbol: str, big_floor: float = 1e4, burst_floor: float = 3e4, burst_ratio: float = 8.0,
                 turnover_per_min: float = 0.0, big_mult: float = 15.0, burst_mult: float = 5.0, camp_floor: float = 5e4,
                 camp_mult: float = 10.0, window_s: int = 10, big_tg: float = 2e5, burst_tg: float = 2e5, camp_big: float = 3e5,
                 burst_floor_min: float = 0.0, burst_floor_frac: float = 0.0, day_turnover: float = 0.0):
        """big_tg / burst_tg / camp_big — долларовые планки «супер важного» (strength 3 → Telegram); относительные условия
        (кратно порогу монеты) должны выполняться одновременно, иначе на тяжёлой монете всё было бы «супер важным»."""
        self.symbol = symbol
        self.big_floor, self.burst_floor, self.burst_ratio = big_floor, burst_floor, burst_ratio
        self.big_tg, self.burst_tg, self.camp_big = big_tg, burst_tg, camp_big
        self.turnover_per_min = turnover_per_min      # ориентир из суточного оборота, пока своей истории мало
        # планка выноса у тихой монеты ниже общей: доля её суточного оборота (burst_floor_frac), но не меньше burst_floor_min;
        # day_turnover — оборот монеты за сутки, наибольший из известных по биржам; 0 или frac = 0 — планка общая
        self.burst_floor_min, self.burst_floor_frac, self.day_turnover = burst_floor_min, burst_floor_frac, day_turnover
        self.big_mult, self.burst_mult, self.camp_floor, self.camp_mult, self.window_s = big_mult, burst_mult, camp_floor, camp_mult, window_s
        self.minutes: dict[int, Minute] = {}
        self.big: list[tuple[float, str, float, float]] = []
        self.recent: deque = deque()                  # (ts, side, usd, price) за последние 90 с
        self.baseline = 0.0                           # EMA оборота за окно window_s
        self.windows_seen = 0                         # сколько окон легло в базовую линию (прогрев)
        self.bursts: list[dict] = []
        self.last_burst_ts = 0.0                      # последняя строка выноса (любая планка)
        self.last_signal_ts = 0.0                     # последний сигнал выноса (общая планка)
        self._last_window_end = 0.0
        self.hist: dict[int, list[float]] = {}        # минута → [покупки, продажи], ~3 часа
        self.sizes: deque = deque(maxlen=400)         # размеры последних сделок, $
        self.recent_big: deque = deque()              # крупные сделки за 5 минут
        self.events: list[dict] = []
        self.last_cluster_ts = 0.0
        self.campaign: Campaign | None = None
        self.last_campaign: dict | None = None
        self.last_price = 0.0
        self.last_ts = 0.0
        self._wins: dict[float, _Window] = {float(s): _Window(float(s)) for s in {window_s, 30, 60}}   # окна выноса и перетягивания
        self._win_list = tuple(self._wins.values())
        self._tm_key, self._tm_val = None, None       # кэш typical_minute: текущая минута в расчёт не входит, значение меняется раз в минуту
        self._tt_val, self._tt_left = None, 0         # кэш typical_trade: медиана 400 размеров пересчитывается раз в 25 сделок, не на каждой

    # ---------- базовые величины монеты ----------
    def typical_minute(self) -> float:
        """Обычный оборот за минуту: медиана последних 60 полных минут; пока их меньше 15 — из суточного оборота."""
        if len(self.hist) >= 16:
            cur = int(self.last_ts // 60) * 60
            if self._tm_key != cur:
                vals = sorted(b + s for k, (b, s) in self.hist.items() if k != cur)[-60:]
                self._tm_key, self._tm_val = cur, (max(median(vals), 1.0) if len(vals) >= 15 else None)
            if self._tm_val is not None:
                return self._tm_val
        return max(self.turnover_per_min, 1.0)

    def typical_trade(self) -> float:
        if len(self.sizes) >= 50:
            if self._tt_val is None or self._tt_left <= 0:
                self._tt_val, self._tt_left = max(median(self.sizes), 1.0), 25
            return self._tt_val
        return max(self.typical_minute() / 40, 1.0)

    def big_threshold(self) -> float:
        return max(self.big_floor, self.big_mult * self.typical_trade())

    def burst_floor_now(self) -> float:
        """Планка выноса в $. С общей планкой ($30 тыс) у монет с оборотом до пары миллионов в сутки выносов не бывает вовсе,
        поэтому у тихой монеты планка — доля её суточного оборота, в пределах от burst_floor_min до общей."""
        if self.burst_floor_frac <= 0 or self.day_turnover <= 0:
            return self.burst_floor
        return min(self.burst_floor, max(self.burst_floor_min, self.burst_floor_frac * self.day_turnover))

    def burst_threshold(self) -> float:
        return max(self.burst_floor_now(), self.burst_mult * self.typical_minute())

    def campaign_threshold(self) -> float:
        return max(self.camp_floor, self.camp_mult * self.typical_minute())

    def flow_between(self, t0: float, t1: float) -> tuple[float, float]:
        """Сколько купили и продали по рынку за [t0, t1] — например, пока стояла стена."""
        k0, k1 = int(t0 // 60) * 60, int(t1 // 60) * 60
        buy = sell = 0.0
        for k, (b, s) in self.hist.items():
            if k0 <= k <= k1:
                buy += b
                sell += s
        return buy, sell

    def _window(self, ts: float, sec: float) -> tuple[float, float]:
        w = self._wins.get(float(sec))
        if w is not None:
            return w.at(ts)
        buy = sell = 0.0                              # окно, которого нет среди скользящих (в коде таких нет) — честный пробег
        for t, side, usd, _ in self.recent:
            if t >= ts - sec:
                if side == "Buy":
                    buy += usd
                else:
                    sell += usd
        return buy, sell

    # ---------- сделка ----------
    def add(self, ts: float, side: str, price: float, size: float) -> None:
        usd = price * size
        self.last_price, self.last_ts = price, ts
        key = int(ts // 60) * 60
        m = self.minutes.get(key)
        if m is None:
            m = self.minutes[key] = Minute(key)
        h = self.hist.get(key)
        if h is None:
            h = self.hist[key] = [0.0, 0.0]
            if len(self.hist) > 200:
                for old in [k for k in self.hist if k < key - 180 * 60]:
                    del self.hist[old]
        if side == "Buy":
            m.buy_usd += usd
            h[0] += usd
        else:
            m.sell_usd += usd
            h[1] += usd
        m.n += 1
        m.vol += size
        m.pv += usd
        m.max_usd = max(m.max_usd, usd)
        self.sizes.append(usd)
        self._tt_left -= 1
        self.recent.append((ts, side, usd, price))
        while self.recent and self.recent[0][0] < ts - 90:
            self.recent.popleft()
        for w in self._win_list:
            w.add(ts, side, usd)
        big_thr = self.big_threshold()
        if usd >= big_thr:
            m.big_n += 1
            self.big.append((ts, side, price, usd))
            self.recent_big.append((ts, side, usd))
            while self.recent_big and self.recent_big[0][0] < ts - 300:
                self.recent_big.popleft()
            if usd >= 5 * big_thr:                                                 # впятеро больше крупной для этой монеты
                self.events.append({"kind": "big_trade", "symbol": self.symbol, "ts": ts, "side": side, "usd": usd, "price": price,
                                    "ratio": usd / self.typical_trade(), "strength": 3 if usd >= max(self.big_tg, 15 * big_thr) else 2})
            same = [u for t_, s_, u in self.recent_big if s_ == side]
            if len(same) >= 3 and sum(same) >= 3 * self.typical_minute() and ts - self.last_cluster_ts > 600:
                self.last_cluster_ts = ts
                self.events.append({"kind": "big_cluster", "symbol": self.symbol, "ts": ts, "side": side, "usd": sum(same), "n": len(same),
                                    "price": price, "ratio": sum(same) / self.typical_minute(),
                                    "strength": 3 if sum(same) >= max(self.burst_tg, 10 * self.typical_minute()) else 2})
        self._check_burst(ts, price)
        self._campaign_check(ts, price, side, usd)

    def _check_burst(self, ts: float, price: float) -> None:
        """Вынос: односторонний поток за окно выше порога монеты. Сигнал (лента алертов, Telegram) — от общей планки, как
        и раньше. У тихой монеты планка ниже (burst_floor_now), и вынос между двумя планками — только строка для графика
        и таблицы выносов; дорос за те же полминуты до общей — строка получает новый размер, и уходит сигнал."""
        buy, sell = self._window(ts, self.window_s)
        tot = buy + sell
        if ts - self._last_window_end >= self.window_s:                            # базовая линия раз в окно
            self.baseline = tot if self.baseline == 0 else 0.97 * self.baseline + 0.03 * tot
            self._last_window_end = ts
            self.windows_seen += 1
        if self.baseline <= 0 or self.windows_seen < 6:                            # прогрев: минута базовой линии
            return
        dom, dom_side = (sell, "Sell") if sell >= buy else (buy, "Buy")
        if dom < self.burst_ratio * self.baseline or dom < 0.7 * tot:
            return
        lock = self.window_s * 3
        thr = self.burst_threshold()
        full = max(self.burst_floor, thr)                                          # порог без скидки тихой монете
        if dom >= full and ts - self.last_signal_ts >= lock:
            ev = {"ts": ts, "symbol": self.symbol, "side": dom_side, "usd": dom, "ratio": dom / self.baseline, "price": price}
            prev = self.bursts[-1] if self.bursts else None                        # строка того же выноса ещё не ушла в базу
            if prev is not None and prev["side"] == dom_side and ts - prev["ts"] < lock and prev["usd"] < full:
                prev["usd"], prev["ratio"] = dom, ev["ratio"]
            else:
                self.bursts.append(ev)
            self.last_signal_ts = self.last_burst_ts = ts
            self.events.append({**ev, "kind": "burst", "strength": 3 if dom >= max(self.burst_tg, 3 * full) else 2 if dom >= 2 * full else 1})
        elif dom >= thr and ts - self.last_burst_ts >= lock:
            self.last_burst_ts = ts
            self.bursts.append({"ts": ts, "symbol": self.symbol, "side": dom_side, "usd": dom, "ratio": dom / self.baseline, "price": price})

    # ---------- перетягивание ----------
    def _campaign_check(self, ts: float, price: float, side: str | None = None, usd: float = 0.0) -> None:
        c = self.campaign
        thr = self.campaign_threshold()
        if c is None:
            buy60, sell60 = self._window(ts, 60)
            net = buy60 - sell60
            tot = buy60 + sell60
            if tot <= 0 or abs(net) < thr or abs(net) / tot < 0.7:
                return
            cside = "Buy" if net > 0 else "Sell"
            first = next((p_ for t, s_, u, p_ in self.recent if t >= ts - 60), price)
            wave = 1
            if self.last_campaign and self.last_campaign["side"] == cside and ts - self.last_campaign["end_ts"] <= 900:
                wave = self.last_campaign["wave"] + 1
            r30 = self._window(ts, 30)
            rate = r30[0] if cside == "Buy" else r30[1]
            c = self.campaign = Campaign(cside, ts - 60, first, thr, cum_usd=buy60 if cside == "Buy" else sell60,
                                         cum_against=sell60 if cside == "Buy" else buy60, peak_rate=rate, last_rate=rate, last_price=price, wave=wave)
            self.events.append({"kind": "campaign_start", "symbol": self.symbol, "ts": ts, "side": cside, "usd": c.cum_usd,
                                "duration_s": 60.0, "price": price, "start_price": first, "change": price / first - 1 if first else 0.0,
                                "ratio": c.cum_usd / max(self.typical_minute(), 1.0), "wave": wave, "strength": 2})
            return
        if side is not None:
            if side == c.side:
                c.cum_usd += usd
            else:
                c.cum_against += usd
        c.last_price = price or c.last_price
        b30, s30 = self._window(ts, 30)
        rate = b30 if c.side == "Buy" else s30
        c.last_rate = rate
        c.peak_rate = max(c.peak_rate, rate)
        dur = ts - c.start_ts
        change = c.last_price / c.start_price - 1 if c.start_price else 0.0
        if not c.big_sent and c.cum_usd >= max(self.camp_big, 3 * thr):          # крупное перетягивание — вот это уже в Telegram
            c.big_sent = True
            self.events.append({"kind": "campaign_big", "symbol": self.symbol, "ts": ts, "side": c.side, "usd": c.cum_usd, "rate": rate,
                                "peak": c.peak_rate, "duration_s": dur, "price": c.last_price, "start_price": c.start_price, "change": change,
                                "ratio": c.cum_usd / max(self.typical_minute(), 1.0), "wave": c.wave, "strength": 3})
        if not c.fading_sent and dur >= 60 and c.cum_usd >= 2 * thr and rate <= 0.25 * c.peak_rate:
            c.fading_sent = True
            self.events.append({"kind": "campaign_fading", "symbol": self.symbol, "ts": ts, "side": c.side, "usd": c.cum_usd, "rate": rate,
                                "peak": c.peak_rate, "duration_s": dur, "price": c.last_price, "start_price": c.start_price, "change": change,
                                "wave": c.wave, "strength": 3 if c.big_sent else 2})
        if rate < 0.5 * self.typical_minute():
            c.quiet_since = c.quiet_since or ts
            if ts - c.quiet_since >= 90:
                self.last_campaign = {"side": c.side, "end_ts": ts, "wave": c.wave, "cum_usd": c.cum_usd}
                self.events.append({"kind": "campaign_end", "symbol": self.symbol, "ts": ts, "side": c.side, "usd": c.cum_usd,
                                    "duration_s": dur, "price": c.last_price, "start_price": c.start_price, "change": change, "wave": c.wave,
                                    "strength": 1})
                self.campaign = None
        else:
            c.quiet_since = None

    def tick(self, now: float) -> None:
        """Раз в несколько секунд без сделок: затухание и конец перетягивания видны и в тишине."""
        if self.campaign is not None:
            self._campaign_check(now, self.last_price)

    def campaign_state(self, now: float) -> dict | None:
        return self.campaign.state(now, self.typical_minute()) if self.campaign else None

    # ---------- выгрузка ----------
    def flush_minutes(self, before_ts: float) -> list[Minute]:
        """Забирает закрытые минуты (ключ + 60 ≤ before_ts)."""
        done = [m for k, m in self.minutes.items() if k + 60 <= before_ts]
        for m in done:
            del self.minutes[m.ts]
        return sorted(done, key=lambda m: m.ts)

    def take_big(self) -> list[tuple[float, str, float, float]]:
        out, self.big = self.big, []
        return out

    def take_bursts(self) -> list[dict]:
        out, self.bursts = self.bursts, []
        return out

    def take_events(self) -> list[dict]:
        out, self.events = self.events, []
        return out


class LiqTracker:
    """Ликвидации одной монеты (с публичных потоков Bybit allLiquidation / Binance forceOrder): каждая пишется в базу и ложится на
    график, а всплеск — когда за 60 с ликвидировали одну сторону на ≥ floor и ≥ mult обычных минут монеты — событие
    liq_cascade: 2 — заметный, 3 — ≥ big и ≥ 3 порогов, каскад, который сам двигает цену."""

    def __init__(self, symbol: str, floor: float = 5e4, mult: float = 2.0, big: float = 2e5, window_s: float = 60.0, cooldown_s: float = 300.0):
        self.symbol = symbol
        self.floor, self.mult, self.big, self.window_s, self.cooldown_s = floor, mult, big, window_s, cooldown_s
        self.recent: deque = deque()          # (ts, side, usd, price) за окно
        self.rows: list[tuple] = []           # для базы: (ts, symbol, side, price, usd)
        self.events: list[dict] = []
        self.last_event_ts = 0.0
        self.total = 0

    def add(self, ts: float, side: str, price: float, size: float, typical_minute: float) -> None:
        """side — чья позиция ликвидирована: long | short."""
        usd = price * size
        self.rows.append((ts, self.symbol, side, price, usd))
        self.total += 1
        self.recent.append((ts, side, usd, price))
        while self.recent and ts - self.recent[0][0] > self.window_s:
            self.recent.popleft()
        thr = max(self.floor, self.mult * typical_minute)
        tot = {"long": 0.0, "short": 0.0}
        for _, s, u, _ in self.recent:
            tot[s] = tot.get(s, 0.0) + u
        dom_side = max(tot, key=tot.get)
        dom = tot[dom_side]
        if dom >= thr and ts - self.last_event_ts >= self.cooldown_s:
            self.last_event_ts = ts
            self.events.append({"kind": "liq_cascade", "symbol": self.symbol, "ts": ts, "side": dom_side, "usd": dom,
                                "n": sum(1 for r in self.recent if r[1] == dom_side), "price": price,
                                "ratio": dom / typical_minute if typical_minute > 0 else 0.0,
                                "strength": 3 if dom >= max(self.big, 3 * thr) else 2})

    def take_rows(self) -> list[tuple]:
        rows, self.rows = self.rows, []
        return rows

    def take_events(self) -> list[dict]:
        ev, self.events = self.events, []
        return ev
