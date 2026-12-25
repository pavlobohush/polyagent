"""Фитили между снимками цены (18.11.2026, автор): книги видят цену раз в ~5 секунд, поэтому сканер досматривает минутные свечи биржи по открытым позициям и
закрывает позицию по уровню, если ход свечи его задел."""
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.binance import BinanceFut  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.multibot import MultiBot  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params, touched  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams, SetupPosition  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
C = Costs()
POS = lambda side, stop, tp: SimpleNamespace(side=side, stop=stop, tp=tp)  # noqa: E731


def bar(ts, lo, hi, c=None):
    return Bar(ts, c or lo, hi, lo, c or lo, 1.0, 1e5)


def position(sym, side, entry, stop, tp, ts=T0, **kw):
    return SetupPosition(sym, side, entry, ts, 100.0, stop, tp, ts + 48 * 3600, 0.0, 0.0, fees=100 * C.taker, last_check=ts, risk=100 * abs(entry - stop) / entry,
                         setup="тест", score=7.0, atr=1.0, best=entry, **kw)


class Touched(unittest.TestCase):
    def test_touch_counts_and_stop_goes_first(self):
        self.assertEqual(touched(POS(1, 98.0, 103.0), 98.0, 100.0), ("stop", 98.0, False))      # ровно коснулась стопа
        self.assertIsNone(touched(POS(1, 98.0, 103.0), 98.01, 102.99))
        self.assertEqual(touched(POS(1, 98.0, 103.0), 99.0, 103.0), ("tp", 103.0, True))
        self.assertEqual(touched(POS(1, 98.0, 103.0), 97.0, 104.0)[0], "stop")                    # и стоп, и цель в одной свече — стоп
        self.assertEqual(touched(POS(-1, 102.0, 97.0), 99.0, 102.0), ("stop", 102.0, False))
        self.assertEqual(touched(POS(-1, 102.0, 97.0), 97.0, 101.0), ("tp", 97.0, True))
        self.assertIsNone(touched(POS(-1, 102.0, 97.0), 97.01, 101.99))

    def test_no_target_and_bad_candle(self):
        self.assertIsNone(touched(POS(1, 98.0, 0.0), 99.0, 500.0))                                # цели нет — по цели не выходим
        self.assertIsNone(touched(POS(-1, 102.0, 0.0), 1.0, 101.0))
        self.assertIsNone(touched(POS(1, 98.0, 103.0), 0.0, 100.0))                               # пустая или битая свеча
        self.assertIsNone(touched(POS(1, 98.0, 103.0), 101.0, 100.0))


