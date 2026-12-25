"""Бумажный скальп-бот: забирает 2–3% движения (просьба автора 11.11). Третья книга, свои таблицы paper_scalp_*.

Входы — карточки разворотного типа, в сторону их стрелки, с любым баллом:
«Ложный пробой вниз» ↑, «Ложный пробой вверх» ↓, «Капитуляция лонгов» ↑.
Почему они: на живых данных 07–10.11 (минутные свечи, 18 видов входов × 13 вариантов стопа и цели) только эта группа была
в плюсе в каждый из трёх дней и в обе стороны: +0.44% на сделку после издержек, 58% сделок по цели, медиана 2.5 часа в сделке.
Баллы карточек результат не ранжировали, поэтому порога по баллу нет.

Цель: tp_atr × ATR(14, часовые), но в пределах [tp_min; tp_max] от входа (по умолчанию 2–3%), лимит.
Стоп: stop_atr × ATR в пределах [stop_min; stop_max] (2–5%). Короткий стоп «за ближайший экстремум» (0.5–2%) на тех же
данных был в минусе на всех видах входов — рыночный вход по карточке недостаточно точен для него.
Монеты с ATR меньше min_atr (акции, золото) пропускаем: 2% они за сутки не проходят.
Монеты с ATR от max_atr (4.5% цены за час) тоже: стоп 5% для них — шум одной свечи, вход превращается в монетку.
Размер — равный риск: сумма позиции = risk_usd / расстояние до стопа (не больше max_notional).
Без переворотов и замков: проверка показала, что они здесь только режут результат. Выход: цель, стоп или время (hold_h).
Если у монеты в этот момент есть и встречная карточка (например «Снят хай ↓» рядом с «Ложным пробоем вниз ↑»), не входим.
Лонг не берём, когда цена прижата к лою суток: 3 и больше из 6 последних часов закрылись в нижней трети диапазона суток
(pressed_long). Это «поджатие в продолжение падения» (замечание автора по ERA 11.11): на истории 08–10.11
такие лонги дали −1.2% на сделку на 264 входах ноутбука и −1.4% на 257 сервера, остальные — +0.8% и +0.6%. Для шортов
зеркальное правило (pressed_short) выключено: шорты у хая после «сидения» на той же истории были лучшими (+0.8…+0.9%).
"""
import sqlite3
from collections import deque
from dataclasses import asdict, dataclass, field, fields

from .context import day_context
from .journal import conf_of, conf_stats, edge_of, pump_shape, pump_wild
from .paper import HOUR, Costs, _hms, settle_funding, close_position, ensure_columns, sized, summarize, exit_cost, trade_rows, touched
from .paper_setups import SetupPosition, SetupTrade, exit_reason

DEFAULT_SETUPS = {"Ложный пробой вниз": 1, "Ложный пробой вверх": -1, "Капитуляция лонгов": 1}   # карточка → разрешённая сторона


@dataclass
class ScalpParams:
    setups: dict = field(default_factory=lambda: dict(DEFAULT_SETUPS))
    tp_atr: float = 1.5        # цель в ATR(1ч)...
    tp_min: float = 0.02       # ...но не ближе 2%
    tp_max: float = 0.03       # ...и не дальше 3% от входа
    stop_atr: float = 2.0      # стоп в ATR(1ч)...
    stop_min: float = 0.02     # ...в пределах 2–5% от входа
    stop_max: float = 0.05
    min_atr: float = 0.007     # ATR(1ч) в долях цены: тише — не скальпим
    max_atr: float = 0.045     # ...и бурнее — тоже: при ATR 4.5%+ стоп 5% лежит внутри одной часовой свечи, преимущества нет; 0 — без потолка
    min_turnover: float = 2e6  # оборот монеты за сутки, $: на совсем тонких монетах результат был около нуля
    hold_h: float = 24.0       # не дольше суток (при 12 ч цель брали 58% сделок, при 24 ч — 68%)
    cooldown_min: float = 30.0  # пауза по монете после выхода
    risk_usd: float = 3.0      # риск на сделку, $ (при стопе 3% это позиция $100)
    max_notional: float = 500.0
    max_positions: int = 0     # 0 — без лимита
    pressed_long: float = 0.5     # лонг не берём, если эта доля (и больше) последних 6 часов закрылась в нижней трети диапазона суток; 0 — выключено
    need_card_long: bool = False  # лонг берём, только если по монете есть карточка вверх кроме той, по которой входим; живой бот: да (18.11)
    pressed_short: float = 0.0    # то же для шорта и верхней трети; выключено: на истории такие шорты были в плюсе
    fixed_stop: float = 0.0       # стоп и цель не от ATR, а фиксированной долей цены (книга «разгон тихой монеты»: 25% и 15%);
    fixed_tp: float = 0.0         # заданы оба — ATR для входа не нужен
    notional: float = 0.0         # фиксированная сумма позиции, $ (работает при risk_usd = 0); риск тогда считается от стопа


