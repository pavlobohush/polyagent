"""Бумажная книга «разгон с ликвидациями лонгов» — проверка вперёд находки 01.12.2026.

Откуда гипотеза. В записи ликвидаций за 11.11–01.12 (отчёт reports/2026-12-01-issledovaniya.md, таблица
reports/2026-12-01-scripts/out/v4_pump_liqs.md): монета Binance выросла на 10% и больше за час; если за 30 минут до входа уже
были ликвидации лонгов на $5 тыс и больше, шорт на час дал +4.06% (63 случая; половины срока +3.81% и +4.27%), у остальных
374 разгонов — +0.38%. Те же ликвидации на 30–60 минут раньше не дают ничего (−1.39%): важен момент. Худшая сделка −28.6%.
Срез найден уже после просмотра таблиц, срок — 21 день, а на входах книг «Разгон» и «Всплеск часа» он не подтвердился,
поэтому это не правило, а гипотеза. Книга и журнал ниже нужны, чтобы проверить её на новых днях (автор 01.12).

Что записывается.
  журнал `liqp_events` — КАЖДЫЙ разгон, помеченный и нет: цена, рост, суммы ликвидаций, взяла ли его книга, цена через 1, 4 и
      24 часа и ход цены за первый час. Гипотеза — это разница между помеченными и остальными: без второй группы сравнивать
      не с чем, а результат одной книги разницу не показывает;
  книга `paper_liqp_*` (движок PaperScalp, как у «Разгона») — шорт только по помеченным, выход по времени через час: это тот
      же замер «шорт на час», что в расчёте. Стоп стоит как защита, цель далеко и за час обычно не достаётся.

Определение — как в расчёте. Условие «рост за window_min минут от rise» проверяется раз в step_s секунд: первый тик новой
пятиминутки — это закрытие прошлой свечи и открытие следующей, по которому в расчёте считался вход. Начало разгона —
проверка, на которой условие выполнено, а quiet_h часов до неё не выполнялось ни разу. Помечен разгон или нет, решается
только в этот момент и больше не пересматривается.

«Не выполнялось quiet_h часов» детектор знает сам, только если всё это время наблюдал монету без перерывов. После
перезапуска сканера (и после простоя) своей памяти у него нет, и тогда начало подтверждают пятиминутные свечи биржи
(`was_hot`): 01.12.2026, через полтора часа после перезапуска, без этой проверки в журнал как начала попали EUL и EVAA,
у которых условие выполнялось за час-два до того. Разгон, начавшийся раньше, чем детектор его увидел, пропускается; если
свечи получить не удалось — тоже: запись «не знаем» в журнал начал не идёт.

Ликвидации берутся из базы сборщика ленты той же биржи, что и цена монеты (`flow_binance_fut.db`, `flow.db`), — из того же
источника, что и в расчёте. Поток Binance занижен самой биржей (не больше одной ликвидации монеты в секунду), порог $5 тыс
подобран именно по такой записи. Если сборщик не работает, суммы неизвестны: разгон пишется в журнал без пометки, книга его
не берёт — ноль в этом случае значил бы «не знаем», а не «ликвидаций не было».
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

HOUR = 3600.0
FLOW_DB = {"binance_fut": "flow_binance_fut.db", "bybit": "flow.db"}   # где сборщик ленты хранит ликвидации биржи
HORIZONS = (("p1h", HOUR), ("p4h", 4 * HOUR), ("p24h", 24 * HOUR))
LATE_S = 300.0      # цену «через N часов» берём, только если тик пришёл не позже чем через 5 минут после срока
GAP_STEPS = 2       # больше стольких проверок подряд без оценки — наблюдение за монетой прервано, память детектора о ней неполна
TAKEN = {"yes": "вошла", "unmarked": "нет: ликвидаций лонгов мало", "nodata": "нет: запись ликвидаций не идёт",
         "venue": "нет: биржа не из списка книги", "busy": "нет: монета занята или сторона выключена"}


@dataclass
class LiqPumpParams:
    rise: float = 0.10                  # рост за window_min минут, не меньше
    window_min: int = 60
    quiet_h: float = 4.0                # перед началом разгона условие не выполнялось столько часов
    step_s: int = 300                   # условие проверяется раз в столько секунд (граница пятиминутки)
    liq_min: float = 5000.0             # ликвидации лонгов за liq_window_min минут до входа, $, не меньше
    liq_window_min: int = 30
    venues: tuple = ("binance_fut",)    # на каких биржах книга входит; журнал пишется по всем
    fresh_s: float = 1800.0             # запись ликвидаций жива, если последняя ликвидация в базе не старше стольких секунд


class LiqPump:
    """Начало разгона по каждой монете. last_hot — когда условие выполнялось последний раз (из журнала: начала разгонов за
    последние quiet_h часов), чтобы перезапуск сканера не давал второй сигнал по тому же разгону.

    Своей памяти детектору хватает, только пока он наблюдает монету без перерывов дольше quiet_h (см. cold). При confirm=True
    начало, за которое он поручиться не может, он возвращает, но не засчитывает: вызывающий спрашивает свечи биржи (was_hot)
    и сообщает итог в settle. Без confirm (расчёт по записи, где перерывов нет) остаётся простое правило: условие, выполненное
    на первой же проверке, — разгон, который уже шёл, его пропускаем."""

    def __init__(self, p: LiqPumpParams | None = None, last_hot: dict[str, float] | None = None, confirm: bool = False):
        self.p = p or LiqPumpParams()
        self.confirm = confirm
        self.hot: dict[str, float] = dict(last_hot or {})   # монета → когда условие выполнялось последний раз
        self.bucket: dict[str, int] = {}                    # монета → номер пятиминутки последней проверки
        self.seen: set[str] = set()                         # монеты, которые уже удалось оценить (есть час своей истории)
        self.since: dict[str, float] = {}                   # монета → с какого времени наблюдаем её без перерывов
        self.ok: dict[str, int] = {}                        # монета → номер пятиминутки последней проверки, на которой рост был известен
        # начал разгонов / из них помечено / не помечено / без записи ликвидаций / начались раньше, чем детектор их увидел /
        # начало не подтверждено: свечи биржи получить не удалось
        self.stats = {"pumps": 0, "marked": 0, "unmarked": 0, "nodata": 0, "late": 0, "unknown": 0}

    def due(self, symbol: str, now: float) -> bool:
        """Пора ли проверять монету: в этой пятиминутке её ещё не проверяли. Дешёвый вопрос на каждый тик — рост считают после него."""
        return self.bucket.get(symbol) != int(now // self.p.step_s)

    def cold(self, symbol: str, now: float) -> bool:
        """Своей памяти мало: монету наблюдаем без перерывов меньше quiet_h (перезапуск, простой, монета только что появилась),
        поэтому выполнялось ли условие раньше, детектор не знает."""
        return now - self.since.get(symbol, now) < self.p.quiet_h * HOUR

    def on_tick(self, symbol: str, rise: float | None, now: float) -> bool:
        """True — на этой проверке начался разгон. rise — рост цены за window_min минут (None — истории ещё нет).
        При confirm=True и cold() это начало ещё не подтверждено и не засчитано — см. settle."""
        b = int(now // self.p.step_s)
        if self.bucket.get(symbol) == b:
            return False
        self.bucket[symbol] = b
        if rise is None:
            return False
        ok = self.ok.get(symbol)
        if ok is None or b - ok > GAP_STEPS:
            self.since[symbol] = now                        # наблюдение началось — или началось заново после перерыва
        self.ok[symbol] = b
        self.seen.add(symbol)
        if rise < self.p.rise:
            return False
        prev = self.hot.get(symbol)
        self.hot[symbol] = now
        if prev is not None and now - prev < self.p.quiet_h * HOUR:
            return False                                    # тот же разгон продолжается
        if self.cold(symbol, now):
            if self.confirm:
                return True                                 # начало подтвердят свечи биржи; счёт — в settle
            if prev is None and self.since[symbol] == now:
                self.stats["late"] += 1                     # разгон уже шёл, когда появилась история: начало неизвестно
                return False
        self.stats["pumps"] += 1
        return True

    def settle(self, was: bool | None) -> None:
        """Итог проверки начала по свечам биржи: False — раньше условие не выполнялось, это начало; True — выполнялось, разгон
        начался раньше, чем детектор его увидел; None — узнать не удалось."""
        self.stats["unknown" if was is None else "late" if was else "pumps"] += 1

    def active(self, now: float) -> int:
        """У скольких монет условие выполнено сейчас (на последней или предпоследней проверке)."""
        return sum(1 for t in self.hot.values() if now - t < 2 * self.p.step_s)

    def note(self, marked: bool | None) -> None:
        self.stats["nodata" if marked is None else "marked" if marked else "unmarked"] += 1


def was_hot(bars, now: float, p: LiqPumpParams) -> bool | None:
    """Выполнялось ли условие разгона на прошлых проверках за quiet_h часов — по свечам биржи длиной step_s (по возрастанию,
    у каждой ts открытия, o и c; последняя может быть незакрытой). Цена на границе пятиминутки — закрытие свечи, которая на
    ней кончается (так считался расчёт), а если такой свечи нет — открытие следующей. Текущая проверка не в счёт: её решает
    детектор по своей цене; проверка ровно quiet_h назад — тоже (как и у детектора: тишина не короче quiet_h — уже новый
    разгон). Границы, для которых свечей нет (монета только что появилась на бирже), пропускаются — торгов не было, условия
    тоже. None — свечей нет или они не доходят до текущей пятиминутки: не знаем."""
    step = int(p.step_s)
    b = int(now // step) * step
    px: dict[int, float] = {}
    for x in bars or ():
        t = int(x.ts)
        if x.o and x.o > 0:
            px.setdefault(t, x.o)                           # открытие — только если предыдущей свечи нет
        if x.c and x.c > 0 and t + step <= b:               # закрытие незакрытой свечи — ещё не цена на границе
            px[t + step] = x.c
    if b not in px:
        return None
    w = int(p.window_min * 60)
    k = 1
    while k * step < p.quiet_h * HOUR:
        t = b - k * step
        a, z = px.get(t), px.get(t - w)
        if a and z and a / z - 1 >= p.rise:
            return True
        k += 1
    return False


def liq_sums(db_path, symbol: str, t0: float, t1: float, now: float | None = None, fresh_s: float = 1800.0) -> tuple[float, float] | None:
    """(ликвидации лонгов, ликвидации шортов), $, по монете за [t0, t1) из базы сборщика ленты. None — записи нет: базы нет,
    она не читается или последняя ликвидация в ней (по любой монете) старше fresh_s секунд — значит, сборщик не работает."""
    p = Path(db_path)
    if not p.exists():
        return None
    try:
        db = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        # самая свежая из последних записанных строк: сборщик пишет пачками раз в 5 секунд, внутри пачки порядок по монетам, не по времени
        last = db.execute("SELECT MAX(ts) FROM (SELECT ts FROM liqs ORDER BY id DESC LIMIT 50)").fetchone()
        if not last or last[0] is None or (t1 if now is None else now) - last[0] > fresh_s:
            return None
        lo = sh = 0.0
        for side, usd in db.execute("SELECT side, SUM(usd) FROM liqs WHERE symbol=? AND ts>=? AND ts<? GROUP BY side", (symbol, t0, t1)):
            if side == "long":
                lo += usd or 0.0
            elif side == "short":
                sh += usd or 0.0
        return lo, sh
    except sqlite3.Error:
        return None
    finally:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS liqp_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, venue TEXT, price REAL, r60 REAL,
  liq_long REAL, liq_short REAL, marked INTEGER, taken TEXT, turnover REAL, p1h REAL, p4h REAL, p24h REAL, hi1h REAL, lo1h REAL);
CREATE INDEX IF NOT EXISTS liqp_events_ts ON liqp_events(ts);
"""