class Books(unittest.TestCase):
    def setUp(self):
        self.logs = []

    def scalp(self, cls=PaperScalp, **kw):
        return cls(sqlite3.connect(":memory:"), **kw, c=C, log=self.logs.append)

    def test_scalp_book_closes_at_the_level(self):
        b = self.scalp(p=ScalpParams(setups={}), prefix="paper_scalp", title="скальп")
        b.positions["AUSDT"] = position("AUSDT", 1, 100.0, 97.0, 103.0)
        b.positions["BUSDT"] = position("BUSDT", -1, 100.0, 104.0, 98.0)
        self.assertIsNone(b.on_wick("AUSDT", 97.5, 102.5, T0 + 60))
        self.assertIsNone(b.on_wick("ZUSDT", 1.0, 2.0, T0 + 60))                                  # позиции нет
        self.assertEqual(b.on_wick("AUSDT", 96.9, 100.0, T0 + 120), "stop")
        t = b.trades[-1]
        self.assertEqual((t.reason, t.exit, t.exit_ts), ("stop", 97.0 * (1 - C.slip), T0 + 120))  # по уровню стопа с проскальзыванием, а не по дну фитиля
        self.assertAlmostEqual(t.pnl, 100 * (97.0 * (1 - C.slip) / 100 - 1) - 2 * 100 * C.taker)
        self.assertEqual(b.on_wick("BUSDT", 97.9, 99.0, T0 + 180), "tp")
        t = b.trades[-1]
        self.assertEqual((t.reason, t.exit), ("tp", 98.0))                                        # цель — лимит по уровню
        self.assertAlmostEqual(t.pnl, 2.0 - 100 * C.taker - 100 * C.maker)
        self.assertEqual((b.positions, b.last_exit["AUSDT"]), ({}, T0 + 120))
        self.assertTrue(any("🕯 AUSDT" in x and "стоп 97" in x for x in self.logs))
        self.assertEqual(b.db.execute("select count(*) from paper_scalp_positions").fetchone()[0], 0)

    def test_setups_book(self):
        b = PaperSetups(sqlite3.connect(":memory:"), SetupParams(), C, log=self.logs.append)
        b.positions["AUSDT"] = position("AUSDT", -1, 100.0, 103.0, 0.0)                           # цели нет
        self.assertIsNone(b.on_wick("AUSDT", 50.0, 102.9, T0 + 60))
        self.assertEqual(b.on_wick("AUSDT", 99.0, 103.0, T0 + 120), "stop")
        self.assertEqual((b.trades[-1].reason, b.trades[-1].exit, b.positions), ("stop", 103.0 * (1 + C.slip), {}))

    def test_range_book(self):
        b = PaperTrader(sqlite3.connect(":memory:"), Params(), C, log=self.logs.append)
        r = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
        st = lambda px: SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=px, funding=0.0, turnover24h=5e6), range=r, range_ts=T0)  # noqa: E731
        b.on_tick(st(110.0), T0)
        b.on_tick(st(101.5), T0 + 5)
        pos = b.positions["AUSDT"]
        self.assertEqual((pos.stop, pos.tp), (98.0, 110.0))
        self.assertIsNone(b.on_wick("AUSDT", 98.1, 109.9, T0 + 60))
        self.assertEqual(b.on_wick("AUSDT", 101.0, 110.0, T0 + 120), "tp")
        self.assertEqual((b.trades[-1].reason, b.trades[-1].exit, b.positions), ("tp", 110.0, {}))

    def test_multibot_inherits_it_for_every_source(self):
        b = self.scalp(cls=MultiBot, filters={})
        b.positions["AUSDT"] = position("AUSDT", 1, 100.0, 97.0, 103.0)
        b.positions["AUSDT"].setup = "сетап: Снят лой"
        self.assertEqual(b.on_wick("AUSDT", 96.0, 100.0, T0 + 60), "stop")
        self.assertEqual(b.trades[-1].setup, "сетап: Снят лой")


class FakeApi:
    def __init__(self):
        self.calls, self.bars, self.fail = [], [], False

    def klines(self, symbol, interval, limit):
        self.calls.append((symbol, interval, limit))
        if self.fail:
            raise RuntimeError("биржа молчит")
        return self.bars