SCHEMA = """
CREATE TABLE IF NOT EXISTS {prefix}_positions (symbol TEXT PRIMARY KEY, side INTEGER, entry REAL, entry_ts REAL,
  notional REAL, stop REAL, tp REAL, deadline REAL, lo REAL, hi REAL, fees REAL, funding REAL, last_check REAL,
  turnover REAL DEFAULT 0, risk REAL DEFAULT 0, setup TEXT, score REAL, atr REAL DEFAULT 0, best REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS {prefix}_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side INTEGER,
  entry_ts REAL, exit_ts REAL, entry REAL, exit REAL, reason TEXT, notional REAL, pnl REAL, ret REAL, fees REAL,
  funding REAL, lo REAL, hi REAL, turnover REAL DEFAULT 0, risk REAL DEFAULT 0, setup TEXT, score REAL);
"""
POS_FIELDS = [f.name for f in fields(SetupPosition)]
TRADE_FIELDS = [f.name for f in fields(SetupTrade)]


def clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def geometry(price: float, atr: float | None, p: ScalpParams) -> tuple[float, float] | None:
    """(стоп, цель) в долях от цены входа или None, если монета слишком тихая или ATR неизвестен."""
    if p.fixed_stop > 0 and p.fixed_tp > 0:
        return (p.fixed_stop, p.fixed_tp) if price else None
    if not atr or not price or atr / price < p.min_atr:
        return None
    a = atr / price
    return clip(p.stop_atr * a, p.stop_min, p.stop_max), clip(p.tp_atr * a, p.tp_min, p.tp_max)


