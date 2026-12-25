"""Седьмая бумажная книга (01.12): «разгон с ликвидациями лонгов» — проверка вперёд находки из записи ликвидаций."""
import queue
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.liq_pump import FLOW_DB, HOUR, LiqPump, LiqPumpLog, LiqPumpParams, liq_sums, was_hot  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_archive import BOOKS  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.scanner import Sample, Scanner, SymbolState  # noqa: E402

T0 = 1_800_000_000.0 // 300 * 300          # граница пятиминутки
QUIET = lambda *a, **k: None  # noqa: E731


class Detector(unittest.TestCase):
    def test_start_of_a_pump_is_the_first_check_where_the_rise_is_reached(self):
        d = LiqPump()
        self.assertFalse(d.on_tick("AUSDT", None, T0))                 # своей истории за час ещё нет
        self.assertNotIn("AUSDT", d.seen)
        self.assertFalse(d.on_tick("AUSDT", 0.03, T0 + 300))           # оценили: роста нет
        self.assertTrue(d.on_tick("AUSDT", 0.11, T0 + 600))            # +11% за час — начало разгона
        self.assertFalse(d.on_tick("AUSDT", 0.14, T0 + 900))           # разгон продолжается — второго сигнала нет
        self.assertEqual(d.stats["pumps"], 1)

    def test_checked_once_per_five_minutes(self):
        d = LiqPump()
        self.assertTrue(d.due("AUSDT", T0))
        d.on_tick("AUSDT", 0.02, T0)
        self.assertFalse(d.due("AUSDT", T0 + 5))                       # в этой пятиминутке монета уже проверена — рост заново не считаем
        self.assertTrue(d.due("AUSDT", T0 + 300))
        self.assertFalse(d.on_tick("AUSDT", 0.12, T0 + 5))             # та же пятиминутка: рост внутри свечи не считается...
        self.assertFalse(d.on_tick("AUSDT", 0.12, T0 + 295))
        self.assertTrue(d.on_tick("AUSDT", 0.12, T0 + 300))            # ...считается на её закрытии — первом тике следующей

    def test_rise_inside_a_candle_that_is_gone_by_its_close_is_not_a_pump(self):
        d = LiqPump()
        d.on_tick("AUSDT", 0.02, T0)
        d.on_tick("AUSDT", 0.13, T0 + 100)                             # вынос внутри свечи
        self.assertFalse(d.on_tick("AUSDT", 0.06, T0 + 300))           # к закрытию отдали
        self.assertEqual(d.stats["pumps"], 0)

    def test_same_pump_is_not_taken_again_until_four_quiet_hours_pass(self):
        d = LiqPump()
        d.on_tick("AUSDT", 0.0, T0)
        self.assertTrue(d.on_tick("AUSDT", 0.12, T0 + 300))
        self.assertFalse(d.on_tick("AUSDT", 0.04, T0 + 600))           # остыла
        self.assertFalse(d.on_tick("AUSDT", 0.11, T0 + 3 * HOUR))      # снова +11% через три часа — это тот же разгон
        self.assertFalse(d.on_tick("AUSDT", 0.11, T0 + 6 * HOUR))      # и через шесть: тихих часов после прошлого раза было только три
        self.assertTrue(d.on_tick("AUSDT", 0.11, T0 + 10 * HOUR + 300))   # четыре тихих часа прошли — новый разгон
        self.assertEqual(d.stats["pumps"], 2)

    def test_pump_already_running_at_the_first_check_is_skipped(self):
        d = LiqPump()
        self.assertFalse(d.on_tick("AUSDT", 0.15, T0))                 # первая оценка после старта — рост уже есть: когда начался, неизвестно
        self.assertEqual((d.stats["late"], d.stats["pumps"]), (1, 0))
        self.assertFalse(d.on_tick("AUSDT", 0.16, T0 + 300))
        self.assertTrue(d.on_tick("AUSDT", 0.12, T0 + 5 * HOUR))       # следующий разгон этой монеты берём как обычно

    def test_restart_does_not_repeat_the_signal(self):
        d = LiqPump(last_hot={"AUSDT": T0 - 1800})                     # начало разгона записано в журнал полчаса назад
        self.assertFalse(d.on_tick("AUSDT", 0.15, T0 + 3600))          # после перезапуска и часа истории рост ещё есть — тот же разгон
        self.assertEqual((d.stats["late"], d.stats["pumps"]), (0, 0))

    def test_marks_are_counted(self):
        d = LiqPump()
        for m in (True, False, False, None):
            d.note(m)
        self.assertEqual((d.stats["marked"], d.stats["unmarked"], d.stats["nodata"]), (1, 2, 1))
        d.hot = {"A": T0 - 100, "B": T0 - 5000}
        self.assertEqual(d.active(T0), 1)

    def test_pump_running_after_a_break_in_watching_is_skipped_too(self):
        d = LiqPump()
        for k in range(3):
            d.on_tick("AUSDT", 0.01, T0 + 300 * k)
        self.assertFalse(d.on_tick("AUSDT", 0.15, T0 + 2 * HOUR))      # два часа проверок не было, рост уже есть: когда начался, неизвестно
        self.assertEqual((d.stats["late"], d.stats["pumps"]), (1, 0))


