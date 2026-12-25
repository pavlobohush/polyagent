"""Ренж-бот: торговля внутри боковика. Одна логика для симуляции на свечах и живого бумажного режима.

Вход: коридор прошёл фильтр качества, цена пришла из середины в нижнюю зону (лонг) или в верхнюю (шорт).
Выход: цель — середина коридора (лимит), стоп — за краем на долю высоты (рынок), по времени, или коридор исчез.
Учёт честный: комиссии тейкера и мейкера Bybit, проскальзывание на рыночных сделках, фандинг каждые 8 часов.
Если в одной свече задеты и стоп, и цель — считаем, что сработал стоп.
"""
import bisect
import math
import sqlite3
import time
from collections import Counter, deque
from dataclasses import dataclass, fields
from statistics import median

from .bybit import Bar
from .context import day_context
from .journal import conf_of, conf_stats, edge_of, pump_shape, pump_wild
from .ranges import Range, detect_range

FUNDING_PERIOD = 8 * 3600
HOUR = 3600


@dataclass
class Params:
    zone: float = 0.15        # вход: цена вошла в нижние/верхние 15% коридора
    tp_pos: float = 0.5       # цель в долях высоты от края входа: 0.5 — середина. На живых данных 07–10.11 середина дала +220$ к цели
                              # 0.85 и на ноутбуке, и на сервере; до 0.85 (начало противоположной зоны) доходило 15% сделок
    stop_frac: float = 0.10   # стоп: 10% высоты коридора за краем
    max_hold_h: float = 48    # не дольше двух суток
    range_gone_exit: bool = False   # закрывать позицию, когда коридор при пересчёте исчез. До 11.11 закрывали; автор по YOFC:
                                    # «странно закрывать сделку так, когда ТВХ хорошая». На живых сделках 07–10.11 удержание до
                                    # стопа, цели (середина) или 48 ч дало +132$ на 189 таких сделках против закрытия по рынку
    max_run: float = 0.10     # не входить против хода суток от 10% (шорт после такого роста, лонг после такого падения); 0 — выключено.
                              # Разбор ERA 11.11: на сделках 07–11.11 это 62 входа из 866 со средней −2.8% — −175$ из −461$ книги,
                              # в минусе и шорты (−94$ на 44), и лонги (−81$ на 18), и крипта, и акции
    pressed_long: float = 0.0   # лонг не берём, если эта доля (и больше) последних 6 часов закрылась в нижней трети диапазона суток; 0 — выключено.
                                # Живой бот: PAPER_PRESSED_LONG = 0.5 (18.11, решение автора). То же правило у
                                # скальпов сберегло 845$ за 11–18.11; у ренж-бота прижатые лонги — 334 сделки, −498$ (отчёт 2026-11-18-podrobno)
    pressed_short: float = 0.0  # то же для шорта и верхней трети; выключено: в прогоне 11–18.11 такое правило у ренж-бота отнимало 90$
    need_card_long: bool = False  # лонг берём, только если по монете есть карточка вверх (попутная); живой бот: да (18.11, решение автора).
                                  # Полный перебор 11–18.11: правило в плюсе во всех 512 сочетаниях остальных фильтров на всех четырёх книгах,
                                  # у ренж-бота от +132$ до +860$; выбор фильтров по прошлым дням брал его каждый день (reports/2026-11-18-multibot.md)
    max_stop: float = 0.0     # не входить, если стоп от входа на этой доле цены или дальше (широкий коридор); 0 — выключено.
                              # Живой бот: PAPER_MAX_STOP = 3.5% (18.11, автор). На 1122 сделках 11–18.11 стопы от 3.5% — 294 сделки, −378$ из −529$ книги, в минусе
                              # и до лоя 15.11, и после; шагом 0.1% все десять шагов от 3.5% до 4.5% в минусе
                              # (reports/2026-11-18-otchet.md, дополнения)
    min_bars: int = 72        # коридор не моложе 3 дней
    min_touches: int = 2      # отдельных касаний каждого края
    min_width: float = 0.05   # ширина коридора не меньше 5%
    range_every: int = 4      # симуляция: пересчёт коридора каждые N свечей
    warmup: int = 336         # свечей истории для детектора


@dataclass
class Costs:
    taker: float = 0.00055
    maker: float = 0.0002
    slip: float = 0.0005