class InScanner(unittest.TestCase):
    def setUp(self):
        self.logs = []
        sc = self.sc = Scanner.__new__(Scanner)
        sc.log, sc.lock, sc.api = self.logs.append, threading.Lock(), FakeApi()
        sc.paper = sc.paper_setups = sc.paper_rscalp = sc.paper_pump = sc.paper_spike = None
        sc.paper_scalp = PaperScalp(sqlite3.connect(":memory:"), ScalpParams(setups={}), C, log=self.logs.append)
        sc.paper_multi = MultiBot(sqlite3.connect(":memory:"), {}, c=C, log=self.logs.append)
        sc.symbols = {"AUSDT": SimpleNamespace(last=SimpleNamespace(last=100.0))}
        sc.wick_stats = {"stop": 0, "tp": 0, "errors": 0, "skipped": 0, "cycle_s": 0.0, "symbols": 0, "ts": 0.0}
        sc._wick_seen, sc._wick_boot = {}, {}

    def hold(self, book, side=1, entry_ts=T0 + 30):
        book.positions["AUSDT"] = position("AUSDT", side, 100.0, 97.0 if side > 0 else 103.0, 103.0 if side > 0 else 97.0, ts=entry_ts)

    def test_candle_of_the_entry_minute_is_ignored(self):
        sc = self.sc
        self.hold(sc.paper_scalp)                                                                 # вход в 00:00:30
        sc._wick_apply("AUSDT", [bar(T0, 96.0, 100.5, 100.0)], T0 + 50)                           # минутка 00:00 открылась до входа: в ней цены до него
        self.assertIn("AUSDT", sc.paper_scalp.positions)
        sc._wick_apply("AUSDT", [bar(T0, 96.0, 100.5, 100.0), bar(T0 + 60, 99.0, 100.5, 100.0), bar(T0 + 120, 96.9, 100.0, 100.0), bar(T0 + 180, 99.0, 104.0, 100.0)],
                       T0 + 400)
        t = sc.paper_scalp.trades[-1]
        self.assertEqual((t.reason, t.exit_ts, sc.wick_stats["stop"], sc.wick_stats["tp"]), ("stop", T0 + 180, 1, 0))   # первая задевшая свеча, время — её закрытие

    def test_every_book_holding_the_coin_is_checked(self):
        sc = self.sc
        self.hold(sc.paper_scalp)
        self.hold(sc.paper_multi, side=-1)
        sc._wick_apply("AUSDT", [bar(T0 + 60, 96.5, 100.0, 100.0)], T0 + 90)                      # лонг скальпа — стоп, шорт мульти-бота — цель
        self.assertEqual((sc.paper_scalp.trades[-1].reason, sc.paper_multi.trades[-1].reason, sc.paper_multi.trades[-1].exit_ts), ("stop", "tp", T0 + 90))
        self.assertEqual((sc.wick_stats["stop"], sc.wick_stats["tp"]), (1, 1))

    def test_candles_far_from_the_tracked_price_are_not_trusted(self):
        sc = self.sc
        self.hold(sc.paper_scalp)
        sc._wick_apply("AUSDT", [bar(T0 + 60, 60.0, 63.5, 63.0)], T0 + 90)                        # другой актив под тем же именем (ONUSDT 09.11)
        sc.symbols["AUSDT"].last.last = 0.0
        sc._wick_apply("AUSDT", [bar(T0 + 60, 96.0, 100.0, 100.0)], T0 + 90)                      # своей цены нет — сверить не с чем
        self.assertEqual((list(sc.paper_scalp.positions), sc.wick_stats["skipped"], sc.wick_stats["stop"]), (["AUSDT"], 1, 0))

    def test_request_window_covers_the_gap_since_the_last_look(self):
        sc, now = self.sc, __import__("time").time()
        sc.symbols["AUSDT"].last.last = 100.0
        sc._wick_check("AUSDT")                                                                   # новая монета: три последние минутки
        sc._wick_seen["AUSDT"] = now - 600
        sc._wick_check("AUSDT")                                                                   # не смотрели 10 минут
        sc._wick_seen.clear()
        sc._wick_boot["AUSDT"] = now - 5 * 86400
        sc._wick_check("AUSDT")                                                                   # после перезапуска: с последней проверки позиции, но не больше 1000
        self.assertEqual(sc.api.calls, [("AUSDT", "1", 3), ("AUSDT", "1", 13), ("AUSDT", "1", 1000)])
        self.assertEqual((sc._wick_boot, "AUSDT" in sc._wick_seen), ({}, True))
        sc._wick_seen.clear()
        sc._wick_boot["AUSDT"] = now - 600
        sc.api.fail = True
        self.assertRaises(RuntimeError, sc._wick_check, "AUSDT")
        self.assertEqual(sc._wick_boot, {"AUSDT": now - 600})                                     # запрос не прошёл — окно досмотра не теряем

    def test_worker_survives_exchange_errors(self):
        sc, stop = self.sc, threading.Event()
        self.hold(sc.paper_scalp)
        sc.api.fail = True
        real_wait = stop.wait
        stop.wait = lambda t=None: (stop.set(), real_wait(0))[1]                                  # один круг
        sc.wick_worker(stop)
        self.assertEqual((sc.wick_stats["errors"], sc.wick_stats["symbols"]), (1, 1))
        self.assertTrue(any("! фитили AUSDT" in x for x in self.logs))

    def test_config_and_request_weight(self):
        self.assertTrue(config.PAPER_WICKS)
        self.assertIsNone(Scanner.wick_stats)                                                     # без бумаги потока нет
        api, seen = BinanceFut.__new__(BinanceFut), []
        api._get = lambda path, weight=1, **kw: (seen.append((weight, kw["limit"])), [])[1]
        for n in (3, 99, 100, 336, 1000):
            api.klines("AUSDT", "1", n)
        self.assertEqual(seen, [(1, 3), (1, 99), (2, 100), (2, 336), (5, 1000)])


if __name__ == "__main__":
    unittest.main()