class Confirm(unittest.TestCase):
    """Начало, за которое детектор не может поручиться своей памятью (01.12: EUL и EVAA через полтора часа после перезапуска)."""

    def test_after_a_restart_the_start_is_left_to_the_candles(self):
        d = LiqPump(confirm=True)
        self.assertTrue(d.cold("AUSDT", T0))                           # монету ещё не наблюдали
        self.assertTrue(d.on_tick("AUSDT", 0.15, T0))                  # первая оценка, рост уже есть: начало ли это — скажут свечи биржи
        self.assertEqual((d.stats["pumps"], d.stats["late"]), (0, 0))  # пока не засчитано
        d.settle(True)                                                 # по свечам такой рост уже был
        self.assertEqual((d.stats["pumps"], d.stats["late"], d.stats["unknown"]), (0, 1, 0))
        self.assertFalse(d.on_tick("AUSDT", 0.16, T0 + 300))           # дальше это тот же разгон
        d.settle(False)
        d.settle(None)
        self.assertEqual((d.stats["pumps"], d.stats["late"], d.stats["unknown"]), (1, 1, 1))

    def test_quiet_first_check_does_not_vouch_for_the_hours_before_it(self):
        d = LiqPump(confirm=True)
        for k in range(6):                                             # полчаса тихих проверок после перезапуска
            self.assertFalse(d.on_tick("AUSDT", 0.03, T0 + 300 * k))
        self.assertTrue(d.on_tick("AUSDT", 0.12, T0 + 1800))
        self.assertTrue(d.cold("AUSDT", T0 + 1800))                    # наблюдаем полчаса из нужных четырёх часов
        self.assertEqual(d.stats["pumps"], 0)

    def test_four_hours_of_unbroken_watching_are_enough(self):
        d = LiqPump(confirm=True)
        for k in range(48):                                            # проверки раз в пять минут, четыре часа без перерыва
            self.assertFalse(d.on_tick("AUSDT", 0.01, T0 + 300 * k))
        t = T0 + 300 * 48
        self.assertFalse(d.cold("AUSDT", t))
        self.assertTrue(d.on_tick("AUSDT", 0.12, t))
        self.assertEqual(d.stats["pumps"], 1)                          # засчитано сразу, свечи не нужны

    def test_a_break_in_watching_makes_the_memory_incomplete_again(self):
        d = LiqPump(confirm=True)
        for k in range(60):
            d.on_tick("AUSDT", 0.01, T0 + 300 * k)
        t = T0 + 300 * 59
        d.on_tick("AUSDT", None, t + 300)                              # одна проверка без оценки — ещё не перерыв
        d.on_tick("AUSDT", 0.01, t + 600)
        self.assertFalse(d.cold("AUSDT", t + 600))
        self.assertTrue(d.on_tick("AUSDT", 0.12, t + 600 + HOUR))      # час проверок не было (простой): что было в этот час, детектор не видел
        self.assertTrue(d.cold("AUSDT", t + 600 + HOUR))
        self.assertEqual(d.stats["pumps"], 0)

    def test_journal_seed_older_than_the_quiet_period_does_not_vouch(self):
        d = LiqPump(last_hot={"AUSDT": T0 - 5 * HOUR}, confirm=True)   # в журнале — начало пять часов назад; сколько разгон длился, журнал не знает
        self.assertTrue(d.on_tick("AUSDT", 0.15, T0))
        self.assertTrue(d.cold("AUSDT", T0))
        self.assertEqual(d.stats["pumps"], 0)


def bars5(t_last: float, opens) -> list:
    """Пятиминутки биржи: последняя открывается в t_last; opens — цены открытия по возрастанию времени, закрытие — открытие следующей."""
    n = len(opens)
    return [SimpleNamespace(ts=t_last - 300 * (n - 1 - i), o=o, c=opens[i + 1] if i + 1 < n else o) for i, o in enumerate(opens)]


class WasHot(unittest.TestCase):
    P = LiqPumpParams()

    def test_quiet_history_is_a_start(self):
        self.assertIs(was_hot(bars5(T0, [1.0] * 62), T0 + 2, self.P), False)

    def test_rise_two_hours_ago_means_the_pump_started_earlier(self):
        px = [1.0] * 62
        px[30:40] = [1.12] * 10                                        # два с половиной часа назад цена была на 12% выше, чем за час до того
        self.assertIs(was_hot(bars5(T0, px), T0 + 2, self.P), True)

    def test_rise_on_the_current_check_is_not_counted(self):
        self.assertIs(was_hot(bars5(T0, [1.0] * 61 + [1.15]), T0 + 2, self.P), False)   # текущую проверку решает детектор по своей цене

    def test_only_the_quiet_period_is_looked_at(self):
        px = [1.0] * 62
        px[13] = 1.13                                                  # ровно четыре часа назад — как у детектора, уже не в счёт
        self.assertIs(was_hot(bars5(T0, px), T0 + 2, self.P), False)
        px[14] = 1.13                                                  # три часа пятьдесят пять минут назад
        self.assertIs(was_hot(bars5(T0, px), T0 + 2, self.P), True)

    def test_no_or_stale_candles_is_unknown(self):
        self.assertIsNone(was_hot([], T0 + 2, self.P))
        self.assertIsNone(was_hot(None, T0 + 2, self.P))
        self.assertIsNone(was_hot(bars5(T0 - 600, [1.0] * 62), T0 + 2, self.P))         # последняя свеча открылась десять минут назад
        self.assertIs(was_hot(bars5(T0 - 300, [1.0] * 62), T0 + 2, self.P), False)      # текущей свечи ещё нет: цена на границе — закрытие прошлой

    def test_new_listing_with_short_history(self):
        self.assertIs(was_hot(bars5(T0, [1.0] * 8), T0 + 2, self.P), False)             # монета торгуется сорок минут: условия раньше быть не могло
        self.assertIs(was_hot(bars5(T0, [1.0] * 14 + [1.2] * 6), T0 + 2, self.P), True)