@dataclass
class Position:
    symbol: str
    side: int               # 1 лонг, -1 шорт
    entry: float
    entry_ts: float
    notional: float
    stop: float
    tp: float
    deadline: float
    lo: float
    hi: float
    fees: float = 0.0
    funding: float = 0.0    # заплаченный фандинг (отрицательный = получили)
    last_check: float = 0.0
    turnover: float = 0.0   # оборот монеты за сутки на входе — когда наберётся статистика, проверим, играет ли он роль
    risk: float = 0.0       # риск сделки в $ на входе: сумма × расстояние до стопа. Итог в R = pnl / risk — «что если риск одинаковый»
    fund_next: float = 0.0  # ближайшая выплата фандинга по данным биржи (unix-время); 0 — ещё не знаем
    fund_rate: float = 0.0  # последняя ставка, которую биржа показывала к этой выплате
    ctx: str = ""           # снимок признаков на входе (JSON, journal.py): позиционирование, уровни ликвидаций, лента, карточки

    def unrealized(self, price: float) -> float:
        return self.side * (price / self.entry - 1) * self.notional - self.fees - self.funding

    def pos_in_range(self, price: float) -> float:
        return (price - self.lo) / (self.hi - self.lo) if self.hi > self.lo else 0.0


@dataclass
class Trade:
    symbol: str
    side: int
    entry_ts: float
    exit_ts: float
    entry: float
    exit: float
    reason: str           # tp | stop | time | range_gone | end
    notional: float
    pnl: float
    ret: float
    fees: float
    funding: float
    lo: float
    hi: float
    turnover: float = 0.0   # оборот монеты за сутки на входе
    risk: float = 0.0       # риск сделки в $ на входе (0 — неизвестен: старые сделки)
    ctx: str = ""           # снимок признаков на входе, переносится из позиции

    @property
    def hold_h(self) -> float:
        return (self.exit_ts - self.entry_ts) / HOUR


def good_range(r: Range | None, p: Params) -> bool:
    return bool(r) and r.bars >= p.min_bars and min(r.top_touches, r.bot_touches) >= p.min_touches \
        and r.width >= p.min_width


def target(side: int, lo: float, hi: float, tp_pos: float) -> float:
    """Цель от края входа: tp_pos долей высоты коридора (0.85 — начало противоположной зоны, 0.5 — середина)."""
    h = hi - lo
    return lo + tp_pos * h if side > 0 else hi - tp_pos * h


def sized(notional: float, entry: float, stop: float, risk_usd: float = 0.0, max_notional: float = 0.0) -> tuple[float, float]:
    """(сумма позиции, риск в $). risk_usd > 0 — равный риск: сумма = риск / расстояние до стопа, но не больше max_notional
    (короткий стоп иначе раздувает позицию). risk_usd = 0 — фиксированная сумма notional."""
    dist = abs(entry - stop) / entry if entry else 0.0
    if risk_usd > 0 and dist > 0:
        notional = risk_usd / dist
        if max_notional > 0:
            notional = min(notional, max_notional)
    return notional, notional * dist


def open_position(symbol: str, side: int, price: float, ts: float, r: Range, p: Params, c: Costs,
                  notional: float, turnover: float = 0.0, risk_usd: float = 0.0, max_notional: float = 0.0) -> Position:
    entry = price * (1 + c.slip * side)       # покупаем чуть дороже, продаём чуть дешевле
    h = r.hi - r.lo
    stop = r.lo - p.stop_frac * h if side > 0 else r.hi + p.stop_frac * h
    notional, risk = sized(notional, entry, stop, risk_usd, max_notional)
    return Position(symbol, side, entry, ts, notional, stop, target(side, r.lo, r.hi, p.tp_pos), ts + p.max_hold_h * HOUR, r.lo, r.hi,
                    fees=notional * c.taker, last_check=ts, turnover=turnover, risk=risk)


def close_position(pos: Position, price: float, ts: float, reason: str, c: Costs, maker: bool = False) -> Trade:
    px = price if maker else price * (1 - c.slip * pos.side)
    fee = pos.notional * (c.maker if maker else c.taker)
    gross = pos.side * (px / pos.entry - 1) * pos.notional
    fees = pos.fees + fee
    pnl = gross - fees - pos.funding
    return Trade(pos.symbol, pos.side, pos.entry_ts, ts, pos.entry, px, reason, pos.notional, pnl,
                 pnl / pos.notional, fees, pos.funding, pos.lo, pos.hi, turnover=pos.turnover, risk=pos.risk, ctx=pos.ctx)


FUND_SKEW_S = 120.0   # на столько секунд часы компьютера могут расходиться с часами биржи, чтобы выплата фандинга всё равно была учтена


