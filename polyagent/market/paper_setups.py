"""Бумажный бот по сетапам: торгует те карточки, что уходят в Telegram (балл от порога, уклон есть).

Отдельная книга от ренж-бота — свои таблицы, своя статистика, в том числе по видам сетапов.
Вход: по рынку в момент алерта, в сторону уклона, одна позиция на монету.
Стоп: структурный — за хай/лой последних часов с запасом (стоп «за хай», а не процент), в пределах 1–4 ATR;
запасные режимы — в ATR или в процентах.
Цель (11.11): лимит на tp_atr × ATR часовика от входа. До этого цели не было, и каждая третья сделка, побывав в плюсе
на 3% и больше, наполовину случаев закрывалась в минус (PROM 09.11: шорт видел +22%, закрыт −2.95%).
«Замок прибыли»: после хода в плюс на lock_atr ATR стоп держит долю lock_keep лучшего хода — прибыльная сделка не уходит в убыток.
Переворот: обратная карточка с баллом от порога закрывает позицию (reverse) и открывает противоположную;
второй переворот по монете раньше чем через flip_cooldown_h — только закрытие, чтобы не дёргаться на шуме.
Пауза: после sym_stops_max стопов по монете за sym_block_h часов новые входы по ней пропускаются (INIT 09–10.11: 12 сделок
против роста, четверть убытка книги).
Размер: фиксированная сумма или равный риск (risk_usd: сумма = риск / расстояние до стопа).
Учёт как у ренж-бота: комиссии, проскальзывание, фандинг.
"""
import sqlite3
from collections import deque
from dataclasses import asdict, dataclass, fields

from .context import day_context, move4
from .journal import conf_of, conf_stats
from .paper import HOUR, Costs, Position, Trade, _hms, settle_funding, close_position, summarize, ensure_columns, sized, exit_cost, trade_rows, touched


@dataclass
class SetupParams:
    hold_h: float = 48.0       # держим не дольше двух суток (путевая оценка: цели добираются и на вторые сутки)
    stop: float = 0.05         # стоп в долях от входа — используется, только если stop_atr = 0 или ATR неизвестен
    stop_atr: float = 2.0      # стоп = столько ATR(14, часовые): риск в волатильности монеты, а не в фиксированном проценте
    tp: float = 0.0            # цель в долях от входа — запасной вариант, когда tp_atr = 0 или ATR неизвестен; 0 = без цели
    max_positions: int = 0     # одновременных позиций; 0 — без лимита
    min_score: float = 7.0     # как порог Telegram (SETUP_TG_MIN_SCORE)
    reverse: bool = True       # обратная карточка с баллом от порога: закрыть позицию и перевернуться
    flip_cooldown_h: float = 2.0   # повторный переворот по монете раньше — только закрытие, новой позиции нет
    stop_mode: str = "structure"   # structure: стоп за хай/лой последних struct_h часов; atr: stop_atr × ATR; pct: stop
    struct_h: int = 24             # за сколько часов брать экстремум для структурного стопа
    struct_buffer: float = 0.003   # запас за уровнем, доля цены
    stop_min_atr: float = 1.0      # структурный стоп не ближе стольких ATR (иначе выбьет шумом)
    stop_max_atr: float = 4.0      # и не дальше стольких ATR (иначе риск несоразмерный)
    tp_atr: float = 1.5            # цель = столько ATR(14, часовые) от входа, лимит; 0 = без цели (тогда работает tp, если задан)
    lock_atr: float = 1.0          # «замок прибыли» включается после хода в плюс на столько ATR; 0 = выключен
    lock_keep: float = 0.3         # ...и держит эту долю лучшего хода
    sym_stops_max: int = 2         # после стольких стопов по монете за sym_block_h часов новые входы по ней пропускаем; 0 = выключено
    sym_block_h: float = 24.0
    risk_usd: float = 0.0          # равный риск на сделку в $: сумма позиции = риск / расстояние до стопа; 0 = фиксированная сумма
    max_notional: float = 1000.0   # потолок суммы позиции при равном риске (короткий стоп иначе раздувает позицию)
    need_card_long: bool = False   # карточку вверх берём, только если по монете есть ещё одна карточка вверх; живой бот: да (18.11, решение автора)
    reentry_h: float = 0.0         # пауза по монете после любого выхода, часов: новую карточку раньше не берём; 0 — выключено. Живой бот: 1 ч
                                   # (18.11): 77 таких
                                   # входов 11–18.11 дали −105$, и при удержании до стопа/цели тоже минус (−156$); входы через 1–3 ч — ноль
    max_run_sides: int = 0         # к каким сторонам относится max_run: 0 — обе, 1 — только лонги, −1 — только шорты. Живой бот: −1 (18.11):
                                   # пропущенные по правилу лонги 11–18.11 дали бы +86$ на 79 сигналах, шорты — около нуля
    pressed_long: float = 0.0      # лонг не берём, если эта доля (и больше) последних 6 часов закрылась в нижней трети диапазона суток;
                                   # 0 — выключено. Живой бот: 0.5 (18.11, решение автора): прижатые лонги 11–18.11 — 223 сделки, −178$
    pressed_short: float = 0.0     # то же для шорта и верхней трети; выключено (у автора решение только про лонги; шорты — кандидат)
    max_chase: float = 0.0         # вход вдогонку: карточку не берём, если за 4 часа цена уже прошла столько в сторону входа; 0 — выключено.
                                   # Живой бот: 0.05 (18.11):
                                   # 139 сделок, −191$, из них −112$ — одна монета BULLA
    max_run: float = 0.10          # карточку против хода суток от 10% не берём (шорт после такого роста, лонг после падения); 0 — выключено.
                                   # Разбор ERA 11.11: на сделках 07–11.11 это 49 входов из 328, −73$ при итоге книги −57$
                                   # (из них −59$ — восемь входов в INIT, так что довод слабее, чем у ренж-бота)


