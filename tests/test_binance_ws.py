"""Адаптер Binance Spot: сторона агрессора из aggTrade, сборка стакана снимок+дельты, разрыв → пересинхронизация."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.flow import BinanceSpotWS, FlowCollector  # noqa: E402


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, s):
        self.sent.append(json.loads(s))


def collector():
    fc = FlowCollector(Path(tempfile.mkdtemp()) / "fb.db", ["ZECUSDT"], exchange="binance_spot", log=lambda *a: None)
    return fc, fc.adapter


class BinanceAdapterTest(unittest.TestCase):
    def test_subscribe_messages(self):
        fc, ad = collector()
        ws = FakeWS()
        asyncio.run(ad.subscribe(ws, ["ZECUSDT", "SOLUSDT"]))
        self.assertEqual(ws.sent[0]["method"], "SUBSCRIBE")
        self.assertEqual(set(ws.sent[0]["params"]), {"zecusdt@aggTrade", "zecusdt@depth", "solusdt@aggTrade", "solusdt@depth"})

    def test_alias_1000(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "fb.db", ["1000PEPEUSDT", "SOXLUSDT", "SOLUSDT"], exchange="binance_spot",
                           universe={"PEPEUSDT", "SOLUSDT", "1000SATSUSDT"}, log=lambda *a: None)
        self.assertEqual(fc.symbols, ["1000PEPEUSDT", "SOLUSDT"])                      # SOXL на Binance нет
        ad = fc.adapter
        self.assertEqual(ad.streams(["1000PEPEUSDT"]), ["pepeusdt@aggTrade", "pepeusdt@depth"])
        self.assertTrue(ad.supports("1000SATSUSDT"))
        self.assertFalse(ad.supports("SOXLUSDT"))
        msg = json.dumps({"stream": "pepeusdt@aggTrade", "data": {"e": "aggTrade", "s": "PEPEUSDT", "p": "0.00001", "q": "1000000000", "T": 1800000000000, "m": False}})
        asyncio.run(ad.handle(None, msg))
        ts, side, usd, price = fc.trades["1000PEPEUSDT"].recent[-1]
        self.assertAlmostEqual(price, 0.01)                                             # цена как у контракта Bybit
        self.assertAlmostEqual(usd, 10000.0)                                            # доллары те же
        self.assertEqual(ad.scaled([["0.00001", "2000"]], 1000.0), [[0.01, 2.0]])

    def test_aggtrade_side(self):
        fc, ad = collector()
        msg = json.dumps({"stream": "zecusdt@aggTrade", "data": {"e": "aggTrade", "s": "ZECUSDT", "p": "100.0", "q": "2", "T": 1800000000000, "m": True}})
        asyncio.run(ad.handle(None, msg))
        agg = fc.trades["ZECUSDT"]
        self.assertEqual(fc.stats["trades"], 1)
        self.assertEqual(agg.recent[-1][1], "Sell")                           # покупатель — мейкер ⇒ агрессор продавал
        msg2 = json.dumps({"stream": "zecusdt@aggTrade", "data": {"e": "aggTrade", "s": "ZECUSDT", "p": "100.0", "q": "1", "T": 1800000001000, "m": False}})
        asyncio.run(ad.handle(None, msg2))
        self.assertEqual(agg.recent[-1][1], "Buy")

    def test_depth_sync_and_gap(self):
        fc, ad = collector()
        ad._fetch = lambda sym: {"lastUpdateId": 100, "bids": [["99.0", "5"], ["98.0", "5"]], "asks": [["101.0", "5"], ["102.0", "5"]]}
        fc.db = None

        def upd(U, u, b=(), a=()):
            return json.dumps({"stream": "zecusdt@depth@100ms", "data": {"e": "depthUpdate", "E": 1800000000000, "s": "ZECUSDT", "U": U, "u": u, "b": list(b), "a": list(a)}})

        async def run():
            await ad.handle(None, upd(95, 99, b=[["97.0", "1"]]))             # до снимка — отбросится (u ≤ lastUpdateId)
            await ad.handle(None, upd(100, 103, b=[["99.5", "3"]]))           # пересекает снимок — применится
            await asyncio.sleep(0.2)                                          # снимок подъехал в фоне
            await ad.handle(None, upd(104, 106, a=[["101.0", "0"]]))          # ровное продолжение: убрать аск 101
            book = fc.books["ZECUSDT"]
            self.assertTrue(book.ready)
            self.assertIn(99.5, book.bids)
            self.assertNotIn(97.0, book.bids)
            self.assertNotIn(101.0, book.asks)
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "synced")
            await ad.handle(None, upd(106, 108, b=[["98.5", "4"]]))           # диапазоны пересекаются (U = прошлый u) — это норма, применяем
            self.assertIn(98.5, book.bids)
            self.assertEqual(ad.sync["ZECUSDT"]["last_u"], 108)
            await ad.handle(None, upd(107, 108, b=[["98.5", "0"]]))           # уже учтено (u не вырос) — игнорируем
            self.assertIn(98.5, book.bids)
            await ad.handle(None, upd(120, 121, b=[["90.0", "1"]]))           # дыра в нумерации → пересинхронизация
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "none")
            self.assertNotIn(90.0, book.bids)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