def settle_funding(pos: Position, rate: float, next_ts: float, now: float) -> None:
    """Фандинг по расписанию биржи (11.11, просьба автора: все боты учитывают фандинг и комиссию).
    Биржа показывает в тикере ставку и время ближайшей выплаты; интервал у монет разный — 1, 2, 4 или 8 часов (монетам с
    большим фандингом биржи ставят выплаты чаще). В момент выплаты позиция платит side × ставка × сумма: лонг при
    положительной ставке платит, шорт получает; при отрицательной — наоборот. Ставку берём последнюю, что биржа показывала
    до выплаты (она и становится ставкой выплаты). Выплату учитываем один раз, даже если биржа пару секунд показывает старое
    время. Вызывать до обновления pos.last_check: без времени выплаты в тикере — по старой сетке 00/08/16 UTC."""
    if not next_ts:
        apply_funding(pos, pos.last_check, now, lambda t: rate)
        return
    if pos.fund_next:
        # Выплата состоялась, если её время наступило по нашим часам ИЛИ биржа уже показывает следующую выплату. Второе
        # нужно при отстающих часах компьютера: 22.11.2026 они отставали на 5.8 с (синхронизация времени Windows не
        # работала), Binance переключал время следующей выплаты раньше, чем текущая наступала по местным часам, новое
        # время затирало старое, и выплата терялась — шорт ZKC 18–19.11 заплатил 1.3% вместо 15.8%. Сдвиг времени
        # вдали от самой выплаты (биржа сменила интервал) выплатой не считаем.
        moved_on = next_ts > pos.fund_next + 60 and now >= pos.fund_next - FUND_SKEW_S
        if now >= pos.fund_next or moved_on:
            if pos.fund_next > pos.entry_ts:
                pos.funding += pos.side * pos.fund_rate * pos.notional
            pos.fund_next = 0.0                               # учли; ждём, когда биржа покажет следующую выплату
    if next_ts > now:
        pos.fund_next, pos.fund_rate = next_ts, rate


def apply_funding_history(pos: Position, ts_from: float, ts_to: float, times: list[int], rates: dict[int, float]) -> None:
    """Бэктест: фандинг по фактическим выплатам из истории биржи (times — отсортированные моменты выплат) в (ts_from, ts_to]."""
    i = bisect.bisect_right(times, ts_from)
    while i < len(times) and times[i] <= ts_to:
        pos.funding += pos.side * rates[times[i]] * pos.notional
        i += 1


def apply_funding(pos: Position, ts_from: float, ts_to: float, rate_at) -> None:
    """Начисляет фандинг за моменты выплат в (ts_from, ts_to] по сетке 8 ч (00/08/16 UTC) — запасной вариант, когда биржа
    не дала времени выплаты. Лонг платит при положительной ставке."""
    t = (math.floor(ts_from / FUNDING_PERIOD) + 1) * FUNDING_PERIOD
    while t <= ts_to:
        pos.funding += pos.side * rate_at(t) * pos.notional
        t += FUNDING_PERIOD


def exit_signal(pos: Position, low: float, high: float, ts: float) -> tuple[str, float | None, bool] | None:
    """(причина, цена исполнения или None = по рынку, лимит?) или None. Стоп проверяется раньше цели."""
    if pos.side > 0:
        if low <= pos.stop:
            return "stop", pos.stop, False
        if high >= pos.tp:
            return "tp", pos.tp, True
    else:
        if high >= pos.stop:
            return "stop", pos.stop, False
        if low <= pos.tp:
            return "tp", pos.tp, True
    if ts >= pos.deadline:
        return "time", None, False
    return None


def touched(pos, low: float, high: float) -> tuple[str, float, bool] | None:
    """Свеча с ходом low–high задела уровень позиции: (причина, уровень, лимит?) или None. Нужна потому, что книги смотрят
    последнюю цену снимком раз в несколько секунд, а фитиль между двумя снимками им не виден (18.11, автор). Касание считается срабатыванием — так же, как в
    пересчётах на свечах. Стоп и цель в одной свече — считаем стоп. Цель 0 — цели нет."""
    if not low or not high or low <= 0 or high < low:
        return None
    if pos.side > 0:
        if low <= pos.stop:
            return "stop", pos.stop, False
        if pos.tp and high >= pos.tp:
            return "tp", pos.tp, True
    else:
        if high >= pos.stop:
            return "stop", pos.stop, False
        if pos.tp and low <= pos.tp:
            return "tp", pos.tp, True
    return None


# ---------- симуляция на свечах ----------