class PaperScalp:
    """Позиции и сделки в market.db ({prefix}_positions / {prefix}_trades), переживают перезапуск.
    prefix и title позволяют завести вторую книгу с тем же сопровождением: «Ренж-скальп» (paper_rscalp_*), у которой вход
    не по карточкам, а по снятию у края коридора (on_signal)."""

    def __init__(self, db: sqlite3.Connection, p: ScalpParams | None = None, c: Costs | None = None, log=print, notify=None,
                 prefix: str = "paper_scalp", title: str = "скальп", journal=None):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.t_pos, self.t_tr, self.title = f"{prefix}_positions", f"{prefix}_trades", title
        self.db.executescript(SCHEMA.format(prefix=prefix))
        ensure_columns(db, self.t_pos, {"turnover": "REAL DEFAULT 0", "risk": "REAL DEFAULT 0", "atr": "REAL DEFAULT 0", "best": "REAL DEFAULT 0",
                                        "fund_next": "REAL DEFAULT 0", "fund_rate": "REAL DEFAULT 0", "ctx": "TEXT DEFAULT ''"})
        ensure_columns(db, self.t_tr, {"turnover": "REAL DEFAULT 0", "risk": "REAL DEFAULT 0", "ctx": "TEXT DEFAULT ''"})
        self.journal, self.book = journal, prefix.replace("paper_", "")   # журнал признаков и имя книги в нём: scalp | rscalp
        self._thin_logged: dict[tuple, float] = {}   # (монета, сторона, сигнал) → когда записали пропуск «тонкая монета»
        self.p, self.c = p or ScalpParams(), c or Costs()
        self.log, self.notify = log, notify
        self.positions: dict[str, SetupPosition] = {
            r["symbol"]: SetupPosition(**{k: r[k] for k in POS_FIELDS}) for r in db.execute(f"SELECT * FROM {self.t_pos}")}
        rows = db.execute(f"SELECT * FROM {self.t_tr} ORDER BY id").fetchall()
        self.trades: deque[SetupTrade] = deque(SetupTrade(**{k: r[k] for k in TRADE_FIELDS}) for r in rows)
        self.last_exit: dict[str, float] = {}
        for t in self.trades:
            self.last_exit[t.symbol] = max(self.last_exit.get(t.symbol, 0.0), t.exit_ts)
        # почему карточки не стали сделками — видно на дашборде
        self.stats = {"cards": 0, "opened": 0, "conflict": 0, "quiet": 0, "wild": 0, "thin": 0, "busy": 0, "pressed": 0}

    # ---------- вход по карточке ----------
    def on_card(self, symbol: str, name: str, bias: int, score: float, price: float, now: float,
                atr: float | None = None, turnover: float = 0.0, conflict: str = "", bars=None) -> SetupPosition | None:
        """Карточка появилась (алерт сработал). Входим, если её вид и стрелка — из списка скальпа.
        conflict — встречные карточки монеты (непусто — не входим: сигнал противоречивый, 11.11).
        bars — часовые свечи монеты: по ним видно, прижата ли цена к краю суток."""
        side = self.p.setups.get(name)
        if not side or bias != side or not price or price <= 0:
            return None
        return self._enter(symbol, name, side, score, price, now, atr, turnover, conflict, bars=bars)

    def on_signal(self, symbol: str, name: str, side: int, price: float, now: float, atr: float | None = None,
                  turnover: float = 0.0, note: str = "", bars=None, extra: dict | None = None) -> SetupPosition | None:
        """Сигнал не от карточки (ренж-скальп: снятие у края коридора; «разгон тихой монеты») — те же фильтры, размер и
        выходы, что у скальпа. extra — что добавить в снимок признаков сделки."""
        if side not in (1, -1) or not price or price <= 0:
            return None
        return self._enter(symbol, name, side, 0.0, price, now, atr, turnover, "", note, bars, extra)

    def _enter(self, symbol: str, name: str, side: int, score: float, price: float, now: float, atr: float | None,
               turnover: float, conflict: str = "", note: str = "", bars=None, extra: dict | None = None) -> SetupPosition | None:
        self.stats["cards"] += 1
        if symbol in self.positions or now - self.last_exit.get(symbol, 0.0) < self.p.cooldown_min * 60:
            self.stats["busy"] += 1
            return None
        if self.p.max_positions and len(self.positions) >= self.p.max_positions:
            self.stats["busy"] += 1
            return None
        book = {"turnover": turnover, "atr": atr or 0.0, **(extra or {})}        # в журнал пропусков: по ним потом восстановим стоп и цель
        if self.direction is not None and self.direction.blocked(side):   # сторона выключена кнопкой на дашборде (15.11)
            self.stats["manual"] = self.stats.get("manual", 0) + 1
            logged = self.__dict__.setdefault("_off_logged", {})
            if now - logged.get((symbol, side, name), 0.0) >= 1800:           # тот же сигнал приходит снова и снова — пишем раз в полчаса
                logged[(symbol, side, name)] = now
                self._skipped(symbol, side, price, now, "manual", name, {**book, **(extra or {})})
            return None
        if conflict:
            self.stats["conflict"] += 1
            self._skipped(symbol, side, price, now, "conflict", name, book)
            self.log(f"{_hms(now)} ⚡ {self.title}: {symbol} «{name}» {'↑' if side > 0 else '↓'} — у монеты сейчас и встречная карточка ({conflict}), не входим")
            return None
        if turnover < self.p.min_turnover:
            self.stats["thin"] += 1
            key = (symbol, side, name)                           # карточка на тонкой монете приходит снова и снова — пишем раз в полчаса
            if now - self._thin_logged.get(key, 0.0) >= 1800:
                self._thin_logged[key] = now
                self._skipped(symbol, side, price, now, "thin", name, book)
            return None
        if atr and self.p.max_atr and atr / price >= self.p.max_atr:
            # Бурная монета (11.11, разбор входа в INIT: ATR часа 18% цены, стоп 5% выбило за 5 минут). На истории входы
            # при ATR ≥ 4.5% преимущества не дали ни на ноутбуке (−0.08% на 52 сделках против +0.74% у остальных),
            # ни на сервере (−0.93% на 34 против +0.69%).
            self.stats["wild"] += 1
            self._skipped(symbol, side, price, now, "wild", name, book)
            return None
        limit = self.p.pressed_long if side > 0 else self.p.pressed_short
        ctx = day_context(bars, price, side, now) if limit else None
        if ctx and ctx.hold >= limit:
            # Цена часами стоит у края суток — это не вынос и возврат, а «поджатие» в продолжение движения.
            self.stats["pressed"] += 1
            self._skipped(symbol, side, price, now, "pressed", name, book)
            edge = "лоя" if side > 0 else "хая"
            self.log(f"{_hms(now)} ⚡ {self.title}: {symbol} «{name}» {'↑' if side > 0 else '↓'} — цена прижата к краю суток "
                     f"({ctx.hours} из 6 последних часов у {edge}), не входим")
            return None
        cards_of = getattr(self.journal, "cards", None) if side > 0 and self.p.need_card_long else None
        if cards_of is not None and not any(b == side for _, b, _ in cards_of(symbol, name)):   # лонг без попутной карточки по монете (18.11)
            self.stats["nocard"] = self.stats.get("nocard", 0) + 1
            key = ("nocard", symbol, side, name)                 # сигнал приходит снова и снова — пишем раз в полчаса
            if now - self._thin_logged.get(key, 0.0) >= 1800:
                self._thin_logged[key] = now
                self._skipped(symbol, side, price, now, "nocard", name, book)
                self.log(f"{_hms(now)} ⚡ {self.title}: {symbol} «{name}» ↑ — по монете нет другой карточки вверх, не входим")
            return None
        geo = geometry(price, atr, self.p)
        if geo is None:
            self.stats["quiet"] += 1
            return None
        sl, tp = geo
        entry = price * (1 + self.c.slip * side)
        stop = entry * (1 - sl * side)
        notional, risk = sized(self.p.notional, entry, stop, self.p.risk_usd, self.p.max_notional)
        if notional <= 0:                                         # риск не задан (PAPER_SCALP_RISK_USD=0) — пустую позицию не открываем
            self.stats["quiet"] += 1
            return None
        pos = SetupPosition(symbol, side, entry, now, notional, stop, entry * (1 + tp * side), now + self.p.hold_h * HOUR, 0.0, 0.0,
                            fees=notional * self.c.taker, last_check=now, turnover=turnover, risk=risk,
                            setup=name, score=score, atr=atr or 0.0, best=entry)
        if self.journal:
            pos.ctx = self.journal.snapshot(symbol, side, price, now, exclude=name, extra=extra)
        self.positions[symbol] = pos
        self._save(pos)
        self.stats["opened"] += 1
        what = f"по «{name}» (балл {score:g})" if score else f"по «{name}»" + (f" ({note})" if note else "")
        msg = (f"{'LONG' if side > 0 else 'SHORT'} {symbol} @ {entry:.6g} {what} · цель {pos.tp:.6g} (+{tp * 100:.1f}%) · "
               f"стоп {stop:.6g} ({sl * 100:.1f}%) · ${notional:.0f}, риск ${risk:.2f}")
        self.log(f"{_hms(now)} ⚡ {self.title}: {msg}")
        if self.notify:
            self.notify(f"⚡ {self.title}: {msg}")
        return pos

    def _skipped(self, symbol: str, side: int, price: float, now: float, reason: str, name: str, extra: dict | None = None) -> None:
        if self.journal:
            self.journal.skip(self.book, symbol, side, price, now, reason, name, extra=extra)

    # ---------- сопровождение по тикам ----------
    def on_tick(self, symbol: str, price: float, funding_rate: float, now: float, next_funding: float = 0.0) -> None:
        pos = self.positions.get(symbol)
        if not pos or not price:
            return
        settle_funding(pos, funding_rate, next_funding, now)
        pos.last_check = now
        if (price - pos.best) * pos.side > 0:
            pos.best = price
        reason = exit_reason(pos, price, now)
        if reason == "tp":
            self._close(pos, pos.tp, now, reason, maker=True)     # цель — лимит по уровню
        elif reason:
            self._close(pos, price, now, reason, maker=False)     # стоп и время — по рынку
        else:
            self._save(pos)

    def close_delisted(self, symbol: str, price: float, now: float) -> None:
        pos = self.positions.get(symbol)
        if pos:
            self._close(pos, price, now, "delisted", maker=False)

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

    def _close(self, pos: SetupPosition, price: float, now: float, reason: str, maker: bool) -> SetupTrade:
        t = SetupTrade(**asdict(close_position(pos, price, now, reason, self.c, maker)), setup=pos.setup, score=pos.score)
        self.trades.append(t)
        self.db.execute(f"INSERT INTO {self.t_tr}({','.join(TRADE_FIELDS)}) VALUES ({','.join('?' * len(TRADE_FIELDS))})",
                        [getattr(t, k) for k in TRADE_FIELDS])
        self.db.execute(f"DELETE FROM {self.t_pos} WHERE symbol=?", (pos.symbol,))
        self.db.commit()
        del self.positions[pos.symbol]
        self.last_exit[pos.symbol] = now
        r = f", {t.pnl / t.risk:+.2f}R" if t.risk else ""
        msg = (f"закрыт {'LONG' if t.side > 0 else 'SHORT'} {t.symbol} {t.entry:.6g} → {t.exit:.6g} ({reason}): "
               f"{t.pnl:+.2f}$ ({t.ret * 100:+.2f}%{r}), {t.hold_h * 60:.0f} мин")
        self.log(f"{_hms(now)} ⚡ {self.title}: {msg}")
        if self.notify:
            self.notify(f"⚡ {self.title}: {msg}")
        return t

    def _save(self, pos: SetupPosition) -> None:
        self.db.execute(f"INSERT OR REPLACE INTO {self.t_pos}({','.join(POS_FIELDS)}) VALUES ({','.join('?' * len(POS_FIELDS))})",
                        [getattr(pos, k) for k in POS_FIELDS])
        self.db.commit()

    # ---------- сводка ----------
    def summary(self, prices: dict[str, float]) -> dict:
        open_rows = []
        net = net_r = 0.0
        for pos in self.positions.values():
            price = prices.get(pos.symbol, pos.entry)
            u = pos.unrealized(price)
            left = u - exit_cost(pos.notional, self.c)
            net += left
            net_r += left / pos.risk if pos.risk else 0.0
            open_rows.append({"symbol": pos.symbol, "setup": pos.setup, "score": pos.score, "side": "long" if pos.side > 0 else "short",
                              "entry": pos.entry, "price": price, "pnl": u, "ret": u / pos.notional if pos.notional else 0.0,
                              "r": u / pos.risk if pos.risk else None, "notional": pos.notional, "stop": pos.stop, "tp": pos.tp,
                              "entry_ts": pos.entry_ts, "hold_h": (pos.last_check - pos.entry_ts) / HOUR,
                              "left_h": max(0.0, (pos.deadline - pos.last_check) / HOUR), "conf": conf_of(pos.ctx),
                              "shape": pump_shape(pos.ctx), "wild": pump_wild(pos.ctx), "edge": edge_of(pos.ctx)})
        by_setup = {}
        for t in self.trades:
            b = by_setup.setdefault(t.setup, {"n": 0, "pnl": 0.0, "wins": 0, "r": 0.0})
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
            b["r"] += t.pnl / t.risk if t.risk else 0.0
        for b in by_setup.values():
            b["win_rate"] = b["wins"] / b["n"]
        params = asdict(self.p)
        params["setups"] = {k: ("↑" if v > 0 else "↓") for k, v in self.p.setups.items()}
        return {"open": open_rows, "closed": trade_rows(self.trades, 40), "stats": summarize(list(self.trades)), "by_setup": by_setup,
                "unrealized": sum(r["pnl"] for r in open_rows), "unrealized_r": sum(r["r"] or 0.0 for r in open_rows),
                "unrealized_net": net, "unrealized_net_r": net_r,
                "max_positions": self.p.max_positions, "params": params, "by_conf": conf_stats(self.trades), **self.stats}

    def closed_rows(self, limit: int | None = None) -> list[dict]:
        return trade_rows(self.trades, limit)


PaperScalp.direction = None   # ручной переключатель сторон (direction.DirectionSwitch): его задаёт сканер; None — выключателя нет