class Rise(unittest.TestCase):
    """Рост за час по своей поминутной истории: с дырой в истории (простой) оценки нет."""

    def coin(self, skip=()):
        st = SymbolState("AUSDT")
        for i in range(71):                                            # точка в конце каждой минуты, 70 минут
            if i not in skip:
                st.minutes.append(Sample(T0 + 60 * i + 55, 1.0, 0.0))
        st.last = SimpleNamespace(last=1.12)
        return st

    def test_whole_history(self):
        self.assertAlmostEqual(self.coin().ret_strict(60), 0.12)

    def test_one_lost_minute_is_tolerated(self):
        self.assertAlmostEqual(self.coin(skip={10}).ret_strict(60), 0.12)

    def test_hole_in_the_history_gives_no_estimate(self):
        st = self.coin(skip=set(range(6, 66)))                         # час без точек: ноутбук спал
        self.assertAlmostEqual(st.ret(60), 0.12)                       # обычная оценка сравнила бы с точкой до дыры — это ход за 65 минут и больше
        self.assertIsNone(st.ret_strict(60))


def flow_db(folder: Path, venue: str, rows) -> Path:
    p = folder / FLOW_DB[venue]
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE IF NOT EXISTS liqs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, side TEXT, price REAL, usd REAL)")
    db.execute("CREATE INDEX IF NOT EXISTS liqs_ts ON liqs(symbol, ts)")
    db.executemany("INSERT INTO liqs(ts, symbol, side, price, usd) VALUES (?,?,?,?,?)", rows)
    db.commit()
    db.close()
    return p


