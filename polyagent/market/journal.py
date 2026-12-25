"""Журнал входов и пропусков бумажных книг: что было вокруг сделки в момент входа.

Идея автора (11.11, разбор ERA): подтверждать вход данными карточки — «набор шортов или лонгов» — и зонами ликвидаций;
«когда совпадают эти все факторы, могут быть хорошие точки входа». На истории 08–10.11 это проверить толком нельзя
(три дня, отчёт reports/2026-11-11-analiz.md, разделы 20–21), поэтому книги теперь записывают снимок признаков в каждую
сделку (колонка ctx, JSON) и в каждый пропуск (таблица paper_skips) — через 2–3 недели будет на чём считать.

Что в снимке (всё — из того, что сканер уже держит в памяти и в своей базе, без запросов к бирже):
  run, hold   — ход суток против сделки и «прижатость» к краю суток (context.day_context);
  pos         — позиционные факторы, те же, что в карточках (setups.position_factors): longs_building, shorts_building,
                long_liquidation, short_covering, oi_building, oi_high, funding_high, funding_low, ls_*;
  oi4, px4, funding — числа под ними;
  liq         — расчётные уровни ликвидаций (zones.liq_levels по OI за 48 ч) на закрытие предпоследнего часа: сколько из
                них сняло движение перед входом (taken), далеко ли следующий несъеденный (ahead, в ATR), сами уровни;
  stops       — сколько касаний было у снятых равных хаёв / лоёв (zones.stop_zones); 0 — не снимали;
  tape        — лента за последний час: выносы рыночными в сторону снятия за 15 минут (to), встречные за 5 минут (back),
                каскады ликвидаций тех, кого выносили (cascade); нет ключа — ленту по монете не слушали;
  cards       — текущие карточки монеты [название, стрелка, балл], кроме той, по которой вошли;
  for, against — что из этого считается подтверждением входа и доводом против (правило задано до проверки, см. verdict).
"""
from __future__ import annotations

import json
import sqlite3

from .. import config
from . import regime
from .context import HOUR, day_context
from .setups import position_factors
from .zones import liq_levels, stop_zones

SCHEMA = """CREATE TABLE IF NOT EXISTS paper_skips (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, book TEXT, symbol TEXT,
  side INTEGER, price REAL, reason TEXT, setup TEXT, ctx TEXT)"""
# Подтверждения и доводы против по позиционированию. Шорт: «за» — рост на закрытии шортов или лонги платят фандинг,
# «против» — рост на растущем OI. Лонг — зеркально: «за» — вынос лонгов или шорты платят, «против» — набирают шорт.
POS_FOR = {-1: {"short_covering", "funding_high"}, 1: {"long_liquidation", "funding_low"}}
POS_AGAINST = {-1: {"longs_building"}, 1: {"shorts_building"}}


def _sig(x: float, n: int = 5) -> float:
    return float(f"{x:.{n}g}")


def _atr(closed) -> float | None:
    if len(closed) < 15:
        return None
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(closed[-15:-1], closed[-14:])]
    return sum(trs) / len(trs)


def verdict(ctx: dict) -> tuple[list[str], list[str]]:
    """(подтверждения, доводы против) для стороны ctx['side']. Правило то же, что проверялось на истории (раздел 21)."""
    side = ctx.get("side") or 0
    pos = set(ctx.get("pos") or [])
    cards = ctx.get("cards") or []
    f, a = [], []
    if any(c[1] == side for c in cards):
        f.append("карточка")
    if pos & POS_FOR.get(side, set()):
        f.append("позиции")
    if (ctx.get("liq") or {}).get("taken"):
        f.append("ликвидации")
    if (ctx.get("stops") or 0) >= 2:
        f.append("стопы")
    tape = ctx.get("tape") or {}
    if tape.get("to") or tape.get("cascade"):
        f.append("лента")
    if pos & POS_AGAINST.get(side, set()):
        a.append("позиции")
    if any(c[1] == -side for c in cards):
        a.append("встречная карточка")
    return f, a