@dataclass
class SetupPosition(Position):
    setup: str = ""
    score: float = 0.0
    atr: float = 0.0     # ATR(14, часовые) на входе — в нём считаются цель и замок прибыли; 0 — неизвестен (позиции до 11.11)
    best: float = 0.0    # лучшая цена с момента входа (для замка прибыли)


@dataclass
class SetupTrade(Trade):
    setup: str = ""
    score: float = 0.0


SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_setup_positions (symbol TEXT PRIMARY KEY, side INTEGER, entry REAL, entry_ts REAL,
  notional REAL, stop REAL, tp REAL, deadline REAL, lo REAL, hi REAL, fees REAL, funding REAL, last_check REAL,
  setup TEXT, score REAL);
CREATE TABLE IF NOT EXISTS paper_setup_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side INTEGER,
  entry_ts REAL, exit_ts REAL, entry REAL, exit REAL, reason TEXT, notional REAL, pnl REAL, ret REAL, fees REAL,
  funding REAL, lo REAL, hi REAL, setup TEXT, score REAL);
CREATE TABLE IF NOT EXISTS paper_setup_flips (symbol TEXT PRIMARY KEY, ts REAL);
CREATE TABLE IF NOT EXISTS paper_setup_meta (key TEXT PRIMARY KEY, value TEXT);
"""
POS_FIELDS = [f.name for f in fields(SetupPosition)]
TRADE_FIELDS = [f.name for f in fields(SetupTrade)]
POS_EXTRA = {"turnover": "REAL DEFAULT 0", "risk": "REAL DEFAULT 0", "atr": "REAL DEFAULT 0", "best": "REAL DEFAULT 0",
             "fund_next": "REAL DEFAULT 0", "fund_rate": "REAL DEFAULT 0", "ctx": "TEXT DEFAULT ''"}
TRADE_EXTRA = {"turnover": "REAL DEFAULT 0", "risk": "REAL DEFAULT 0", "ctx": "TEXT DEFAULT ''"}


def exit_reason(pos: SetupPosition, price: float, ts: float) -> str | None:
    """Стоп раньше цели, цель только если задана, потом время."""
    if pos.side > 0:
        if price <= pos.stop:
            return "stop"
        if pos.tp and price >= pos.tp:
            return "tp"
    else:
        if price >= pos.stop:
            return "stop"
        if pos.tp and price <= pos.tp:
            return "tp"
    if ts >= pos.deadline:
        return "time"
    return None


def lock_level(pos: SetupPosition, p: SetupParams) -> float | None:
    """Уровень «замка прибыли»: после хода в плюс на lock_atr ATR сделка закрывается, если цена отдаёт назад больше
    (1 − lock_keep) лучшего хода. None — замок ещё не включился (или выключен, или ATR позиции неизвестен)."""
    if not (p.lock_atr > 0 and pos.atr > 0 and pos.best > 0):
        return None
    move = (pos.best - pos.entry) * pos.side
    if move < p.lock_atr * pos.atr:
        return None
    return pos.entry + pos.side * p.lock_keep * move


def stop_distance(side: int, entry: float, atr: float | None, bars, p: SetupParams) -> tuple[float, str]:
    """Расстояние до стопа и как его выбрали.

    structure: для шорта — за максимумом последних struct_h часов (снятый хай), для лонга — за минимумом, с запасом
    struct_buffer; расстояние держим в пределах [stop_min_atr; stop_max_atr] ATR, если ATR известен. Если экстремум
    по ту сторону входа (вошли выше всех хаёв) или баров нет — запасной вариант: ATR, а без ATR — процент."""
    by_atr = (p.stop_atr * atr, "atr") if (p.stop_atr and atr) else (entry * p.stop, "pct")
    if p.stop_mode != "structure" or not bars:
        return by_atr
    recent = list(bars)[-(p.struct_h + 1):]                     # вместе с текущим, ещё не закрытым баром: закол может быть в нём
    try:
        level = max(b.h for b in recent) if side < 0 else min(b.l for b in recent)
    except (AttributeError, TypeError, ValueError):
        return by_atr
    dist = (level * (1 + p.struct_buffer) - entry) if side < 0 else (entry - level * (1 - p.struct_buffer))
    if dist <= 0:
        return by_atr
    how = "за хай" if side < 0 else "за лой"
    if atr:
        lo, hi = p.stop_min_atr * atr, p.stop_max_atr * atr
        if dist < lo:
            dist, how = lo, f"{how}, но не ближе {p.stop_min_atr:g} ATR"
        elif dist > hi:
            dist, how = hi, f"{how}, но не дальше {p.stop_max_atr:g} ATR"
    return dist, how


class PaperSetups:
    """Позиции и сделки в market.db (paper_setup_*), переживают перезапуск."""

    def __init__(self, db: sqlite3.Connection, p: SetupParams | None = None, c: Costs | None = None,
                 notional: float = 100.0, log=print, notify=None, reset: str = "", journal=None):
        """reset — метка (PAPER_SETUP_RESET): если она новая для этой базы, сделки, позиции и перевороты стираются один раз —
        «собираем заново» после смены логики (08.11: перевороты, кулдауны, инерция направления)."""
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        ensure_columns(db, "paper_setup_positions", POS_EXTRA)
        ensure_columns(db, "paper_setup_trades", TRADE_EXTRA)
        if reset:
            cur = db.execute("SELECT value FROM paper_setup_meta WHERE key='reset'").fetchone()
            if (cur[0] if cur else None) != reset:
                n_t = db.execute("SELECT COUNT(*) FROM paper_setup_trades").fetchone()[0]
                n_p = db.execute("SELECT COUNT(*) FROM paper_setup_positions").fetchone()[0]
                for t in ("paper_setup_trades", "paper_setup_positions", "paper_setup_flips"):
                    db.execute(f"DELETE FROM {t}")
                db.execute("INSERT OR REPLACE INTO paper_setup_meta(key, value) VALUES ('reset', ?)", (reset,))
                db.commit()
                log(f"🧾 бумага по сетапам очищена (PAPER_SETUP_RESET={reset}): сделок {n_t}, позиций {n_p} — собираем заново")
        self.p, self.c = p or SetupParams(), c or Costs()
        self.notional = notional
        self.log, self.notify = log, notify
        self.journal = journal                      # снимок признаков в каждую сделку и пропуск (journal.Journal) или None
        self.positions: dict[str, SetupPosition] = {
            r["symbol"]: SetupPosition(**{k: r[k] for k in POS_FIELDS})
            for r in db.execute("SELECT * FROM paper_setup_positions")}
        for pos in self.positions.values():                       # позиции со старой схемы: риск считаем по стопу
            if not pos.risk and pos.entry:
                pos.risk = pos.notional * abs(pos.entry - pos.stop) / pos.entry
        # итог и статистика — по всем сделкам книги (раньше в памяти держались последние 500)
        rows = db.execute("SELECT * FROM paper_setup_trades ORDER BY id").fetchall()
        self.trades: deque[SetupTrade] = deque(SetupTrade(**{k: r[k] for k in TRADE_FIELDS}) for r in rows)
        self.flip_ts: dict[str, float] = {r["symbol"]: r["ts"] for r in db.execute("SELECT symbol, ts FROM paper_setup_flips")}
        self.last_exit: dict[str, float] = {}       # монета → время последнего выхода (для паузы reentry_h)
        for t in self.trades:
            self.last_exit[t.symbol] = max(self.last_exit.get(t.symbol, 0.0), t.exit_ts)

    # ---------- вход по алерту ----------
    def _paused(self, symbol: str, now: float) -> int:
        """Число стопов по монете за последние sym_block_h часов, если их уже sym_stops_max и больше; иначе 0."""
        if not self.p.sym_stops_max:
            return 0
        since = now - self.p.sym_block_h * HOUR
        n = sum(1 for t in self.trades if t.symbol == symbol and t.reason == "stop" and t.exit_ts >= since)
        return n if n >= self.p.sym_stops_max else 0

    def on_setup(self, symbol: str, name: str, bias: int, score: float, price: float, now: float,
                 atr: float | None = None, bars=None, turnover: float = 0.0) -> SetupPosition | None:
        """Карточка ушла в Telegram → входим в сторону уклона. Если уже в позиции против уклона — переворот.
        None, если входить нельзя. atr — ATR(14, часовые) монеты, bars — её часовые свечи (для структурного стопа)."""
        if bias == 0 or score < self.p.min_score or not price or price <= 0:
            return None
        side = 1 if bias > 0 else -1
        pos = self.positions.get(symbol)
        pressed = self.p.pressed_long if side > 0 else self.p.pressed_short
        need_card = side > 0 and self.p.need_card_long
        if (self.p.max_run or pressed or self.p.max_chase or need_card) and not (pos is not None and pos.side == side):
            ctx = day_context(bars, price, side, now)          # правила входа по контексту: ни входа, ни переворота по такой карточке
            m4 = move4(bars) if self.p.max_chase else None
            why = None
            if self.p.max_run and self.p.max_run_sides in (0, side) and ctx and ctx.run >= self.p.max_run:
                why = ("run", f"карточка против хода суток — за 24 ч цена прошла {ctx.run * 100:.0f}% против входа (порог {self.p.max_run * 100:g}%)")
            elif pressed and ctx and ctx.hold >= pressed:
                why = ("pressed", f"цена прижата к {'лою' if side > 0 else 'хаю'} суток ({ctx.hours} из 6 последних часов у края)")
            elif m4 is not None and side * m4 >= self.p.max_chase:
                why = ("chase", f"вход вдогонку — за 4 часа цена уже прошла {side * m4 * 100:.0f}% в сторону входа (порог {self.p.max_chase * 100:g}%)")
            cards_of = getattr(self.journal, "cards", None) if need_card and why is None else None
            if cards_of is not None and not any(b == side for _, b, _ in cards_of(symbol, name)):
                why = ("nocard", "по монете нет другой карточки вверх")
            if why:
                self.log(f"{_hms(now)} 🧾 {symbol} {name}: {why[1]}, пропускаю")
                if self.journal:
                    self.journal.skip("setups", symbol, side, price, now, why[0], name)
                return None
        off = self.direction is not None and self.direction.blocked(side)   # сторона выключена кнопкой на дашборде (15.11)
        if off and pos is None:
            self.log(f"{_hms(now)} 🧾 {symbol} {name}: {'лонги' if side > 0 else 'шорты'} выключены вручную, пропускаю")
            if self.journal:
                self.journal.skip("setups", symbol, side, price, now, "manual", name)
            return None
        cooldown = self.p.flip_cooldown_h * HOUR
        if pos is not None:
            if pos.side == side or not self.p.reverse:
                if pos.side != side:                                        # переворот выключен: позиция живёт до стопа, цели, замка или срока;
                    seen = self.__dict__.setdefault("_noflip_logged", {})     # карточку пишем в журнал — потом видно, что дал бы переворот
                    if now - seen.get((symbol, side), 0.0) >= 2 * HOUR:
                        seen[(symbol, side)] = now
                        self.log(f"{_hms(now)} 🧾 {symbol} {name}: обратная карточка (балл {score:g}) — переворот выключен, "
                                 f"{self._side(pos.side)} живёт дальше по своим уровням")
                        if self.journal:
                            self.journal.skip("setups", symbol, side, price, now, "noflip", name)
                return None   # уже в позиции в ту же сторону (или переворот выключен)
            closed = self._close(pos, price, now, "reverse", maker=False, quiet=True)
            since = now - self.flip_ts.get(symbol, 0.0)
            self.flip_ts[symbol] = now                                      # любое закрытие против карточки — «переворотное» событие:
            self.db.execute("INSERT OR REPLACE INTO paper_setup_flips(symbol, ts) VALUES (?,?)", (symbol, now))   # дальше кулдаун на входы
            paused = self._paused(symbol, now)
            if since < cooldown or paused:                                  # дёргается или уже набила стопов — выходим и ждём
                why = (f"предыдущий был {since / 60:.0f} мин назад, {self.p.flip_cooldown_h:g} ч без входов" if since < cooldown
                       else f"по монете уже {paused} стопа за {self.p.sym_block_h:g} ч, пауза")
                msg = (f"{symbol}: обратная карточка «{name}» (балл {score:g}) — закрыт {self._side(closed.side)} "
                       f"{closed.entry:.6g} → {closed.exit:.6g} ({closed.pnl:+.2f}$, {closed.ret * 100:+.2f}%), без переворота: {why}")
                self.log(f"{_hms(now)} 🧾 {msg}")
                if self.notify:
                    self.notify(f"🧾 бумага-сетапы: {msg}")
                return None
            if off:                                                         # позицию по встречной карточке закрыли, новую сторону не открываем
                msg = (f"{symbol}: обратная карточка «{name}» (балл {score:g}) — закрыт {self._side(closed.side)} "
                       f"{closed.entry:.6g} → {closed.exit:.6g} ({closed.pnl:+.2f}$, {closed.ret * 100:+.2f}%), без переворота: "
                       f"{'лонги' if side > 0 else 'шорты'} выключены вручную")
                self.log(f"{_hms(now)} 🧾 {msg}")
                if self.notify:
                    self.notify(f"🧾 бумага-сетапы: {msg}")
                if self.journal:
                    self.journal.skip("setups", symbol, side, price, now, "manual", name)
                return None
            new, how = self._open(symbol, name, side, score, price, now, atr, bars, turnover)
            msg = (f"переворот {symbol}: закрыт {self._side(closed.side)} {closed.entry:.6g} → {closed.exit:.6g} "
                   f"({closed.pnl:+.2f}$, {closed.ret * 100:+.2f}%, {closed.hold_h:.1f} ч) · {self._open_msg(new, how)}")
            self.log(f"{_hms(now)} 🧾 {msg}")
            if self.notify:
                self.notify(f"🧾 бумага-сетапы: {msg}")
            return new
        last = self.__dict__.setdefault("last_exit", {}).get(symbol, 0.0)
        if self.p.reentry_h and now - last < self.p.reentry_h * HOUR:      # пауза после любого выхода: быстрый повторный вход убыточен сам по себе (18.11)
            self.log(f"{_hms(now)} 🧾 {symbol} {name}: по монете был выход {(now - last) / 60:.0f} мин назад — пауза {self.p.reentry_h:g} ч, пропускаю")
            if self.journal:
                self.journal.skip("setups", symbol, side, price, now, "reentry", name)
            return None
        since = now - self.flip_ts.get(symbol, 0.0)
        if since < cooldown:                                                # после переворота/закрытия против карточки монета остывает:
            self.log(f"{_hms(now)} 🧾 {symbol} {name}: монета дёргается (переворот {since / 60:.0f} мин назад), "
                     f"ждём {(cooldown - since) / 60:.0f} мин")             # иначе вторая карточка той же монеты открывала позицию сразу
            return None
        if self.p.max_positions and len(self.positions) >= self.p.max_positions:
            self.log(f"{_hms(now)} 🧾 {symbol} {name}: лимит {self.p.max_positions} позиций, пропускаю")
            return None
        paused = self._paused(symbol, now)
        if paused:                                                          # монета уже выбила стопы — не лезем в неё снова
            self.log(f"{_hms(now)} 🧾 {symbol} {name}: по монете {paused} стопа за {self.p.sym_block_h:g} ч — пауза, пропускаю")
            return None
        new, how = self._open(symbol, name, side, score, price, now, atr, bars, turnover)
        msg = self._open_msg(new, how)
        self.log(f"{_hms(now)} 🧾 {msg}")
        if self.notify:
            self.notify(f"🧾 бумага-сетапы: {msg}")
        return new

    @staticmethod
    def _side(side: int) -> str:
        return "LONG" if side > 0 else "SHORT"

    def _target(self, side: int, entry: float, atr: float | None) -> float:
        """Цель: tp_atr × ATR от входа; без ATR — процент tp, если задан; иначе 0 (без цели)."""
        if self.p.tp_atr and atr:
            return entry + side * self.p.tp_atr * atr
        return entry * (1 + self.p.tp * side) if self.p.tp else 0.0

    def _open(self, symbol: str, name: str, side: int, score: float, price: float, now: float,
              atr: float | None, bars, turnover: float = 0.0) -> tuple[SetupPosition, str]:
        entry = price * (1 + self.c.slip * side)
        dist, how = stop_distance(side, entry, atr, bars, self.p)
        stop = entry - side * dist
        notional, risk = sized(self.notional, entry, stop, self.p.risk_usd, self.p.max_notional)
        pos = SetupPosition(symbol, side, entry, now, notional, stop, self._target(side, entry, atr), now + self.p.hold_h * HOUR, 0.0, 0.0,
                            fees=notional * self.c.taker, last_check=now, turnover=turnover, risk=risk,
                            setup=name, score=score, atr=atr or 0.0, best=entry)
        if self.journal:
            pos.ctx = self.journal.snapshot(symbol, side, price, now, exclude=name)
        self.positions[symbol] = pos
        self._save(pos)
        return pos, how

    def _open_msg(self, pos: SetupPosition, how: str) -> str:
        risk = abs(pos.stop - pos.entry)
        how_txt = {"atr": f"{self.p.stop_atr:g} ATR", "pct": "от входа"}.get(how, how)
        return (f"{self._side(pos.side)} {pos.symbol} @ {pos.entry:.6g} по сетапу «{pos.setup}» (балл {pos.score:g}) · "
                f"стоп {pos.stop:.6g} ({risk / pos.entry * 100:.1f}%, {how_txt})"
                + (f" · цель {pos.tp:.6g} ({abs(pos.tp / pos.entry - 1) * 100:.1f}%)" if pos.tp else "")
                + f" · ${pos.notional:.0f}, риск ${pos.risk:.2f} · до {self.p.hold_h:g} ч")

    # ---------- сопровождение по тикам ----------
    def on_tick(self, symbol: str, price: float, funding_rate: float, now: float, next_funding: float = 0.0) -> None:
        pos = self.positions.get(symbol)
        if not pos or not price:
            return
        settle_funding(pos, funding_rate, next_funding, now)
        pos.last_check = now
        if not pos.best:
            pos.best = pos.entry
        if (price - pos.best) * pos.side > 0:
            pos.best = price
        reason = exit_reason(pos, price, now)
        if reason in (None, "time"):                              # стоп и цель важнее; замок — если цена отдала назад слишком много
            lk = lock_level(pos, self.p)
            if lk is not None and (price - lk) * pos.side <= 0:
                reason = "lock"
        if reason == "tp":
            self._close(pos, pos.tp, now, reason, maker=True)     # цель — лимит по уровню
        elif reason:
            self._close(pos, price, now, reason, maker=False)     # стоп, замок и время — по рынку, по текущей цене
        else:
            self._save(pos)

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

    def ensure_targets(self, symbol: str, atr: float | None, price: float, now: float) -> None:
        """Позиции, открытые до появления цели (ATR не записан): ставим цель и ATR задним числом. Если цена уже за целью —
        закрываем по рынку (это лимитка, выставленная «в рынок»). Лучший ход до этого момента неизвестен: замок считает с текущей цены."""
        pos = self.positions.get(symbol)
        if not pos or pos.atr or not atr or not price:
            return
        pos.atr = atr
        pos.best = price if (price - pos.entry) * pos.side > 0 else pos.entry
        if not pos.tp:
            pos.tp = self._target(pos.side, pos.entry, atr)
        if pos.tp and (price - pos.tp) * pos.side >= 0:
            self.log(f"{_hms(now)} 🧾 {symbol}: цель {pos.tp:.6g} поставлена задним числом, цена {price:.6g} уже за ней — закрываю по рынку")
            self._close(pos, price, now, "tp", maker=False)
            return
        self._save(pos)
        self.log(f"{_hms(now)} 🧾 {symbol}: открытой позиции поставлена цель {pos.tp:.6g} ({self.p.tp_atr:g} ATR)")

    def close_delisted(self, symbol: str, price: float, now: float) -> SetupTrade | None:
        """Контракт делистнут (пропал из тикеров): закрыть по последней известной цене."""
        pos = self.positions.get(symbol)
        return self._close(pos, price, now, "delisted", maker=False) if pos else None

    def _close(self, pos: SetupPosition, price: float, now: float, reason: str, maker: bool, quiet: bool = False) -> SetupTrade:
        t = SetupTrade(**asdict(close_position(pos, price, now, reason, self.c, maker)), setup=pos.setup, score=pos.score)
        self.trades.append(t)
        self.__dict__.setdefault("last_exit", {})[t.symbol] = now
        self.db.execute(f"INSERT INTO paper_setup_trades({','.join(TRADE_FIELDS)}) VALUES ({','.join('?' * len(TRADE_FIELDS))})",
                        [getattr(t, k) for k in TRADE_FIELDS])
        self.db.execute("DELETE FROM paper_setup_positions WHERE symbol=?", (pos.symbol,))
        self.db.commit()
        del self.positions[pos.symbol]
        if not quiet:
            why = {"lock": "замок прибыли"}.get(reason, reason)
            msg = (f"закрыт {self._side(t.side)} {t.symbol} {t.entry:.6g} → {t.exit:.6g} ({why}) по сетапу "
                   f"«{t.setup}»: {t.pnl:+.2f}$ ({t.ret * 100:+.2f}%), {t.hold_h:.1f} ч")
            self.log(f"{_hms(now)} 🧾 {msg}")
            if self.notify:
                self.notify(f"🧾 бумага-сетапы: {msg}")
        return t

    def _save(self, pos: SetupPosition) -> None:
        self.db.execute(f"INSERT OR REPLACE INTO paper_setup_positions({','.join(POS_FIELDS)}) VALUES ({','.join('?' * len(POS_FIELDS))})",
                        [getattr(pos, k) for k in POS_FIELDS])
        self.db.commit()

    # ---------- сводка ----------
    def summary(self, prices: dict[str, float]) -> dict:
        open_rows = []
        net = net_r = 0.0
        for pos in self.positions.values():
            price = prices.get(pos.symbol, pos.entry)
            left = pos.unrealized(price) - exit_cost(pos.notional, self.c)
            net += left
            net_r += left / pos.risk if pos.risk else 0.0
            open_rows.append({"symbol": pos.symbol, "setup": pos.setup, "score": pos.score,
                              "side": "long" if pos.side > 0 else "short", "entry": pos.entry, "price": price,
                              "pnl": pos.unrealized(price), "ret": pos.unrealized(price) / pos.notional,
                              "r": pos.unrealized(price) / pos.risk if pos.risk else None, "notional": pos.notional,
                              "stop": pos.stop, "tp": pos.tp, "lock": lock_level(pos, self.p), "entry_ts": pos.entry_ts,
                              "hold_h": (pos.last_check - pos.entry_ts) / HOUR,
                              "left_h": max(0.0, (pos.deadline - pos.last_check) / HOUR), "conf": conf_of(pos.ctx)})
        by_setup = {}
        for t in self.trades:
            b = by_setup.setdefault(t.setup, {"n": 0, "pnl": 0.0, "wins": 0, "ret": 0.0})
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
            b["ret"] += t.ret
        for b in by_setup.values():
            b["win_rate"] = b["wins"] / b["n"]
            b["avg_ret"] = b["ret"] / b["n"]
        return {"open": open_rows, "closed": trade_rows(self.trades, 30), "stats": summarize(list(self.trades)), "by_setup": by_setup,
                "notional": self.notional, "unrealized": sum(r["pnl"] for r in open_rows),
                "unrealized_r": sum(r["r"] or 0.0 for r in open_rows), "unrealized_net": net, "unrealized_net_r": net_r,
                "max_positions": self.p.max_positions, "params": asdict(self.p), "by_conf": conf_stats(self.trades)}

    def closed_rows(self, limit: int | None = None) -> list[dict]:
        return trade_rows(self.trades, limit)


PaperSetups.direction = None   # ручной переключатель сторон (direction.DirectionSwitch): его задаёт сканер; None — выключателя нет