class Sums(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_longs_and_shorts_inside_the_window(self):
        p = flow_db(self.dir, "binance_fut", [(T0 - 2000, "AUSDT", "long", 1.0, 9000.0),      # раньше окна
                                             (T0 - 1700, "AUSDT", "long", 1.0, 3000.0), (T0 - 60, "AUSDT", "long", 1.0, 2500.0),
                                             (T0 - 900, "AUSDT", "short", 1.0, 700.0), (T0 - 30, "BUSDT", "long", 1.0, 50000.0)])
        self.assertEqual(liq_sums(p, "AUSDT", T0 - 1800, T0, now=T0), (5500.0, 700.0))
        self.assertEqual(liq_sums(p, "CUSDT", T0 - 1800, T0, now=T0), (0.0, 0.0))             # запись идёт, по этой монете ликвидаций не было

    def test_no_recording_is_not_zero(self):
        self.assertIsNone(liq_sums(self.dir / "нет_такой.db", "AUSDT", T0 - 1800, T0, now=T0))
        p = flow_db(self.dir, "bybit", [(T0 - 7200, "AUSDT", "long", 1.0, 9000.0)])
        self.assertIsNone(liq_sums(p, "AUSDT", T0 - 1800, T0, now=T0))                        # последняя ликвидация в базе два часа назад: сборщик стоит
        self.assertEqual(liq_sums(p, "AUSDT", T0 - 9000, T0, now=T0, fresh_s=3 * HOUR), (9000.0, 0.0))
        empty = flow_db(self.dir, "binance_fut", [])
        self.assertIsNone(liq_sums(empty, "AUSDT", T0 - 1800, T0, now=T0))                    # пустая база — тоже «не знаем»


class Log(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")

    def test_outcomes_are_filled_by_ticks(self):
        log = LiqPumpLog(self.db, now=T0)
        log.add(T0, "AUSDT", "binance_fut", 2.0, 0.12, (8000.0, 100.0), True, "yes", 5e6)
        log.on_tick("AUSDT", 2.2, T0 + 600)                            # ход против шорта
        log.on_tick("AUSDT", 1.8, T0 + 3000)
        log.on_tick("AUSDT", 1.9, T0 + 3601)                           # час прошёл
        row = self.db.execute("SELECT p1h, hi1h, lo1h, p4h FROM liqp_events").fetchone()
        self.assertEqual(tuple(row), (1.9, 2.2, 1.8, None))
        log.on_tick("AUSDT", 3.0, T0 + 2 * HOUR)                       # после первого часа хай и лой уже не меняются
        log.on_tick("AUSDT", 1.7, T0 + 4 * HOUR + 10)
        self.assertIn("AUSDT", log.pending)
        log.on_tick("AUSDT", 1.5, T0 + 24 * HOUR + 4)
        row = self.db.execute("SELECT p1h, hi1h, lo1h, p4h, p24h FROM liqp_events").fetchone()
        self.assertEqual(tuple(row), (1.9, 2.2, 1.8, 1.7, 1.5))
        self.assertNotIn("AUSDT", log.pending)                         # все исходы записаны — больше не следим
        r, = log.rows()
        self.assertEqual((r["symbol"], r["marked"], r["taken"], r["taken_text"]), ("AUSDT", True, "yes", "вошла"))
        self.assertAlmostEqual(r["s1h"], 0.05)                         # шорт от 2.0 до 1.9: +5%
        self.assertAlmostEqual(r["s24h"], 0.25)
        self.assertAlmostEqual(r["worst1h"], 0.10)

    def test_price_is_not_invented_when_the_scanner_was_down_at_the_horizon(self):
        log = LiqPumpLog(self.db, now=T0)
        log.add(T0, "AUSDT", "binance_fut", 2.0, 0.12, (0.0, 0.0), False, "unmarked")
        log.on_tick("AUSDT", 1.6, T0 + HOUR + 900)                     # первый тик через 15 минут после срока — цену «через час» не знаем
        self.assertIsNone(self.db.execute("SELECT p1h FROM liqp_events").fetchone()[0])
        log.on_tick("AUSDT", 1.7, T0 + 4 * HOUR + 100)                 # а на следующем сроке сканер работал
        self.assertEqual(self.db.execute("SELECT p4h FROM liqp_events").fetchone()[0], 1.7)

    def test_pending_events_survive_a_restart_without_the_first_hour_range(self):
        log = LiqPumpLog(self.db, now=T0)
        log.add(T0, "AUSDT", "binance_fut", 2.0, 0.12, None, None, "nodata")
        log.on_tick("AUSDT", 2.4, T0 + 300)
        again = LiqPumpLog(self.db, now=T0 + 1200)                     # перезапуск через 20 минут
        self.assertEqual(len(again.pending["AUSDT"]), 1)
        again.on_tick("AUSDT", 2.1, T0 + 3600)
        row = self.db.execute("SELECT p1h, hi1h, lo1h, liq_long, marked FROM liqp_events").fetchone()
        self.assertEqual(tuple(row), (2.1, None, None, None, None))    # цена на сроке есть, хай и лой часа — нет: часть часа сканер не видел
        self.assertEqual(again.rows()[0]["marked"], None)
        self.assertEqual(LiqPumpLog(self.db, now=T0 + 26 * HOUR).pending, {})   # старше суток — уже не досчитываем

    def test_compare_marked_against_the_rest(self):
        log = LiqPumpLog(self.db, now=T0)
        for k, (marked, p1) in enumerate(((True, 1.8), (True, 2.1), (False, 2.0), (False, 2.2), (None, 1.0))):
            log.add(T0 + k, f"C{k}USDT", "binance_fut", 2.0, 0.12, None if marked is None else (6000.0 if marked else 0.0, 0.0), marked,
                    "yes" if marked else "unmarked")
            log.on_tick(f"C{k}USDT", p1, T0 + k + HOUR)
        c = log.compare()
        self.assertEqual((c["marked"]["n"], c["unmarked"]["n"], c["nodata"]["n"]), (2, 2, 1))
        self.assertAlmostEqual(c["marked"]["s1h"]["mean"], (0.10 - 0.05) / 2)
        self.assertAlmostEqual(c["unmarked"]["s1h"]["mean"], (0.0 - 0.10) / 2)
        self.assertEqual((c["marked"]["s1h"]["wins"], c["marked"]["s4h"]["n"], c["marked"]["s4h"]["mean"]), (1, 0, None))

    def test_compare_only_the_venues_of_the_book(self):
        log = LiqPumpLog(self.db, now=T0)
        log.add(T0, "AUSDT", "binance_fut", 2.0, 0.12, (6000.0, 0.0), True, "yes")
        log.add(T0, "YUSDT", "bybit", 2.0, 0.12, (9000.0, 0.0), True, "venue")
        self.assertEqual(log.compare()["marked"]["n"], 2)
        self.assertEqual(log.compare(("binance_fut",))["marked"]["n"], 1)   # расчёт, с которым сравниваем, — по монетам Binance

    def test_last_hot_for_the_detector(self):
        log = LiqPumpLog(self.db, now=T0)
        log.add(T0 - 5 * HOUR, "OLDUSDT", "bybit", 1.0, 0.2, None, None, "nodata")
        log.add(T0 - 1 * HOUR, "NEWUSDT", "bybit", 1.0, 0.2, None, None, "nodata")
        self.assertEqual(log.last_hot(T0, 4.0), {"NEWUSDT": T0 - HOUR})


class Recorder:
    def __init__(self, take=True):
        self.calls, self.positions, self.trades, self.take = [], {}, [], take

    def on_signal(self, symbol, name, side, price, now, **kw):
        self.calls.append((symbol, name, side, price, now, kw))
        return SimpleNamespace(symbol=symbol) if self.take else None


def scanner(folder: Path, venues=("binance_fut",)):
    sc = Scanner.__new__(Scanner)
    sc.log, sc.lock, sc.symbols = QUIET, threading.Lock(), {}
    sc.tradfi = {"SOXLUSDT"}
    sc.api = SimpleNamespace(venue=lambda s: "bybit" if s.startswith("Y") else "binance_fut")
    sc.db = sqlite3.connect(":memory:")
    sc.liqp = LiqPump(LiqPumpParams(venues=venues))
    sc.liqp_log = LiqPumpLog(sc.db, now=T0)
    sc.paper_liqp = Recorder()
    return sc


def coin(symbol: str, rise, calls=None):
    def ret(minutes):
        if calls is not None:
            calls.append(minutes)
        return rise
    return SimpleNamespace(symbol=symbol, bars=[], ret=ret, ret_strict=ret)


def pump(sc, symbol: str, now: float, price: float = 2.0, rise: float = 0.12):
    """Две проверки: тихая и с ростом — начало разгона на второй."""
    sc._liq_pump(coin(symbol, 0.01), SimpleNamespace(last=price, turnover24h=7e6), now - 300)
    sc._liq_pump(coin(symbol, rise), SimpleNamespace(last=price, turnover24h=7e6), now)


class InScanner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old = config.PAPER_LIQP_FLOW_DIR
        config.PAPER_LIQP_FLOW_DIR = str(self.dir)
        self.now = T0 + 3 * HOUR
        flow_db(self.dir, "binance_fut", [(self.now - 1200, "AUSDT", "long", 2.0, 4000.0), (self.now - 300, "AUSDT", "long", 2.0, 2500.0),
                                          (self.now - 100, "AUSDT", "short", 2.0, 900.0),
                                          (self.now - 400, "BUSDT", "long", 2.0, 1200.0), (self.now - 200, "BUSDT", "short", 2.0, 30000.0),
                                          (self.now - 2500, "CUSDT", "long", 2.0, 80000.0)])       # у C ликвидации были, но раньше окна
        flow_db(self.dir, "bybit", [(self.now - 500, "YAUSDT", "long", 2.0, 20000.0)])

    def tearDown(self):
        config.PAPER_LIQP_FLOW_DIR = self.old
        self.tmp.cleanup()

    def row(self, sc, symbol):
        return tuple(sc.db.execute("SELECT venue, price, liq_long, liq_short, marked, taken FROM liqp_events WHERE symbol=?", (symbol,)).fetchone())

    def test_marked_pump_goes_to_the_book_and_to_the_journal(self):
        sc = scanner(self.dir)
        pump(sc, "AUSDT", self.now)
        (sym, name, side, price, ts, kw), = sc.paper_liqp.calls
        self.assertEqual((sym, name, side, price, ts), ("AUSDT", "разгон с ликвидациями", -1, 2.0, self.now))
        self.assertEqual(kw["extra"]["liqp"], {"r60": 0.12, "liq_long": 6500, "liq_short": 900, "venue": "binance_fut"})
        self.assertIn("ликвидировано лонгов на $6.5 тыс", kw["note"])
        self.assertEqual(self.row(sc, "AUSDT"), ("binance_fut", 2.0, 6500.0, 900.0, 1, "yes"))
        self.assertEqual((sc.liqp.stats["pumps"], sc.liqp.stats["marked"]), (1, 1))

    def test_unmarked_pump_is_only_journaled(self):
        sc = scanner(self.dir)
        logged = []
        sc.log = logged.append
        pump(sc, "BUSDT", self.now)                                    # лонгов ликвидировали на $1.2 тыс — мало; шортов много, но это не признак
        pump(sc, "CUSDT", self.now)                                    # ликвидации лонгов были 40 минут назад — вне окна
        self.assertEqual(sc.paper_liqp.calls, [])
        self.assertEqual(self.row(sc, "BUSDT"), ("binance_fut", 2.0, 1200.0, 30000.0, 0, "unmarked"))
        self.assertEqual(self.row(sc, "CUSDT"), ("binance_fut", 2.0, 0.0, 0.0, 0, "unmarked"))
        self.assertEqual(sc.liqp.stats["unmarked"], 2)
        self.assertEqual(len(logged), 2)
        self.assertIn("в журнал, без входа", logged[0])

    def test_without_liquidation_recording_the_pump_is_not_marked_at_all(self):
        sc = scanner(self.dir)
        (self.dir / FLOW_DB["binance_fut"]).unlink()                   # сборщик Binance не работает
        pump(sc, "AUSDT", self.now)
        self.assertEqual(sc.paper_liqp.calls, [])
        self.assertEqual(self.row(sc, "AUSDT"), ("binance_fut", 2.0, None, None, None, "nodata"))
        self.assertEqual(sc.liqp.stats["nodata"], 1)

    def test_coin_the_recorder_does_not_listen_to_is_not_marked_as_quiet(self):
        sc = scanner(self.dir)
        sc.flows = {"binance_fut": SimpleNamespace(trades={"BUSDT": object()})}   # сборщик Binance работает, но ленту AUSDT не слушает
        pump(sc, "AUSDT", self.now)
        pump(sc, "BUSDT", self.now)
        self.assertEqual(self.row(sc, "AUSDT")[2:], (None, None, None, "nodata"))  # её ликвидаций в базе быть не может — «не знаем»
        self.assertEqual(self.row(sc, "BUSDT")[-1], "unmarked")

    def test_book_enters_only_on_its_venues_but_the_journal_takes_all(self):
        sc = scanner(self.dir)
        pump(sc, "YAUSDT", self.now)                                   # монета Bybit: помечена, но книга входит только на Binance
        self.assertEqual(sc.paper_liqp.calls, [])
        self.assertEqual(self.row(sc, "YAUSDT"), ("bybit", 2.0, 20000.0, 0.0, 1, "venue"))
        both = scanner(self.dir, venues=("binance_fut", "bybit"))
        pump(both, "YAUSDT", self.now)
        self.assertEqual(len(both.paper_liqp.calls), 1)
        self.assertEqual(self.row(both, "YAUSDT")[-1], "yes")

    def test_busy_coin_is_journaled_as_not_taken(self):
        sc = scanner(self.dir)
        sc.paper_liqp = Recorder(take=False)                           # книга не открыла позицию (монета занята или шорты выключены кнопкой)
        pump(sc, "AUSDT", self.now)
        self.assertEqual(self.row(sc, "AUSDT")[-2:], (1, "busy"))

    def test_stock_tokens_and_missing_token_list(self):
        sc = scanner(self.dir)
        pump(sc, "SOXLUSDT", self.now)                                 # токен акций
        sc.tradfi = set()                                              # разметка Bybit ещё не загружена — вслепую не пишем
        pump(sc, "AUSDT", self.now)
        self.assertEqual(sc.db.execute("SELECT COUNT(*) FROM liqp_events").fetchone()[0], 0)
        self.assertEqual(sc.liqp.seen, set())

    def test_liquidation_window_follows_the_exchange_clock(self):
        """Часы ноутбука отстают от биржи (27.11 — на 34 с): ликвидации последних секунд стоят в базе «в будущем»."""
        flow_db(self.dir, "binance_fut", [(self.now + 20, "DUSDT", "long", 2.0, 7000.0)])   # по часам биржи — 10 секунд назад
        lag = scanner(self.dir)
        lag.api.clock_offset = 30.0
        pump(lag, "DUSDT", self.now)
        self.assertEqual(self.row(lag, "DUSDT")[2:], (7000.0, 0.0, 1, "yes"))
        self.assertEqual(lag.db.execute("SELECT ts FROM liqp_events").fetchone()[0], self.now)   # в журнале — время ноутбука, как у остальных книг
        plain = scanner(self.dir)                                                           # без поправки эта ликвидация в окно не попала бы
        pump(plain, "DUSDT", self.now)
        self.assertEqual(self.row(plain, "DUSDT")[2:], (0.0, 0.0, 0, "unmarked"))

    def test_rise_is_computed_once_per_five_minutes_not_on_every_tick(self):
        sc = scanner(self.dir)
        calls = []
        st = coin("AUSDT", 0.01, calls)
        for k in range(0, 300, 5):                                     # минута за минутой, тик раз в 5 секунд — одна пятиминутка
            sc._liq_pump(st, SimpleNamespace(last=2.0, turnover24h=7e6), self.now + k)
        self.assertEqual(calls, [60])                                  # рост за 60 минут посчитан один раз

    def test_no_history_no_signal(self):
        sc = scanner(self.dir)
        sc._liq_pump(coin("AUSDT", None), SimpleNamespace(last=2.0, turnover24h=7e6), self.now)   # первый час после старта: хода за час ещё нет
        self.assertEqual(sc.db.execute("SELECT COUNT(*) FROM liqp_events").fetchone()[0], 0)

    def test_failure_does_not_stop_the_tick_and_is_logged_once_a_minute(self):
        sc = scanner(self.dir)
        logged = []
        sc.log = logged.append
        sc.liqp_log.add = lambda *a, **k: 1 / 0
        for _ in range(3):
            sc._liqp_safe(pump, sc, "AUSDT", self.now)
            sc.liqp = LiqPump()
        self.assertEqual(len(logged), 1)
        self.assertIn("ZeroDivisionError", logged[0])

    def test_state_for_the_dashboard(self):
        sc = scanner(self.dir)
        db = sqlite3.connect(":memory:")
        sc.paper_liqp = PaperScalp(db, BOOK_P, Costs(), log=QUIET, prefix="paper_liqp", title="разгон с ликвидациями")
        pump(sc, "AUSDT", self.now)
        pump(sc, "BUSDT", self.now)
        sc.symbols = {"AUSDT": SimpleNamespace(last=SimpleNamespace(last=1.9))}
        s = sc._liqp_state(self.now + 60)
        self.assertEqual((len(s["open"]), s["opened"]), (1, 1))
        self.assertEqual((s["detector"]["pumps"], s["detector"]["marked"], s["detector"]["unmarked"], s["detector"]["active"]), (2, 1, 1, 2))
        self.assertEqual(s["detector"]["params"]["liq_min"], 5000.0)
        self.assertEqual([e["symbol"] for e in s["events"]], ["BUSDT", "AUSDT"])
        self.assertEqual((s["compare"]["marked"]["n"], s["compare"]["unmarked"]["n"]), (1, 1))
        sc.paper = sc.paper_setups = sc.paper_scalp = sc.paper_rscalp = sc.paper_pump = None
        self.assertEqual(sc.trades_list("liqp"), [])                   # вкладка «закрыто» на дашборде берёт историю по этому имени


BOOK_P = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.50, notional=100.0, risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0,
                     min_turnover=0.0, hold_h=1.0, cooldown_min=0.0, max_positions=0, pressed_long=0.0, pressed_short=0.0)


def restarted(folder: Path, klines):
    """Сканер сразу после перезапуска: детектор, как в работе, с confirm — начало подтверждают свечи биржи."""
    sc = scanner(folder)
    sc.liqp = LiqPump(LiqPumpParams(), confirm=True)
    sc.api.klines = klines
    sc._liqp_todo = queue.Queue()
    return sc


def confirm_all(sc) -> int:
    """То, что делает поток liqp_worker: забирает из очереди всё, что ждёт свечей, и подтверждает одной пачкой."""
    jobs = []
    while not sc._liqp_todo.empty():
        jobs.append(sc._liqp_todo.get_nowait())
    if jobs:
        sc._liqp_confirm(jobs)
    return len(jobs)


class AfterRestart(unittest.TestCase):
    """Первые часы после перезапуска (01.12: EUL и EVAA попали в журнал как начала, хотя росли и до перезапуска)."""
    setUp, tearDown, row = InScanner.setUp, InScanner.tearDown, InScanner.row   # те же базы сборщика с ликвидациями

    def rows(self, sc) -> int:
        return sc.db.execute("SELECT COUNT(*) FROM liqp_events").fetchone()[0]

    def test_start_waits_for_the_candles_and_is_taken_at_the_price_of_the_check(self):
        asked = []
        sc = restarted(self.dir, lambda sym, iv, n: asked.append((sym, iv, n)) or bars5(self.now, [2.0] * 62))
        pump(sc, "AUSDT", self.now)
        self.assertEqual((self.rows(sc), sc.paper_liqp.calls, sc._liqp_todo.qsize()), (0, [], 1))   # в тике запроса к бирже нет: начало ждёт
        self.assertEqual(confirm_all(sc), 1)
        self.assertEqual(asked, [("AUSDT", "5", 62)])                  # пять часов пятиминуток одним лёгким запросом
        (sym, name, side, price, ts, kw), = sc.paper_liqp.calls
        self.assertEqual((sym, side, price, ts), ("AUSDT", -1, 2.0, self.now))
        self.assertEqual(self.row(sc, "AUSDT"), ("binance_fut", 2.0, 6500.0, 900.0, 1, "yes"))
        self.assertEqual(sc.db.execute("SELECT ts FROM liqp_events").fetchone()[0], self.now)
        self.assertEqual((sc.liqp.stats["pumps"], sc.liqp.stats["marked"], sc.liqp.stats["late"]), (1, 1, 0))

    def test_pump_that_began_before_the_restart_is_not_a_start(self):
        px = [2.0] * 62
        px[30:40] = [2.3] * 10                                         # два с половиной часа назад монета уже росла на 15% за час
        sc = restarted(self.dir, lambda sym, iv, n: bars5(self.now, px))
        logged = []
        sc.log = logged.append
        pump(sc, "AUSDT", self.now)
        confirm_all(sc)
        self.assertEqual((self.rows(sc), sc.paper_liqp.calls), (0, []))
        self.assertEqual((sc.liqp.stats["pumps"], sc.liqp.stats["late"], sc.liqp.stats["marked"]), (0, 1, 0))
        self.assertIn("это не начало разгона", logged[0])
        sc._liq_pump(coin("AUSDT", 0.13), SimpleNamespace(last=2.0, turnover24h=7e6), self.now + 300)   # рост держится — это тот же разгон
        self.assertEqual(sc._liqp_todo.qsize(), 0)

    def test_without_candles_the_start_is_not_journaled(self):
        def down(sym, iv, n):
            raise RuntimeError("HTTP 503")
        sc = restarted(self.dir, down)
        logged = []
        sc.log = logged.append
        pump(sc, "AUSDT", self.now)
        confirm_all(sc)
        self.assertEqual((self.rows(sc), sc.paper_liqp.calls, sc.liqp.stats["unknown"]), (0, [], 1))
        self.assertIn("начало не подтверждено", logged[0])
        self.assertIn("HTTP 503", logged[0])
        stale = restarted(self.dir, lambda sym, iv, n: bars5(self.now - 900, [2.0] * 62))   # биржа отдала свечи без последних пятнадцати минут
        pump(stale, "AUSDT", self.now)
        confirm_all(stale)
        self.assertEqual((self.rows(stale), stale.liqp.stats["unknown"]), (0, 1))

    def test_answer_that_came_too_late_is_not_taken(self):
        sc = restarted(self.dir, lambda sym, iv, n: bars5(self.now, [2.0] * 62))
        pump(sc, "AUSDT", self.now)
        job = sc._liqp_todo.get_nowait()
        job["mono"] -= 60                                              # биржа отвечала минуту: цена проверки уже не цена входа
        logged = []
        sc.log = logged.append
        sc._liqp_confirm([job])
        self.assertEqual((self.rows(sc), sc.paper_liqp.calls, sc.liqp.stats["unknown"], sc.liqp.stats["pumps"]), (0, [], 1, 0))
        self.assertIn("ответ биржи пришёл через", logged[0])

    def test_several_starts_of_one_five_minutes_are_settled_together(self):
        """01.12 на тестовой копии восемь начал по очереди ждали блокировку сканера, два последних — дольше срока."""
        def klines(sym, iv, n):
            if sym == "CUSDT":
                raise RuntimeError("timeout")
            return bars5(self.now, [2.0] * 62)
        sc = restarted(self.dir, klines)
        for s in ("AUSDT", "BUSDT", "CUSDT"):
            pump(sc, s, self.now)
        real, taken = sc.lock, []

        class Counting:
            def __enter__(self):
                taken.append(1)
                return real.__enter__()

            def __exit__(self, *a):
                return real.__exit__(*a)
        sc.lock = Counting()
        self.assertEqual(confirm_all(sc), 3)
        self.assertEqual(len(taken), 1)                                # свечи — подряд без блокировки, итог по пачке — за один её захват
        self.assertEqual(self.rows(sc), 2)                             # сбой запроса по одной монете остальных не задел
        self.assertEqual((sc.liqp.stats["pumps"], sc.liqp.stats["unknown"]), (2, 1))

    def test_start_queued_while_candles_are_being_fetched_joins_the_batch(self):
        sc = restarted(self.dir, None)
        seen = []

        def klines(sym, iv, n):
            if sym == "AUSDT" and not seen:
                seen.append(sym)
                pump(sc, "BUSDT", self.now)                            # пока шёл запрос, тик нашёл ещё одно начало
            return bars5(self.now, [2.0] * 62)
        sc.api.klines = klines
        pump(sc, "AUSDT", self.now)
        self.assertEqual(confirm_all(sc), 1)                           # в очереди было одно начало, второе подхвачено по дороге
        self.assertEqual((self.rows(sc), sc._liqp_todo.qsize()), (2, 0))

    def test_failure_on_one_start_does_not_lose_the_rest_of_the_batch(self):
        sc = restarted(self.dir, lambda sym, iv, n: bars5(self.now, [2.0] * 62))
        logged = []
        sc.log = logged.append
        pump(sc, "AUSDT", self.now)
        pump(sc, "BUSDT", self.now)
        add = sc.liqp_log.add
        sc.liqp_log.add = lambda ts, symbol, *a, **k: 1 / 0 if symbol == "AUSDT" else add(ts, symbol, *a, **k)
        confirm_all(sc)
        self.assertEqual(self.rows(sc), 1)                             # запись по A не удалась, по B — на месте
        self.assertTrue(any("ZeroDivisionError" in x for x in logged))

    def test_after_four_hours_of_watching_candles_are_not_asked(self):
        def never(sym, iv, n):
            raise AssertionError("свечи не нужны")
        sc = restarted(self.dir, never)
        for k in range(48, 0, -1):                                     # четыре часа тихих проверок до разгона
            sc._liq_pump(coin("AUSDT", 0.01), SimpleNamespace(last=2.0, turnover24h=7e6), self.now - 300 * k)
        sc._liq_pump(coin("AUSDT", 0.12), SimpleNamespace(last=2.0, turnover24h=7e6), self.now)
        self.assertEqual((self.rows(sc), sc._liqp_todo.qsize(), sc.liqp.stats["pumps"]), (1, 0, 1))   # записано сразу, в том же тике

    def test_worker_thread_confirms_in_the_background(self):
        sc = restarted(self.dir, lambda sym, iv, n: bars5(self.now, [2.0] * 62))
        sc.db = sqlite3.connect(":memory:", check_same_thread=False)
        sc.liqp_log = LiqPumpLog(sc.db, now=T0)
        stop = threading.Event()
        th = threading.Thread(target=sc.liqp_worker, args=(stop,), daemon=True)
        th.start()
        try:
            with sc.lock:                                              # как в тике: под блокировкой
                pump(sc, "AUSDT", self.now)
            end = time.monotonic() + 5
            while time.monotonic() < end and not sc.paper_liqp.calls:
                time.sleep(0.02)
        finally:
            stop.set()
            th.join(3)
        with sc.lock:
            self.assertEqual((self.rows(sc), len(sc.paper_liqp.calls)), (1, 1))


class Book(unittest.TestCase):
    def test_short_for_an_hour_with_a_protective_stop(self):
        db = sqlite3.connect(":memory:")
        b = PaperScalp(db, BOOK_P, Costs(), log=QUIET, prefix="paper_liqp", title="разгон с ликвидациями")
        pos = b.on_signal("AUSDT", "разгон с ликвидациями", -1, 2.0, T0, turnover=7e6, extra={"liqp": {"liq_long": 6500}})
        self.assertEqual((b.book, pos.side, round(pos.notional)), ("liqp", -1, 100))
        self.assertAlmostEqual(pos.stop / pos.entry, 1.25)
        self.assertAlmostEqual(pos.deadline, T0 + HOUR)
        b.on_tick("AUSDT", 1.95, 0.0, T0 + 1800)                       # полчаса: держим
        self.assertIn("AUSDT", b.positions)
        b.on_tick("AUSDT", 1.9, 0.0, T0 + HOUR + 1)                    # час прошёл — выход по времени
        tr, = b.trades
        self.assertEqual(tr.reason, "time")
        self.assertGreater(tr.pnl, 4.0)                                # около +5% от $100 за вычетом комиссий
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_liqp_trades").fetchone()[0], 1)
        self.assertIn(("liqp", "Разгон с ликвидациями", "paper_liqp_trades", "paper_liqp_positions"), BOOKS)   # сброс учёта архивирует и её

    def test_stop_cuts_the_pump_that_goes_on(self):
        b = PaperScalp(sqlite3.connect(":memory:"), BOOK_P, Costs(), log=QUIET, prefix="paper_liqp", title="разгон с ликвидациями")
        pos = b.on_signal("AUSDT", "разгон с ликвидациями", -1, 2.0, T0)
        b.on_tick("AUSDT", pos.entry * 1.26, 0.0, T0 + 600)
        self.assertEqual(b.trades[0].reason, "stop")

    def test_books_of_the_scanner_include_it(self):
        sc = Scanner.__new__(Scanner)
        sc.paper = sc.paper_setups = sc.paper_scalp = sc.paper_rscalp = sc.paper_pump = None
        sc.paper_liqp = PaperScalp(sqlite3.connect(":memory:"), BOOK_P, Costs(), log=QUIET, prefix="paper_liqp", title="разгон с ликвидациями")
        self.assertEqual(sc._paper_books(), [sc.paper_liqp])           # фитили по минуткам и делистинг видят и её


if __name__ == "__main__":
    unittest.main()