def entry_context(bars, oi_hist, funding, buy_ratio, price: float, side: int, now: float,
                  cards=(), flow=None, exclude: str = "") -> dict:
    """Снимок признаков входа. bars — часовые свечи сканера (последняя — текущая), oi_hist — [(время, OI)] по часам,
    cards — [(название, стрелка, балл)], flow — [(время, вид, сторона)] за последний час или None, если ленты нет."""
    bars, oi = list(bars or []), list(oi_hist or [])
    ctx: dict = {"v": 1, "side": side}
    dc = day_context(bars, price, side, now)
    if dc:
        ctx["run"], ctx["hold"] = round(dc.run, 4), round(dc.hold, 3)
    try:
        ctx["pos"] = [f.key for f in position_factors(bars, oi, funding or 0.0, buy_ratio)]
    except Exception:
        ctx["pos"] = []
    if funding is not None:
        ctx["funding"] = round(funding, 6)
    try:
        if len(oi) >= 5 and oi[-5][1] > 0:
            ctx["oi4"] = round(oi[-1][1] / oi[-5][1] - 1, 4)
        if len(bars) >= 6 and bars[-5].c:
            ctx["px4"] = round(bars[-1].c / bars[-5].c - 1, 4)
        closed = [b for b in bars if b.ts + HOUR <= now]
        if len(closed) >= 30:
            base = closed[:-1]                                   # состояние на закрытие предпоследнего часа
            recent = [b for b in bars if b.ts > base[-1].ts]     # последний закрытый час и текущий — в них и было снятие
            p_ref = base[-1].c
            ext = max([b.h for b in recent] + [price]) if side < 0 else min([b.l for b in recent] + [price])
            inside = (lambda p: p_ref < p <= ext * 1.001) if side < 0 else (lambda p: ext * 0.999 <= p < p_ref)   # noqa: E731
            beyond = (lambda p: p > ext * 1.001) if side < 0 else (lambda p: p < ext * 0.999)                       # noqa: E731
            cut = base[-1].ts + HOUR
            lv = liq_levels(base, [o for o in oi if o[0] <= cut], p_ref)["liq_short" if side < 0 else "liq_long"]
            atr = _atr(closed)
            ahead = [abs(x["price"] / ext - 1) for x in lv if beyond(x["price"])]
            ctx["liq"] = {"taken": sum(1 for x in lv if inside(x["price"])),
                          "ahead": round(min(ahead) / (atr / price), 2) if ahead and atr and price else None,
                          "levels": [_sig(x["price"]) for x in sorted(lv, key=lambda x: x["price"])]}
            zones = stop_zones(base, p_ref)["stops_above" if side < 0 else "stops_below"]
            ctx["stops"] = max([c["n"] for c in zones if inside(c["price"])], default=0)
            if atr and price:
                ctx["atr"] = round(atr / price, 5)
    except Exception:                                            # снимок не должен ронять вход: что успели — то записали
        pass
    if flow is not None:
        toward, squeezed = ("buy", "short") if side < 0 else ("sell", "long")
        bursts = [(ts, s) for ts, kind, s in flow if kind == "flow:burst"]
        ctx["tape"] = {"to": sum(1 for ts, s in bursts if now - 900 <= ts <= now and s == toward),
                       "back": sum(1 for ts, s in bursts if now - 300 <= ts <= now and s and s != toward),
                       "cascade": sum(1 for ts, kind, s in flow if kind == "flow:liq_cascade" and now - HOUR <= ts <= now and s == squeezed)}
    ctx["cards"] = [[n, b, s] for n, b, s in cards if b and n != exclude]
    ctx["for"], ctx["against"] = verdict(ctx)
    return ctx


