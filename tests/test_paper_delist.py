"""Сопровождение бумажных позиций в сканере: при низком обороте и при делистинге (ONEUSDT, 09.11)."""
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.bybit import Ticker  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupPosition  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0


def tk(sym, price, ts, turnover=1e3):   # оборот ниже MARKET_MIN_TURNOVER — сканер монету «не видит»
    return Ticker(sym, ts, price, price, 0.0, price, price, 1.0, price, turnover, 0.0001)


class FakeApi:
    def __init__(self):
        self.book = {}

    def tickers(self):
        return dict(self.book)


def scanner():
    sc = Scanner.__new__(Scanner)
    sc.api, sc.lock, sc.symbols, sc.ticks, sc.errors = FakeApi(), threading.RLock(), {}, 0, 0
    sc.log, sc.paper, sc.paper_scalp, sc.paper_rscalp, sc.edge_sweeps, sc._missing = (lambda *a: None), None, None, None, None, {}
    sc.paper_pump, sc.pump, sc.tradfi = None, None, set()
    sc.paper_setups = PaperSetups(sqlite3.connect(":memory:"), log=lambda *a: None)
    pos = SetupPosition("ONEUSDT", -1, 0.002, T0, 100.0, 0.0024, 0.0, T0 + 48 * 3600, 0.0, 0.0, fees=0.055, last_check=T0, setup="x", score=8)
    sc.paper_setups.positions["ONEUSDT"] = pos
    sc.api.book = {f"F{i}USDT": tk(f"F{i}USDT", 1.0, T0) for i in range(120)}
    return sc, pos


class PaperDelistTest(unittest.TestCase):
    def test_low_turnover_still_managed(self):
        sc, pos = scanner()
        sc.api.book["ONEUSDT"] = tk("ONEUSDT", 0.0025, T0 + 60)        # выше стопа, оборот ниже порога сканера
        sc.tick()
        self.assertNotIn("ONEUSDT", sc.paper_setups.positions)
        self.assertEqual(sc.paper_setups.trades[-1].reason, "stop")

    def test_delisted_closed_at_last_price(self):
        sc, pos = scanner()
        sc.api.book["ONEUSDT"] = tk("ONEUSDT", 0.0015, T0 + 60)
        sc.tick()
        self.assertIn("ONEUSDT", sc.paper_setups.positions)
        del sc.api.book["ONEUSDT"]                                       # делистинг: тикера больше нет
        sc.tick()
        self.assertIn("ONEUSDT", sc.paper_setups.positions)              # сразу не закрываем — может быть сбой ответа
        sc._missing["ONEUSDT"] -= config.PAPER_DELIST_MIN * 60 + 1
        sc.tick()
        self.assertNotIn("ONEUSDT", sc.paper_setups.positions)
        t = sc.paper_setups.trades[-1]
        self.assertEqual(t.reason, "delisted")
        self.assertAlmostEqual(t.exit, 0.0015, places=5)                 # по последней известной цене (± проскальзывание)
        self.assertGreater(t.pnl, 20)

    def test_unknown_price_after_restart(self):
        sc, pos = scanner()                                              # монету с рестарта не видели ни разу
        sc._missing["ONEUSDT"] = 0.0
        sc._fallback_price = lambda sym: 0.0                             # и Binance цену не дал — не закрываем по входу
        sc.tick()
        self.assertIn("ONEUSDT", sc.paper_setups.positions)
        sc._fallback_price = lambda sym: 0.0015
        sc.tick()
        self.assertEqual(sc.paper_setups.trades[-1].reason, "delisted")
        self.assertAlmostEqual(sc.paper_setups.trades[-1].exit, 0.0015, places=5)

    def test_truncated_response_closes_nothing(self):
        sc, pos = scanner()
        sc.api.book = {"ZUSDT": tk("ZUSDT", 1.0, T0)}                    # биржа вернула почти пустой список
        sc._missing["ONEUSDT"] = 0.0
        sc.tick()
        self.assertIn("ONEUSDT", sc.paper_setups.positions)


if __name__ == "__main__":
    unittest.main()