class LiqPumpLog:
    """Журнал разгонов и их исходов в market.db. Исходы дописываются по тикам: цена через 1, 4 и 24 часа (если сканер в этот
    момент работал) и хай и лой первого часа (если сканер не перезапускался внутри него). Всё, что не удалось записать,
    остаётся пустым — время и цена события в журнале есть, и исход можно досчитать по свечам биржи."""

    def __init__(self, db, now: float | None = None):
        self.db = db
        db.executescript(SCHEMA)
        self.pending: dict[str, list[dict]] = {}            # монета → события, у которых ещё не все исходы записаны
        now = time.time() if now is None else now
        for r in db.execute("SELECT id, ts, symbol, price, p1h, p4h, p24h FROM liqp_events WHERE ts > ? AND "
                            "(p1h IS NULL OR p4h IS NULL OR p24h IS NULL) ORDER BY id", (now - 24 * HOUR - LATE_S,)):
            done = {k for k, v in zip(("p1h", "p4h", "p24h"), (r[4], r[5], r[6])) if v is not None}
            self.pending.setdefault(r[2], []).append({"id": r[0], "ts": r[1], "price": r[3], "hi": None, "lo": None, "gap": True, "done": done})

    def last_hot(self, now: float, quiet_h: float) -> dict[str, float]:
        """Начала разгонов за последние quiet_h часов — затравка детектору после перезапуска."""
        return {r[0]: r[1] for r in self.db.execute("SELECT symbol, MAX(ts) FROM liqp_events WHERE ts > ? GROUP BY symbol", (now - quiet_h * HOUR,))}

    def add(self, ts: float, symbol: str, venue: str, price: float, r60: float, liq: tuple[float, float] | None, marked: bool | None,
            taken: str, turnover: float = 0.0) -> int:
        cur = self.db.execute("INSERT INTO liqp_events(ts, symbol, venue, price, r60, liq_long, liq_short, marked, taken, turnover) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (ts, symbol, venue, price, r60, liq[0] if liq else None, liq[1] if liq else None,
                               None if marked is None else int(bool(marked)), taken, turnover))
        self.db.commit()
        self.pending.setdefault(symbol, []).append({"id": cur.lastrowid, "ts": ts, "price": price, "hi": price, "lo": price, "gap": False, "done": set()})
        return cur.lastrowid

    def on_tick(self, symbol: str, price: float, now: float) -> None:
        """Тик монеты, у которой есть незакрытые события: хай и лой первого часа и цены на сроках."""
        evs = self.pending.get(symbol)
        if not evs or not price or price <= 0:
            return
        changed = False
        for ev in evs:
            age = now - ev["ts"]
            if age <= HOUR and not ev["gap"]:
                ev["hi"], ev["lo"] = max(ev["hi"], price), min(ev["lo"], price)
            for key, h in HORIZONS:
                if key in ev["done"] or age < h:
                    continue
                ev["done"].add(key)
                if age - h > LATE_S:                         # срок прошёл, пока сканер не работал: цену на сроке не знаем
                    continue
                self.db.execute(f"UPDATE liqp_events SET {key}=? WHERE id=?", (price, ev["id"]))
                if key == "p1h" and not ev["gap"]:
                    self.db.execute("UPDATE liqp_events SET hi1h=?, lo1h=? WHERE id=?", (ev["hi"], ev["lo"], ev["id"]))
                changed = True
        if changed:
            self.db.commit()
        left = [ev for ev in evs if len(ev["done"]) < len(HORIZONS)]
        if left:
            self.pending[symbol] = left
        else:
            del self.pending[symbol]

    def rows(self, limit: int = 60) -> list[dict]:
        """Последние события для дашборда, новые сверху. s1h, s4h, s24h — итог шорта от цены события (плюс — цена упала);
        worst1h — худший ход против шорта за первый час."""
        out = []
        for r in self.db.execute("SELECT id, ts, symbol, venue, price, r60, liq_long, liq_short, marked, taken, turnover, p1h, p4h, p24h, hi1h, lo1h "
                                 "FROM liqp_events ORDER BY id DESC LIMIT ?", (limit,)):
            price = r[4] or 0.0
            short = lambda p: None if (p is None or not price) else -(p / price - 1)   # noqa: E731
            out.append({"id": r[0], "ts": r[1], "symbol": r[2], "venue": r[3], "price": price, "r60": r[5], "liq_long": r[6], "liq_short": r[7],
                        "marked": None if r[8] is None else bool(r[8]), "taken": r[9], "taken_text": TAKEN.get(r[9], r[9] or ""),
                        "turnover": r[10], "s1h": short(r[11]), "s4h": short(r[12]), "s24h": short(r[13]),
                        "worst1h": None if (r[14] is None or not price) else r[14] / price - 1})
        return out

    def compare(self, venues=None) -> dict:
        """Проверка гипотезы: помеченные разгоны против остальных — сколько событий и средний итог шорта на 1, 4 и 24 часа
        (только по событиям, у которых цена на сроке записана). Ключи: marked, unmarked, nodata. venues — считать только
        эти биржи: расчёт, с которым сравниваем, сделан по монетам Binance."""
        acc = {"marked": {}, "unmarked": {}, "nodata": {}}
        n = {"marked": 0, "unmarked": 0, "nodata": 0}
        for marked, price, p1, p4, p24, venue in self.db.execute("SELECT marked, price, p1h, p4h, p24h, venue FROM liqp_events"):
            if venues is not None and venue not in venues:
                continue
            g = "nodata" if marked is None else "marked" if marked else "unmarked"
            n[g] += 1
            if not price:
                continue
            for key, p in (("s1h", p1), ("s4h", p4), ("s24h", p24)):
                if p is not None:
                    acc[g].setdefault(key, []).append(-(p / price - 1))
        out = {}
        for g in acc:
            row = {"n": n[g]}
            for key in ("s1h", "s4h", "s24h"):
                v = acc[g].get(key, [])
                row[key] = {"n": len(v), "mean": sum(v) / len(v) if v else None, "wins": sum(1 for x in v if x > 0)}
            out[g] = row
        return out