def conf_of(ctx_json) -> dict | None:
    """Для таблиц дашборда: {'for': [...], 'against': [...]} из колонки ctx или None (сделки до журнала)."""
    if not ctx_json:
        return None
    try:
        c = json.loads(ctx_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(c, dict) or "for" not in c:
        return None
    return {"for": c.get("for") or [], "against": c.get("against") or []}


SHAPES = ("sharp", "stale", "creep")       # форма разгона у книги «разгон тихой монеты»: резкий / поздний / ползучий


def pump_shape(ctx_json) -> str | None:
    """Форма разгона из снимка сделки книги разгона: 'sharp' | 'stale' | 'creep'; None — сделка без разметки формы."""
    try:
        p = json.loads(ctx_json).get("pump") if ctx_json else None
    except (TypeError, ValueError, AttributeError):
        return None
    if not isinstance(p, dict) or "shape" not in p:
        return None
    return p["shape"] if p["shape"] in ("stale", "creep") else "sharp"


def pump_wild(ctx_json, limit: float | None = None) -> bool | None:
    """«Бурный» вход книги разгона (третья теория, 12.11, отчёт раздел 44): разгон поздний или ползучий И ATR часа на входе
    от `limit` доли цены (по умолчанию PAPER_PUMP_CALM_ATR, 3.5%). На годе истории таких 235 из 834, −0.8% на сделку; резкие
    разгоны и спокойные поздние/ползучие — 599 сделок, +3.4%, без убыточных месяцев. None — у сделки нет разметки формы.
    ATR — `pump.atr_in` (с часом сигнала, как в бэктесте); у сделок, открытых до этой записи, берём `atr` снимка (без него)."""
    try:
        c = json.loads(ctx_json) if ctx_json else None
        p = c.get("pump") if isinstance(c, dict) else None
    except (TypeError, ValueError, AttributeError):
        return None
    if not isinstance(p, dict) or "shape" not in p:
        return None
    if p["shape"] not in ("stale", "creep"):
        return False
    atr = p.get("atr_in") or c.get("atr")
    if not isinstance(atr, (int, float)) or atr <= 0:
        return None
    return atr >= (config.PAPER_PUMP_CALM_ATR if limit is None else limit)


def shape_stats(trades, open_rows) -> dict:
    """Теории книги разгона на одних сделках: {'all' | 'sharp' | 'stale' | 'creep' | 'unknown' | 'calm' | 'wild': {n, pnl, wins,
    open, open_pnl}}. 'all' — все входы (правило без отбора), 'sharp' — только резкие разгоны (правило с отбором по форме),
    'stale' и 'creep' — то, что этот отбор отсёк бы. Третья теория (12.11, ATR): 'calm' — резкие плюс спокойные поздние и
    ползучие, 'wild' — бурные поздние и ползучие, которые она отсекает (см. `pump_wild`). open_pnl — нереализованный итог
    открытых позиций по текущим ценам."""
    out = {k: {"n": 0, "pnl": 0.0, "wins": 0, "open": 0, "open_pnl": 0.0} for k in ("all",) + SHAPES + ("unknown", "calm", "wild")}
    for t in trades:
        ctx = getattr(t, "ctx", "")
        wild = pump_wild(ctx)
        for k in ("all", pump_shape(ctx) or "unknown") + (() if wild is None else ("wild" if wild else "calm",)):
            b = out[k]
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
    for r in open_rows:
        wild = r.get("wild")
        for k in ("all", r.get("shape") or "unknown") + (() if wild is None else ("wild" if wild else "calm",)):
            out[k]["open"] += 1
            out[k]["open_pnl"] += r.get("pnl") or 0.0
    return out


EDGE_LABELS = {"coin": ("quiet", "mid", "wild"), "appr": ("creep", "normal", "afar"), "sweep": ("shallow", "deep")}   # форма входа ренж-скальпа


def edge_of(ctx_json) -> dict | None:
    """Метки формы входа ренж-скальпа из снимка сделки: {'coin', 'appr', 'sweep', ...}; None — сделка без разметки."""
    try:
        e = json.loads(ctx_json).get("edge") if ctx_json else None
    except (TypeError, ValueError, AttributeError):
        return None
    return e if isinstance(e, dict) and e.get("coin") in EDGE_LABELS["coin"] else None


def edge_stats(trades, open_rows) -> dict:
    """Итог ренж-скальпа по меткам формы входа (23.11): книга берёт всё, итог считается по группам.
    {'total', 'labelled', 'rows': {'coin'|'appr'|'sweep': {метка: {'L'|'S': ячейка}}}, 'groups': {'short_good'|'short_rest'|
    'long_good'|'long_rest': ячейка}}; ячейка — {n, pnl, wins, r, open, open_pnl}. Группы — находка разбора 23.11: шорты
    «монета не бурная и подход не издалека», лонги «монета не тихая и подход издалека», и всё остальное по каждой стороне."""
    cell = lambda: {"n": 0, "pnl": 0.0, "wins": 0, "r": 0.0, "open": 0, "open_pnl": 0.0}
    rows = {k: {lab: {"L": cell(), "S": cell()} for lab in labs} for k, labs in EDGE_LABELS.items()}
    groups = {k: cell() for k in ("short_good", "short_rest", "long_good", "long_rest")}

    def group(e, long_):
        if long_:
            return "long_good" if e["coin"] != "quiet" and e.get("appr") == "afar" else "long_rest"
        return "short_good" if e["coin"] != "wild" and e.get("appr") in ("creep", "normal") else "short_rest"

    total = labelled = 0
    for t in trades:
        total += 1
        e = edge_of(getattr(t, "ctx", ""))
        if not e:
            continue
        labelled += 1
        sd = "L" if t.side > 0 else "S"
        risk = getattr(t, "risk", 0.0)
        for b in [rows[k][e[k]][sd] for k in EDGE_LABELS if e.get(k) in rows[k]] + [groups[group(e, t.side > 0)]]:
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
            b["r"] += t.pnl / risk if risk else 0.0
    for r in open_rows:
        e = r.get("edge")
        if not e:
            continue
        long_ = r.get("side") == "long"
        for b in [rows[k][e[k]]["L" if long_ else "S"] for k in EDGE_LABELS if e.get(k) in rows[k]] + [groups[group(e, long_)]]:
            b["open"] += 1
            b["open_pnl"] += r.get("pnl") or 0.0
    return {"total": total, "labelled": labelled, "rows": rows, "groups": groups}


def conf_stats(trades) -> dict:
    """Итог закрытых сделок по числу подтверждений: {'0' | '1' | '2+' | 'against': {n, pnl, wins, r}}.
    'against' — есть довод против и ни одного подтверждения (на истории — худшая группа у шортов); она же входит в '0'."""
    out: dict = {}
    for t in trades:
        c = conf_of(getattr(t, "ctx", ""))
        if c is None:
            continue
        n = len(c["for"])
        keys = ["0" if n == 0 else "1" if n == 1 else "2+"] + (["against"] if n == 0 and c["against"] else [])
        for k in keys:
            b = out.setdefault(k, {"n": 0, "pnl": 0.0, "wins": 0, "r": 0.0})
            b["n"] += 1
            b["pnl"] += t.pnl
            b["wins"] += t.pnl > 0
            b["r"] += t.pnl / t.risk if getattr(t, "risk", 0) else 0.0
    return out


class Journal:
    """Собирает снимок по монете из состояния сканера и его базы; пишет пропуски. Ошибки глотает: журнал — не причина
    не открыть сделку. state_of(symbol) → объект с bars, oi_hist, buy_ratio и last.funding (SymbolState) или None."""

    def __init__(self, db: sqlite3.Connection, state_of=None, log=print):
        self.db, self.state_of, self.log = db, state_of, log
        db.execute(SCHEMA)
        try:
            db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_symbol_ts ON alerts(symbol, ts)")   # лента по монете за час — без перебора всех алертов
        except sqlite3.Error:
            pass                                                 # таблицы алертов нет (тесты, пустая база)
        db.commit()

    def _cards(self, symbol: str) -> list[tuple]:
        try:
            return [(r[0], r[1] or 0, r[2] or 0.0) for r in self.db.execute("SELECT name, bias, score FROM setups WHERE symbol=? AND active=1", (symbol,))]
        except sqlite3.Error:
            return []

    def cards(self, symbol: str, exclude: str = "") -> list[tuple]:
        """Действующие карточки монеты с направлением: [(название, стрелка, балл)], без карточки exclude (той, по которой сам вход).
        То же, что попадает в снимок как `cards`; нужно правилу «лонг только с попутной карточкой» (18.11)."""
        return [(n, b, s) for n, b, s in self._cards(symbol) if b and n != exclude]

    def _flow(self, symbol: str, now: float) -> list[tuple] | None:
        try:
            if self.db.execute("SELECT 1 FROM alerts WHERE kind='flow:burst' LIMIT 1").fetchone() is None:
                return None                                      # ленту не слушаем вовсе — «выносов не было» утверждать нельзя
            rows = self.db.execute("SELECT ts, kind, data FROM alerts WHERE symbol=? AND ts>=? AND kind IN ('flow:burst', 'flow:liq_cascade')",
                                   (symbol, now - HOUR)).fetchall()
        except sqlite3.Error:
            return None
        out = []
        for r in rows:
            try:
                side = str(json.loads(r[2] or "{}").get("side", "")).lower()
            except (TypeError, ValueError):
                side = ""
            out.append((r[0], r[1], side))
        return out

    def context(self, symbol: str, side: int, price: float, now: float, exclude: str = "") -> dict:
        try:
            st = self.state_of(symbol) if self.state_of else None
            last = getattr(st, "last", None)
            return entry_context(getattr(st, "bars", None), getattr(st, "oi_hist", None), getattr(last, "funding", None),
                                 getattr(st, "buy_ratio", None), price, side, now,
                                 cards=self._cards(symbol), flow=self._flow(symbol, now), exclude=exclude)
        except Exception as e:
            self.log(f"! журнал {symbol}: {type(e).__name__}: {str(e)[:80]}")
            return {}

    def snapshot(self, symbol: str, side: int, price: float, now: float, exclude: str = "", extra: dict | None = None) -> str:
        """JSON-снимок для колонки ctx сделки ('' — если собрать не удалось). extra — поля книги (например, размер разгона)."""
        ctx = self.context(symbol, side, price, now, exclude)
        if ctx:
            # режим рынка по 4-часовым свечам BTC (17.11, раздел 54 отчёта): только метка, чтобы потом оценивать книги по режимам
            btc = self.state_of("BTCUSDT") if self.state_of else None
            r = regime.current(getattr(btc, "bars", None), now) if btc is not None else None
            if r:
                ctx["regime"] = r
        if ctx and extra:
            ctx.update(extra)
        return json.dumps(ctx, ensure_ascii=False, separators=(",", ":")) if ctx else ""

    def skip(self, book: str, symbol: str, side: int, price: float, now: float, reason: str, setup: str = "",
             extra: dict | None = None) -> None:
        """Сигнал, который книга пропустила по правилу (reason: run | pressed | conflict | wild | turnover | thin | stale | creep | manual | wide | chase | reentry | noflip | nocard) — со
        снимком, чтобы потом посмотреть, что было бы с такой сделкой. extra — то, чего в снимке нет, а для такой проверки
        нужно: оборот монеты, края коридора, ATR."""
        try:
            snap = self.snapshot(symbol, side, price, now, exclude=setup, extra=extra)
            if not snap and extra:                               # снимок собрать не удалось — оставляем хотя бы поля книги
                snap = json.dumps(extra, ensure_ascii=False, separators=(",", ":"))
            self.db.execute("INSERT INTO paper_skips(ts, book, symbol, side, price, reason, setup, ctx) VALUES (?,?,?,?,?,?,?,?)",
                            (now, book, symbol, side, price, reason, setup, snap))
            self.db.commit()
        except Exception as e:
            self.log(f"! журнал пропусков {symbol}: {type(e).__name__}: {str(e)[:80]}")
