"""Мульти-бот: одна бумажная книга, которая берёт сигналы всех четырёх основных книг и отсеивает их своим набором фильтров.

Как устроено.
  * Сигналы. Книга слушает те же четыре источника, что и основные книги, но видит КАЖДЫЙ сигнал — до их собственных правил:
    вход цены в зону у края коридора (ренж-бот), карточку от порога балла (сетапы), карточку из списка скальпа (скальп),
    снятие у края коридора (ренж-скальп). Стоп, цель и срок — как у книги-источника; у сделок от сетапов работает тот же
    «замок прибыли». Переворотов нет.
  * Сумма. При risk_usd > 0 — одинаковый риск на сделку у всех источников: сумма позиции = риск / расстояние до стопа, но
    не больше max_notional (автор 21.11.2026). При risk_usd = 0 — как у
    книги-источника: $100 у ренжа и сетапов, свой риск у скальпов.
  * Фильтры. Десять фильтров, определения — те же, что в исследовании (reports/2026-11-18-scripts/y1_signals_table.py), так что
    живая книга и таблица сигналов считают одно и то же. Для каждого источника свой набор; он лежит в
    data/research/multibot_filters.json и выбирается скриптом y5_select_filters.py: полный перебор сочетаний на прошлых днях,
    в набор идут фильтры, которые в плюсе в среднем и в 80% сочетаний остальных. Файла нет — набор по умолчанию (тот же
    выбор на 11–18.11).
  * Одна позиция на монету на всю книгу, от какого бы источника ни пришёл сигнал.
  * Пропуски пишутся в журнал (книга multi, причина — ключ фильтра) со снимком: по ним потом видно, что дал бы другой набор.

Что это пока НЕ умеет: выбирать фильтры «под ситуацию» отдельно для каждого сигнала. Первая проверка такой модели на новых
днях дала минус (reports/2026-11-18-multibot.md); когда таблица сигналов наберёт несколько недель, выбор станет частью
`blocked`. Сейчас ситуация учитывается через сами фильтры: каждый из них — условие на ситуацию сигнала.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .context import day_context, move4
from .paper import HOUR, Costs, Params as RangeParams, good_range, open_position, settle_funding, sized
from .paper_scalp import PaperScalp, ScalpParams, geometry
from .paper_setups import SetupParams, SetupPosition, exit_reason, lock_level, stop_distance

SOURCES = {"range": "ренж", "setups": "сетап", "scalp": "скальп", "rscalp": "ренж-скальп"}
FILTERS = {   # ключ → что отсекает (те же десять, что в таблице сигналов: столбцы f_<ключ>)
    "pl": "лонг, когда цена прижата к лою суток (3+ из 6 последних часов в нижней трети диапазона суток)",
    "ps": "шорт, когда цена прижата к хаю суток",
    "runl": "лонг после падения за сутки от 10%",
    "runs": "шорт после роста за сутки от 10%",
    "thin": "монету с оборотом ниже $2 млн за сутки",
    "wild": "бурную монету: ATR часа от 4.5% цены",
    "conf": "сигнал при встречной карточке по монете",
    "chase": "вход вдогонку: за 4 часа цена уже прошла 5% в сторону входа",
    "nocard": "лонг, когда по монете нет карточки вверх",
    "wide35": "сделку со стопом от 3.5% от входа",
}
SHORT = {"pl": "прижатый лонг", "ps": "прижатый шорт", "runl": "лонг после падения 10%", "runs": "шорт после роста 10%", "thin": "оборот ниже $2 млн", "wild": "бурная монета",
         "conf": "встречная карточка", "chase": "вход вдогонку", "nocard": "лонг без карточки вверх", "wide35": "стоп от 3.5%"}
# выбор «устойчиво полезные на прошлых днях» по таблице сигналов 11–18.11 (y5_select_filters.py) — на случай, если файла нет
DEFAULT_FILTERS = {"range": ["pl", "wild", "nocard"], "setups": ["pl", "ps", "nocard"], "scalp": ["pl", "thin", "conf", "nocard"], "rscalp": ["pl", "nocard"]}
SIDE_OFF = "side_off"     # причина пропуска: сторона этого источника выключена кнопкой (direction.SourceSides, 07.12)
OTHER = {SIDE_OFF: "сторона источника выключена кнопкой"}   # подписи причин пропуска, которые не фильтры
SKIP_REPEAT_S = 1800      # один и тот же пропуск (источник, монета, сторона, фильтр) пишем в журнал не чаще раза в полчаса
SCALP_COOLDOWN_S = 1800   # пауза по монете после выхода для сигналов скальпа и ренж-скальпа — как у этих книг


def load_filters(path) -> tuple[dict[str, list[str]], dict]:
    """(наборы фильтров по источникам, сведения о выборе) из JSON; файла нет или он битый — набор по умолчанию."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        sets = {s: [k for k in d["filters"].get(s, []) if k in FILTERS] for s in SOURCES}
        return sets, {"source": "файл", "built": d.get("built", ""), "days": d.get("days", ""), "path": str(path)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {s: list(v) for s, v in DEFAULT_FILTERS.items()}, {"source": "по умолчанию", "built": "18.11.2026", "days": "11–18.11"}


class MultiBot(PaperScalp):
    """Позиции и сделки — в paper_multi_positions / paper_multi_trades; источник сделки записан в начале названия сигнала
    («ренж: край коридора», «сетап: Снят лой», «скальп: Ложный пробой вниз», «ренж-скальп: снят лой у низа коридора»)."""

    def __init__(self, db: sqlite3.Connection, filters: dict[str, list[str]] | None = None, meta: dict | None = None,
                 range_p: RangeParams | None = None, setup_p: SetupParams | None = None, scalp_p: ScalpParams | None = None,
                 c: Costs | None = None, log=print, notify=None, journal=None, range_notional: float = 100.0, setup_notional: float = 100.0,
                 risk_usd: float = 0.0, max_notional: float = 0.0):
        scalp_p = scalp_p or ScalpParams()
        super().__init__(db, scalp_p, c, log=log, notify=notify, prefix="paper_multi", title="мульти-бот", journal=journal)
        self.range_p, self.setup_p = range_p or RangeParams(), setup_p or SetupParams()
        self.range_notional, self.setup_notional = range_notional, setup_notional
        self.risk_usd, self.max_notional = max(0.0, risk_usd), max(0.0, max_notional)   # одинаковый риск на сделку у всех источников; 0 — как у источника
        self.filters = {s: set((filters or DEFAULT_FILTERS).get(s, ())) & set(FILTERS) for s in SOURCES}
        self.meta = meta or {}
        self.prev_zone: dict[str, str | None] = {}
        self.fstats: dict[str, dict[str, int]] = {s: {} for s in SOURCES}      # источник → {фильтр или «взято»/«занята»: сколько раз}
        self._skip_logged: dict[tuple, float] = {}
        self.since = self._started()

    def _started(self) -> float:
        """С какого момента идёт учёт этой книги: первый запуск мульти-бота или общий сброс бумажных книг, что позже."""
        self.db.execute("CREATE TABLE IF NOT EXISTS paper_meta (key TEXT PRIMARY KEY, value TEXT)")
        got = dict(self.db.execute("SELECT key, value FROM paper_meta WHERE key IN ('multi_since', 'reset_ts')"))
        try:
            first = float(got["multi_since"])
        except (KeyError, TypeError, ValueError):
            first = time.time()
            self.db.execute("INSERT OR REPLACE INTO paper_meta VALUES ('multi_since', ?)", (str(first),))
            self.db.commit()
        try:
            return max(first, float(got.get("reset_ts") or 0.0))
        except (TypeError, ValueError):
            return first

    # ---------- фильтры ----------
    def blocked(self, source: str, symbol: str, name: str, side: int, price: float, now: float, stop_dist: float,
                atr: float | None, turnover: float, bars) -> str | None:
        """Ключ первого сработавшего фильтра набора этого источника или None. Определения — как в таблице сигналов."""
        act = self.filters.get(source) or ()
        if not act:
            return None
        ctx = day_context(bars, price, side, now) if {"pl", "ps", "runl", "runs"} & set(act) else None
        if ctx is not None:
            if "pl" in act and side > 0 and ctx.hold >= 0.5:
                return "pl"
            if "ps" in act and side < 0 and ctx.hold >= 0.5:
                return "ps"
            if "runl" in act and side > 0 and ctx.run >= 0.10:
                return "runl"
            if "runs" in act and side < 0 and ctx.run >= 0.10:
                return "runs"
        if "thin" in act and turnover and turnover < 2e6:
            return "thin"
        if "wild" in act and atr and price and atr / price >= 0.045:
            return "wild"
        if "wide35" in act and stop_dist >= 0.035:
            return "wide35"
        if "chase" in act:
            m4 = move4(bars)
            if m4 is not None and side * m4 >= 0.05:
                return "chase"
        cards_of = getattr(self.journal, "cards", None) if {"conf", "nocard"} & set(act) else None
        if cards_of is not None:
            cards = cards_of(symbol, name)
            if "conf" in act and any(b == -side for _, b, _ in cards):
                return "conf"
            if "nocard" in act and side > 0 and not any(b == side for _, b, _ in cards):
                return "nocard"
        return None

    def _count(self, source: str, key: str) -> None:
        self.fstats[source][key] = self.fstats[source].get(key, 0) + 1

    def _take(self, source: str, symbol: str, name: str, side: int, score: float, price: float, now: float, stop: float, tp: float,
              hold_h: float, notional: float, risk: float, atr: float | None, turnover: float, bars, lo: float = 0.0, hi: float = 0.0) -> SetupPosition | None:
        """Сигнал источника с уже посчитанными уровнями: занята ли монета → фильтры → вход."""
        self.stats["cards"] += 1
        label = f"{SOURCES[source]}: {name}" if name else SOURCES[source]
        cd = SCALP_COOLDOWN_S if source in ("scalp", "rscalp") else 0.0
        if symbol in self.positions or now - self.last_exit.get(symbol, 0.0) < cd:
            self.stats["busy"] += 1
            self._count(source, "занята")
            return None
        entry = price * (1 + self.c.slip * side)
        if notional <= 0 or not entry or (entry - stop) * side <= 0:          # уровни не сходятся (цена уже за стопом) — не сделка
            self.stats["quiet"] += 1
            return None
        extra = {"src": source, "stop_dist": round(abs(entry - stop) / entry, 5), "turnover": turnover, "atr": atr or 0.0}
        why = "manual" if (self.direction is not None and self.direction.blocked(side)) else \
            SIDE_OFF if (self.sides is not None and self.sides.blocked(source, side)) else \
            self.blocked(source, symbol, name, side, price, now, abs(entry - stop) / entry, atr, turnover, bars)
        if why:
            self._count(source, why)
            key = (source, symbol, side, why)
            if now - self._skip_logged.get(key, 0.0) >= SKIP_REPEAT_S:
                self._skip_logged[key] = now
                if self.journal:
                    self.journal.skip(self.book, symbol, side, price, now, why, label, extra=extra)
                self.log(f"{time.strftime('%H:%M:%S', time.localtime(now))} 🧩 мульти-бот: {symbol} {label} {'↑' if side > 0 else '↓'} — пропуск: "
                         f"{SHORT.get(why) or OTHER.get(why, 'сторона выключена')}")
            return None
        pos = SetupPosition(symbol, side, entry, now, notional, stop, tp, now + hold_h * HOUR, lo, hi, fees=notional * self.c.taker, last_check=now,
                            turnover=turnover, risk=risk, setup=label, score=score, atr=atr or 0.0, best=entry)
        if self.journal:
            pos.ctx = self.journal.snapshot(symbol, side, price, now, exclude=name, extra={"src": source})
        self.positions[symbol] = pos
        self._save(pos)
        self.stats["opened"] += 1
        self._count(source, "взято")
        msg = (f"{'LONG' if side > 0 else 'SHORT'} {symbol} @ {entry:.6g} · {label} · стоп {stop:.6g} ({abs(entry - stop) / entry * 100:.1f}%)"
               + (f" · цель {tp:.6g} ({abs(tp / entry - 1) * 100:.1f}%)" if tp else "") + f" · ${notional:.0f}, риск ${risk:.2f} · до {hold_h:g} ч")
        self.log(f"{time.strftime('%H:%M:%S', time.localtime(now))} 🧩 мульти-бот: {msg}")
        if self.notify:
            self.notify(f"🧩 мульти-бот: {msg}")
        return pos

    # ---------- четыре источника сигналов ----------
    def on_range(self, st, now: float, atr=None) -> SetupPosition | None:
        """Тик монеты: цена вошла из середины коридора в зону у края — сигнал ренж-бота (лонг у низа, шорт у верха)."""
        last = getattr(st, "last", None)
        sym, price, r = st.symbol, getattr(last, "last", 0.0), st.range
        if not price:
            return None
        if not good_range(r, self.range_p):
            self.prev_zone[sym] = None
            return None
        zone = r.zone(price, self.range_p.zone)
        prev, self.prev_zone[sym] = self.prev_zone.get(sym), zone
        if not (prev == "middle" and zone in ("bottom", "top")):
            return None
        side = 1 if zone == "bottom" else -1
        turnover = getattr(last, "turnover24h", 0.0) or 0.0
        cand = open_position(sym, side, price, now, r, self.range_p, self.c, self.range_notional, turnover=turnover,
                             risk_usd=self.risk_usd, max_notional=self.max_notional)
        atr = atr() if callable(atr) else atr                    # ATR считаем только на сигнале, а не на каждом тике
        return self._take("range", sym, "край коридора", side, 0.0, price, now, cand.stop, cand.tp, self.range_p.max_hold_h, cand.notional, cand.risk,
                          atr, turnover, getattr(st, "bars", None), lo=r.lo, hi=r.hi)

    def on_setup(self, symbol: str, name: str, bias: int, score: float, price: float, now: float, atr: float | None = None, bars=None,
                 turnover: float = 0.0) -> SetupPosition | None:
        """Карточка от порога балла — сигнал книги сетапов. Стоп за хай/лой суток в пределах 1–4 ATR, цель 1.5 ATR, 48 часов."""
        if bias == 0 or score < self.setup_p.min_score or not price or price <= 0:
            return None
        side = 1 if bias > 0 else -1
        entry = price * (1 + self.c.slip * side)
        dist, _ = stop_distance(side, entry, atr, bars, self.setup_p)
        stop = entry - side * dist
        tp = entry + side * self.setup_p.tp_atr * atr if (self.setup_p.tp_atr and atr) else 0.0
        notional, risk = sized(self.setup_notional, entry, stop, self.risk_usd, self.max_notional)
        return self._take("setups", symbol, name, side, score, price, now, stop, tp, self.setup_p.hold_h, notional, risk, atr, turnover, bars)

    def on_card(self, symbol: str, name: str, bias: int, score: float, price: float, now: float, atr: float | None = None, turnover: float = 0.0,
                bars=None) -> SetupPosition | None:
        """Карточка из списка скальпа (её вид и стрелка совпадают) — сигнал скальп-книги: цель 2–3%, стоп 2–5%, сутки."""
        side = self.p.setups.get(name)
        if not side or bias != side or not price or price <= 0:
            return None
        return self._scalp_like("scalp", symbol, name, side, score, price, now, atr, turnover, bars)

    def on_edge(self, symbol: str, name: str, side: int, price: float, now: float, atr: float | None = None, turnover: float = 0.0,
                bars=None) -> SetupPosition | None:
        """Снятие хая/лоя у края коридора — сигнал ренж-скальпа; уровни как у скальпа."""
        if side not in (1, -1) or not price or price <= 0:
            return None
        return self._scalp_like("rscalp", symbol, name, side, 0.0, price, now, atr, turnover, bars)

    def _scalp_like(self, source: str, symbol: str, name: str, side: int, score: float, price: float, now: float, atr, turnover: float, bars):
        geo = geometry(price, atr, self.p)
        if geo is None:                                           # монета слишком тихая или ATR неизвестен — у скальпа это не сигнал
            self.stats["quiet"] += 1
            return None
        sl, tp = geo
        entry = price * (1 + self.c.slip * side)
        stop = entry * (1 - sl * side)
        if self.risk_usd:
            notional, risk = sized(self.p.notional, entry, stop, self.risk_usd, self.max_notional)
        else:
            notional, risk = sized(self.p.notional, entry, stop, self.p.risk_usd, self.p.max_notional)
        return self._take(source, symbol, name, side, score, price, now, stop, entry * (1 + tp * side), self.p.hold_h, notional, risk, atr, turnover, bars)

    # ---------- сопровождение ----------
    def on_tick(self, symbol: str, price: float, funding_rate: float, now: float, next_funding: float = 0.0) -> None:
        pos = self.positions.get(symbol)
        if not pos or not price:
            return
        if not pos.setup.startswith(SOURCES["setups"] + ":"):
            super().on_tick(symbol, price, funding_rate, now, next_funding)
            return
        settle_funding(pos, funding_rate, next_funding, now)      # сделка от сетапов: тот же «замок прибыли», что у книги сетапов
        pos.last_check = now
        if not pos.best:
            pos.best = pos.entry
        if (price - pos.best) * pos.side > 0:
            pos.best = price
        reason = exit_reason(pos, price, now)
        if reason in (None, "time"):
            lk = lock_level(pos, self.setup_p)
            if lk is not None and (price - lk) * pos.side <= 0:
                reason = "lock"
        if reason == "tp":
            self._close(pos, pos.tp, now, reason, maker=True)
        elif reason:
            self._close(pos, price, now, reason, maker=False)
        else:
            self._save(pos)

    # ---------- сводка ----------
    @staticmethod
    def source_of(label: str) -> str:
        head = (label or "").split(":")[0]
        return next((k for k, v in SOURCES.items() if v == head), "range")

    def summary(self, prices: dict[str, float]) -> dict:
        s = super().summary(prices)
        by = {k: {"n": 0, "pnl": 0.0, "wins": 0, "open": 0, "open_pnl": 0.0} for k in SOURCES}
        for t in self.trades:
            b = by[self.source_of(t.setup)]
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
        for r in s["open"]:
            b = by[self.source_of(r["setup"])]
            b["open"] += 1
            b["open_pnl"] += r["pnl"]
        s["by_source"] = by
        s["filters"] = {k: sorted(v) for k, v in self.filters.items()}
        s["filter_names"] = {**SHORT, **OTHER}
        s["source_names"] = SOURCES
        s["filters_meta"] = self.meta
        s["fstats"] = self.fstats
        s["since"] = self.since
        s["risk_usd"], s["max_notional"] = self.risk_usd, self.max_notional
        return s


MultiBot.sides = None   # стороны по источникам (direction.SourceSides): задаёт сканер; None — выключателя нет, берутся обе