def simulate_symbol(symbol: str, bars: list[Bar], funding: dict[int, float] | None = None, p: Params | None = None,
                    c: Costs | None = None, notional: float = 100.0) -> list[Trade]:
    """Проход по часовым свечам без заглядывания вперёд: коридор считается по свечам до текущей включительно,
    вход — по закрытию, выходы — по максимуму/минимуму следующих свечей."""
    p, c = p or Params(), c or Costs()
    rates = funding or {}
    fund_times = sorted(rates)
    trades: list[Trade] = []
    pos: Position | None = None
    rng: Range | None = None
    prev_zone: str | None = None
    for i in range(p.warmup, len(bars)):
        bar = bars[i]
        ts = bar.ts + HOUR   # момент закрытия свечи
        if pos:
            apply_funding_history(pos, bar.ts, ts, fund_times, rates)   # фактические выплаты: у монет разные интервалы
            sig = exit_signal(pos, bar.l, bar.h, ts)
            if sig:
                reason, px, maker = sig
                trades.append(close_position(pos, bar.c if px is None else px, ts, reason, c, maker))
                pos = None
        if (i - p.warmup) % p.range_every == 0:
            rng = detect_range(bars[i - p.warmup + 1: i + 1])
            if pos and rng is None and p.range_gone_exit:
                trades.append(close_position(pos, bar.c, ts, "range_gone", c))
                pos = None
        if pos:
            continue
        if good_range(rng, p):
            zone = rng.zone(bar.c, p.zone)
            if prev_zone == "middle" and zone in ("bottom", "top"):
                pos = open_position(symbol, 1 if zone == "bottom" else -1, bar.c, ts, rng, p, c, notional)
            prev_zone = zone
        else:
            prev_zone = None
    if pos:
        trades.append(close_position(pos, bars[-1].c, bars[-1].ts + HOUR, "end", c))
    return trades


def summarize(trades: list[Trade]) -> dict:
    if not trades:
        return {"n": 0}
    ts = sorted(trades, key=lambda t: t.exit_ts)
    pnls = [t.pnl for t in ts]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    cum = peak = dd = 0.0
    for x in pnls:
        cum += x
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    events = sorted([(t.entry_ts, 1) for t in ts] + [(t.exit_ts, -1) for t in ts])
    conc = cur = 0
    for _, d in events:
        cur += d
        conc = max(conc, cur)
    t0, t1 = min(t.entry_ts for t in ts), max(t.exit_ts for t in ts)
    mid = (t0 + t1) / 2
    halves = []
    for part in ([t for t in ts if t.exit_ts <= mid], [t for t in ts if t.exit_ts > mid]):
        halves.append({"n": len(part), "pnl": sum(t.pnl for t in part),
                       "win_rate": sum(t.pnl > 0 for t in part) / len(part) if part else 0.0})
    sides = {}
    for name, side in (("long", 1), ("short", -1)):
        part = [t for t in ts if t.side == side]
        sides[name] = {"n": len(part), "pnl": sum(t.pnl for t in part),
                       "win_rate": sum(t.pnl > 0 for t in part) / len(part) if part else 0.0}
    rs = [t.pnl / t.risk for t in ts if getattr(t, "risk", 0) > 0]   # результат в единицах риска (R); у старых сделок риск мог быть неизвестен
    return {
        "n": len(ts), "win_rate": len(wins) / len(ts), "avg_ret": sum(t.ret for t in ts) / len(ts),
        "med_ret": median(t.ret for t in ts), "total": sum(pnls),
        "n_r": len(rs), "total_r": sum(rs), "avg_r": sum(rs) / len(rs) if rs else 0.0,
        "pf": (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else float("inf"),
        "max_dd": dd, "avg_hold_h": sum(t.hold_h for t in ts) / len(ts), "max_conc": conc,
        "fees": sum(t.fees for t in ts), "funding": sum(t.funding for t in ts),
        "reasons": dict(Counter(t.reason for t in ts)), "sides": sides, "halves": halves, "t0": t0, "t1": t1,
    }


# ---------- живой бумажный режим ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_positions (symbol TEXT PRIMARY KEY, side INTEGER, entry REAL, entry_ts REAL,
  notional REAL, stop REAL, tp REAL, deadline REAL, lo REAL, hi REAL, fees REAL, funding REAL, last_check REAL, turnover REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS paper_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side INTEGER,
  entry_ts REAL, exit_ts REAL, entry REAL, exit REAL, reason TEXT, notional REAL, pnl REAL, ret REAL, fees REAL,
  funding REAL, lo REAL, hi REAL, turnover REAL DEFAULT 0);
"""
TRADE_FIELDS = [f.name for f in fields(Trade)]
FUND_COLUMNS = {"fund_next": "REAL DEFAULT 0", "fund_rate": "REAL DEFAULT 0"}   # расписание фандинга у открытых позиций
POS_FIELDS = [f.name for f in fields(Position)]


def ensure_columns(db: sqlite3.Connection, table: str, cols: dict[str, str]) -> None:
    """База со старой схемы: добавить недостающие колонки (например turnover)."""
    have = {c[1] for c in db.execute(f"PRAGMA table_info({table})")}
    for name, decl in cols.items():
        if name not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    db.commit()


THIN_REPEAT_S = 2 * 3600   # пропуск по порогу оборота: тот же сигнал (монета и сторона) пишем в журнал не чаще


class PaperTrader:
    """Торгует бумажно по тикам сканера. Позиции и сделки живут в market.db, переживают перезапуск."""

    def __init__(self, db: sqlite3.Connection, p: Params | None = None, c: Costs | None = None,
                 notional: float = 100.0, max_positions: int = 0, log=print, notify=None,
                 risk_usd: float = 0.0, max_notional: float = 0.0, journal=None, min_turnover: float = 0.0):
        """risk_usd > 0 — равный риск на сделку: сумма позиции = риск / расстояние до стопа (не больше max_notional);
        0 — фиксированная сумма notional. Риск в $ пишется в каждую сделку, итог в R считается в любом режиме.
        min_turnover — порог оборота монеты за сутки для новых входов: сигнал на монете тоньше не берём, но пишем в журнал
        пропусков (12.11: раньше такие монеты отсекал сканер, и проверить порог потом было нечем)."""
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table in ("paper_positions", "paper_trades"):
            ensure_columns(db, table, {"turnover": "REAL DEFAULT 0", "risk": "REAL DEFAULT 0", "ctx": "TEXT DEFAULT ''"})
        ensure_columns(db, "paper_positions", FUND_COLUMNS)
        self.journal = journal                      # снимок признаков в каждую сделку и пропуск (journal.Journal) или None
        self.p, self.c = p or Params(), c or Costs()
        self.notional, self.max_positions = notional, max_positions
        self.risk_usd, self.max_notional = risk_usd, max_notional
        self.min_turnover = min_turnover
        self._thin_logged: dict[tuple, float] = {}  # (монета, сторона) → когда записали пропуск по порогу оборота
        self.log, self.notify = log, notify
        # риск старых сделок восстанавливаем из коридора: стоп стоял на stop_frac высоты за краем
        db.execute("UPDATE paper_trades SET risk = notional * abs(entry - CASE WHEN side > 0 THEN lo - ? * (hi - lo) ELSE hi + ? * (hi - lo) END) / entry "
                   "WHERE (risk IS NULL OR risk = 0) AND hi > lo AND entry > 0", (self.p.stop_frac, self.p.stop_frac))
        db.commit()
        self.positions: dict[str, Position] = {
            r["symbol"]: Position(**{k: r[k] for k in POS_FIELDS}) for r in db.execute("SELECT * FROM paper_positions")}
        for pos in self.positions.values():
            if not pos.risk and pos.entry:
                pos.risk = pos.notional * abs(pos.entry - pos.stop) / pos.entry
        self._retargeted: set[str] = set()         # позиции, у которых цель переставлена при этом старте (см. on_tick)
        self._gone: set[str] = set()               # позиции, чей коридор исчез (уже написали в лог, что держим)
        self._retarget()
        # итог считаем по ВСЕМ сделкам: раньше в памяти держали последние 300, и «итог» на дашборде молча терял старые
        # (11.11: показывал −87$ при настоящих −569$ на 819 сделках)
        rows = db.execute("SELECT * FROM paper_trades ORDER BY id").fetchall()
        self.trades: deque[Trade] = deque(Trade(**{k: r[k] for k in TRADE_FIELDS}) for r in rows)
        self.prev_zone: dict[str, str | None] = {}
        self.candidates: dict[str, float] = {}     # монеты с годным коридором → когда видели последний раз
        self.stats = {"transitions": 0, "opened": 0, "skipped_limit": 0, "skipped_run": 0, "skipped_turnover": 0, "skipped_wide": 0, "skipped_pressed": 0, "skipped_nocard": 0}   # чтобы на дашборде было видно, почему сделок нет

    def on_tick(self, st, now: float) -> None:
        sym, price, r = st.symbol, st.last.last, st.range
        if not price:
            return
        pos = self.positions.get(sym)
        if pos:
            settle_funding(pos, st.last.funding, getattr(st.last, "next_funding", 0.0), now)
            pos.last_check = now
            sig = exit_signal(pos, price, price, now)
            moved = sym in self._retargeted
            self._retargeted.discard(sym)
            if sig:
                reason, px, maker = sig
                if reason == "tp" and moved:
                    maker = False      # цель переставили при старте, а цена уже за ней: это лимитка «в рынок» — исполнение по текущей цене
                # стоп и выход по времени исполняются по текущей цене (стоп-уровень мог быть проскочен)
                self._close(pos, px if maker else price, now, reason, maker)
            elif r is None and st.range_ts > pos.entry_ts and self.p.range_gone_exit:
                self._close(pos, price, now, "range_gone", False)
            else:
                if r is None and st.range_ts > pos.entry_ts and sym not in self._gone:   # коридор исчез — держим по своим уровням
                    self._gone.add(sym)
                    self.log(f"{_hms(now)} 📄 {sym}: коридор при пересчёте исчез — позиция живёт дальше по своим уровням "
                             f"(стоп {pos.stop:.6g}, цель {pos.tp:.6g}, не дольше чем до {time.strftime('%d.%m %H:%M', time.localtime(pos.deadline))})")
                self._save(pos)
            return
        if not good_range(r, self.p):
            self.prev_zone[sym] = None
            self.candidates.pop(sym, None)
            return
        turnover = getattr(st.last, "turnover24h", 0.0) or 0.0
        thin = bool(self.min_turnover) and turnover < self.min_turnover
        if thin:
            self.candidates.pop(sym, None)             # в «годные коридоры» и в счётчик переходов тонкие монеты не идут, как и раньше
        else:
            self.candidates[sym] = now
        zone = r.zone(price, self.p.zone)
        prev = self.prev_zone.get(sym)
        self.prev_zone[sym] = zone
        if prev == "middle" and zone in ("bottom", "top"):
            side = 1 if zone == "bottom" else -1
            book = {"turnover": turnover, "lo": r.lo, "hi": r.hi}   # в журнал: по этим полям потом восстановим стоп и цель пропущенной сделки
            if self.direction is not None and self.direction.blocked(side):   # сторона выключена кнопкой на дашборде (15.11)
                logged = self.__dict__.setdefault("_off_logged", {})
                if now - logged.get((sym, side), 0.0) >= THIN_REPEAT_S:      # цена дрожит на границе зоны: один сигнал — одна запись
                    logged[(sym, side)] = now
                    self.stats["skipped_manual"] = self.stats.get("skipped_manual", 0) + 1
                    if self.journal:
                        self.journal.skip("range", sym, side, price, now, "manual", extra=book)
                return
            if thin:                                   # порог оборота: не входим, сигнал записываем
                # Позиции на тонкой монете нет, и цена на границе зоны даёт «вход в зону» снова и снова (12.11: за три минуты
                # 15 записей на 10 монет). Настоящая сделка заняла бы монету на часы, поэтому один сигнал — одна запись за 2 часа.
                if now - self._thin_logged.get((sym, side), 0.0) >= THIN_REPEAT_S:
                    self._thin_logged[(sym, side)] = now
                    self.stats["skipped_turnover"] += 1
                    if self.journal:
                        self.journal.skip("range", sym, side, price, now, "turnover", extra=book)
                return
            self.stats["transitions"] += 1
            if self.max_positions and len(self.positions) >= self.max_positions:   # 0 — без лимита
                self.stats["skipped_limit"] += 1
                return
            pressed = self.p.pressed_long if side > 0 else self.p.pressed_short
            ctx = day_context(getattr(st, "bars", None), price, side, now) if self.p.max_run or pressed else None
            if ctx and self.p.max_run and ctx.run >= self.p.max_run:      # цена пришла к краю сильным ходом — такой коридор чаще ломают, чем отбивают
                self.stats["skipped_run"] += 1
                if self.journal:
                    self.journal.skip("range", sym, side, price, now, "run", extra=book)
                self.log(f"{_hms(now)} 📄 {sym}: {'лонг' if side > 0 else 'шорт'} от края коридора пропущен — за сутки цена прошла "
                         f"{ctx.run * 100:.0f}% против входа (порог {self.p.max_run * 100:g}%)")
                return
            if pressed and ctx and ctx.hold >= pressed:   # цена часами сидит у края суток со стороны входа: край чаще ломают, чем отбивают (18.11)
                self.stats["skipped_pressed"] = self.stats.get("skipped_pressed", 0) + 1
                logged = self.__dict__.setdefault("_pressed_logged", {})
                if now - logged.get((sym, side), 0.0) >= THIN_REPEAT_S:      # позиции нет, цена дрожит на границе зоны: одна запись за 2 часа
                    logged[(sym, side)] = now
                    if self.journal:
                        self.journal.skip("range", sym, side, price, now, "pressed", extra=book)
                    self.log(f"{_hms(now)} 📄 {sym}: {'лонг' if side > 0 else 'шорт'} от края коридора пропущен — цена прижата к "
                             f"{'лою' if side > 0 else 'хаю'} суток ({ctx.hours} из 6 последних часов у края)")
                return
            cards_of = getattr(self.journal, "cards", None) if side > 0 and self.p.need_card_long else None
            if cards_of is not None and not any(b == side for _, b, _ in cards_of(sym)):   # лонг без попутной карточки по монете (18.11)
                self.stats["skipped_nocard"] = self.stats.get("skipped_nocard", 0) + 1
                logged = self.__dict__.setdefault("_nocard_logged", {})
                if now - logged.get((sym, side), 0.0) >= THIN_REPEAT_S:      # позиции нет, цена дрожит на границе зоны: одна запись за 2 часа
                    logged[(sym, side)] = now
                    if self.journal:
                        self.journal.skip("range", sym, side, price, now, "nocard", extra=book)
                    self.log(f"{_hms(now)} 📄 {sym}: лонг от края коридора пропущен — по монете нет карточки вверх")
                return
            if self.p.max_stop:                        # широкий коридор: стоп слишком далеко от входа (18.11) — не входим, сигнал записываем
                probe = open_position(sym, side, price, now, r, self.p, self.c, self.notional)
                dist = abs(probe.entry - probe.stop) / probe.entry if probe.entry else 0.0
                if dist >= self.p.max_stop:
                    self.stats["skipped_wide"] = self.stats.get("skipped_wide", 0) + 1
                    logged = self.__dict__.setdefault("_wide_logged", {})
                    if now - logged.get((sym, side), 0.0) >= THIN_REPEAT_S:   # позиции нет, цена дрожит на границе зоны: одна запись за 2 часа
                        logged[(sym, side)] = now
                        if self.journal:
                            self.journal.skip("range", sym, side, price, now, "wide", extra={**book, "stop_dist": round(dist, 4)})
                        self.log(f"{_hms(now)} 📄 {sym}: {'лонг' if side > 0 else 'шорт'} от края коридора пропущен — стоп в "
                                 f"{dist * 100:.1f}% от входа (предел {self.p.max_stop * 100:g}%)")
                    return
            self.stats["opened"] += 1
            self._open(sym, side, price, now, r, turnover)

    def _retarget(self) -> None:
        """Цель открытых позиций — по текущему tp_pos от коридора входа: сменили параметр — открытые подтягиваются при старте
        (просьба автора 08.11)."""
        for pos in self.positions.values():
            if pos.hi <= pos.lo:
                continue
            tp = target(pos.side, pos.lo, pos.hi, self.p.tp_pos)
            if abs(tp - pos.tp) > 1e-12:
                self.log(f"📄 {pos.symbol}: цель {pos.tp:.6g} → {tp:.6g} (цель {self.p.tp_pos:g} высоты коридора)")
                pos.tp = tp
                self._retargeted.add(pos.symbol)
                self._save(pos)
        self.db.commit()

    def _open(self, sym: str, side: int, price: float, now: float, r: Range, turnover: float = 0.0) -> None:
        pos = open_position(sym, side, price, now, r, self.p, self.c, self.notional, turnover=turnover,
                            risk_usd=self.risk_usd, max_notional=self.max_notional)
        if self.journal:
            pos.ctx = self.journal.snapshot(sym, side, price, now)
        self.positions[sym] = pos
        self._save(pos)
        msg = (f"{'LONG' if side > 0 else 'SHORT'} {sym} @ {pos.entry:.6g} · стоп {pos.stop:.6g} · цель {pos.tp:.6g} · "
               f"коридор {r.lo:.6g}–{r.hi:.6g} ({r.bars / 24:.0f} дн, касаний {r.top_touches}/{r.bot_touches})")
        self.log(f"{_hms(now)} 📄 {msg}")
        if self.notify:
            self.notify(f"📄 бумага: {msg}")

    def close_delisted(self, symbol: str, price: float, now: float) -> None:
        """Контракт делистнут (пропал из тикеров): закрыть по последней известной цене."""
        pos = self.positions.get(symbol)
        if pos:
            self._close(pos, price, now, "delisted", False)

    def on_wick(self, symbol: str, low: float, high: float, ts: float) -> str | None:
        """Минутная свеча биржи задела стоп или цель, а снимки цены этого не увидели (см. touched) — выход по уровню, как
        исполнился бы настоящий ордер. Возвращает причину выхода или None."""
        pos = self.positions.get(symbol)
        hit = touched(pos, low, high) if pos else None
        if hit is None:
            return None
        reason, level, maker = hit
        self.log(f"{_hms(ts)} 🕯 {symbol}: свеча {low:.6g}–{high:.6g} задела {'цель' if reason == 'tp' else 'стоп'} {level:.6g} между снимками цены — "
                 f"закрываю по уровню")
        self._close(pos, level, ts, reason, maker)
        return reason

    def _close(self, pos: Position, price: float, now: float, reason: str, maker: bool) -> None:
        t = close_position(pos, price, now, reason, self.c, maker)
        self.trades.append(t)
        self.db.execute(f"INSERT INTO paper_trades({','.join(TRADE_FIELDS)}) VALUES ({','.join('?' * len(TRADE_FIELDS))})",
                        [getattr(t, k) for k in TRADE_FIELDS])
        self.db.execute("DELETE FROM paper_positions WHERE symbol=?", (pos.symbol,))
        self.db.commit()
        del self.positions[pos.symbol]
        self._gone.discard(pos.symbol)
        msg = (f"закрыт {'LONG' if t.side > 0 else 'SHORT'} {t.symbol} {t.entry:.6g} → {t.exit:.6g} ({reason}): "
               f"{t.pnl:+.2f}$ ({t.ret * 100:+.2f}%), {t.hold_h:.1f} ч")
        self.log(f"{_hms(now)} 📄 {msg}")
        if self.notify:
            self.notify(f"📄 бумага: {msg}")

    def _save(self, pos: Position) -> None:
        self.db.execute(f"INSERT OR REPLACE INTO paper_positions({','.join(POS_FIELDS)}) VALUES ({','.join('?' * len(POS_FIELDS))})",
                        [getattr(pos, k) for k in POS_FIELDS])
        self.db.commit()

    def summary(self, prices: dict[str, float]) -> dict:
        open_rows = []
        net = net_r = 0.0
        for pos in self.positions.values():
            price = prices.get(pos.symbol, pos.entry)
            left = pos.unrealized(price) - exit_cost(pos.notional, self.c)
            net += left
            net_r += left / pos.risk if pos.risk else 0.0
            open_rows.append({"symbol": pos.symbol, "side": "long" if pos.side > 0 else "short", "entry": pos.entry,
                              "price": price, "pnl": pos.unrealized(price), "ret": pos.unrealized(price) / pos.notional,
                              "pos": pos.pos_in_range(price), "stop": pos.stop, "tp": pos.tp, "notional": pos.notional,
                              "r": pos.unrealized(price) / pos.risk if pos.risk else None,
                              "hold_h": (pos.last_check - pos.entry_ts) / HOUR, "turnover": pos.turnover, "conf": conf_of(pos.ctx)})
        s = summarize(list(self.trades))
        import time
        fresh = time.time() - 1200
        return {"open": open_rows, "closed": trade_rows(self.trades, 20), "stats": s, "notional": self.notional, "risk_usd": self.risk_usd,
                "unrealized": sum(r["pnl"] for r in open_rows), "unrealized_r": sum(r["r"] or 0.0 for r in open_rows),
                "unrealized_net": net, "unrealized_net_r": net_r, "max_positions": self.max_positions,
                "candidates": sum(1 for ts in self.candidates.values() if ts >= fresh), "tp_pos": self.p.tp_pos, "max_stop": self.p.max_stop, "pressed_long": self.p.pressed_long, "max_run": self.p.max_run, "need_card_long": self.p.need_card_long,
                "by_conf": conf_stats(self.trades), **self.stats}

    def closed_rows(self, limit: int | None = None) -> list[dict]:
        return trade_rows(self.trades, limit)


def trade_row(t) -> dict:
    """Закрытая сделка любой книги — строка для таблицы дашборда (у книг по карточкам есть ещё сетап и балл)."""
    row = {"symbol": t.symbol, "side": "long" if t.side > 0 else "short", "entry": t.entry, "exit": t.exit,
           "ret": t.ret, "pnl": t.pnl, "reason": t.reason, "hold_h": t.hold_h, "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
           "turnover": t.turnover, "notional": t.notional, "r": t.pnl / t.risk if t.risk else None,
           "conf": conf_of(getattr(t, "ctx", ""))}
    if hasattr(t, "setup"):
        row["setup"], row["score"] = t.setup, t.score
    shape = pump_shape(getattr(t, "ctx", ""))
    if shape:                                     # только у книги разгона: форма разгона на входе
        row["shape"] = shape
        row["wild"] = pump_wild(getattr(t, "ctx", ""))
    edge = edge_of(getattr(t, "ctx", ""))
    if edge:                                      # только у ренж-скальпа: форма входа (монета, подход, снятие)
        row["edge"] = edge
    return row


def trade_rows(trades, limit: int | None = None) -> list[dict]:
    """Сделки книги для таблицы: новые сверху; limit=None — все (вкладка «закрыто» на дашборде, 11.11:
    раньше в сводке были только последние 20–40, и автор видел не всю историю)."""
    ts = list(trades)
    if limit:
        ts = ts[-limit:]
    return [trade_row(t) for t in reversed(ts)]


def exit_cost(notional: float, c: Costs) -> float:
    """Во что обойдётся закрыть позицию по рынку прямо сейчас: комиссия тейкера и проскальзывание.
    Нужна для строки «вместе с открытыми»: нереализованный результат без этих издержек приукрашивает итог книги."""
    return notional * (c.taker + c.slip)


def _hms(ts: float) -> str:
    import time
    return time.strftime("%H:%M:%S", time.localtime(ts))


PaperTrader.direction = None   # ручной переключатель сторон (direction.DirectionSwitch): его задаёт сканер; None — выключателя нет
