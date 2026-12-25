"""Адаптер Binance Futures: два соединения на слот (market — лента, public — стакан), имена потоков, стакан по pu."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.flow import BinanceFuturesWS, FlowCollector  # noqa: E402


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, s):
        self.sent.append(json.loads(s))


def collector(**kw):
    fc = FlowCollector(Path(tempfile.mkdtemp()) / "ff.db", ["ZECUSDT"], exchange="binance_fut", log=lambda *a: None, **kw)
    return fc, fc.adapter


def upd(U, u, pu, b=(), a=()):
    return json.dumps({"stream": "zecusdt@depth@500ms", "data": {"e": "depthUpdate", "E": 1800000000000, "T": 1800000000000, "s": "ZECUSDT",
                                                                   "U": U, "u": u, "pu": pu, "b": list(b), "a": list(a)}})


SNAP = {"lastUpdateId": 100, "bids": [["99.0", "5"], ["98.0", "5"]], "asks": [["101.0", "5"], ["102.0", "5"]]}


class BinanceFuturesAdapterTest(unittest.TestCase):
    def test_roles_and_urls(self):
        fc, ad = collector()
        self.assertIsInstance(ad, BinanceFuturesWS)
        self.assertEqual(ad.urls, {"market": "wss://fstream.binance.com/market/stream", "public": "wss://fstream.binance.com/public/stream"})
        self.assertEqual(set(fc.roles), {"market", "public"})
        self.assertEqual(fc.slots[0]["queues"], {})                                    # очереди появятся в asyncio-цикле
        fc2, ad2 = collector(ws_url="wss://fstream.binance.com/stream")               # старый полный адрес в переменной тоже понимается
        self.assertEqual(ad2.urls["market"], "wss://fstream.binance.com/market/stream")
        fs = FlowCollector(Path(tempfile.mkdtemp()) / "fs.db", ["ZECUSDT"], exchange="binance_spot", log=lambda *a: None)
        self.assertEqual(list(fs.roles), [""])                                        # спот и Bybit — по-прежнему одно соединение на слот

    def test_streams_by_role(self):
        fc, ad = collector()                                                          # depth_ms по умолчанию 1000 → у фьючерсов 500 мс
        self.assertEqual(ad.streams(["ZECUSDT"], "market"), ["zecusdt@aggTrade", "zecusdt@forceOrder"])
        self.assertEqual(ad.streams(["ZECUSDT"], "public"), ["zecusdt@depth@500ms"])
        self.assertEqual(ad.streams(["ZECUSDT"]), ["zecusdt@aggTrade", "zecusdt@forceOrder", "zecusdt@depth@500ms"])
        self.assertEqual(collector(depth_ms=100)[1].streams(["ZECUSDT"], "public"), ["zecusdt@depth@100ms"])
        ws_m, ws_p = FakeWS(), FakeWS()
        asyncio.run(ad.subscribe(ws_m, ["ZECUSDT", "SOLUSDT"], "market"))
        asyncio.run(ad.subscribe(ws_p, ["ZECUSDT", "SOLUSDT"], "public"))
        self.assertEqual(ws_m.sent[0]["method"], "SUBSCRIBE")
        self.assertEqual(set(ws_m.sent[0]["params"]), {"zecusdt@aggTrade", "solusdt@aggTrade", "zecusdt@forceOrder", "solusdt@forceOrder"})
        self.assertEqual(set(ws_p.sent[0]["params"]), {"zecusdt@depth@500ms", "solusdt@depth@500ms"})

    def test_market_resubscribe_keeps_book(self):
        fc, ad = collector()
        ad.sync["ZECUSDT"] = {"state": "synced", "buffer": [], "last_u": 5, "retry_after": 0.0}
        asyncio.run(ad.subscribe(FakeWS(), ["ZECUSDT"], "market"))                   # переподключилась лента — стакан не трогаем
        self.assertEqual(ad.sync["ZECUSDT"]["state"], "synced")
        asyncio.run(ad.subscribe(FakeWS(), ["ZECUSDT"], "public"))                   # переподключился стакан — собираем заново
        self.assertNotIn("ZECUSDT", ad.sync)

    def test_names_match_bybit(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "ff.db", ["1000PEPEUSDT", "SOXLUSDT", "ZECUSDT", "1000TOSHIUSDT"], exchange="binance_fut",
                           universe={"1000PEPEUSDT", "ZECUSDT", "TOSHIUSDT"}, log=lambda *a: None)
        self.assertEqual(fc.symbols, ["1000PEPEUSDT", "ZECUSDT", "1000TOSHIUSDT"])      # SOXL на Binance нет
        ad = fc.adapter
        self.assertEqual(ad.streams(["1000PEPEUSDT"], "market"), ["1000pepeusdt@aggTrade", "1000pepeusdt@forceOrder"])   # контракт тот же, без алиаса
        self.assertEqual(ad.streams(["1000TOSHIUSDT"], "market"), ["toshiusdt@aggTrade", "toshiusdt@forceOrder"])     # а тут алиас ×1000, как на споте
        msg = json.dumps({"stream": "1000pepeusdt@aggTrade", "data": {"e": "aggTrade", "s": "1000PEPEUSDT", "p": "0.01", "q": "2000000", "T": 1800000000000, "m": True}})
        asyncio.run(ad.handle(None, msg))
        ts, side, usd, price = fc.trades["1000PEPEUSDT"].recent[-1]
        self.assertEqual(side, "Sell")                                                # покупатель — мейкер ⇒ агрессор продавал
        self.assertAlmostEqual(price, 0.01)
        self.assertAlmostEqual(usd, 20000.0)
        self.assertEqual(fc.stats["trades"], 1)

    def test_depth_sync_by_pu(self):
        fc, ad = collector()
        ad._fetch = lambda sym: SNAP
        fc.db = None

        async def run():
            await ad.handle(None, upd(90, 99, 85, b=[["97.0", "1"]]))                # u < lastUpdateId — до снимка, отбросится
            await ad.handle(None, upd(98, 102, 97, b=[["99.5", "3"]]))               # накрывает снимок (U ≤ 100 ≤ u) — первое, применится
            await asyncio.sleep(0.2)                                                 # снимок подъехал в фоне
            book = fc.books["ZECUSDT"]
            self.assertTrue(book.ready)
            self.assertIn(99.5, book.bids)
            self.assertNotIn(97.0, book.bids)
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "synced")
            self.assertEqual(ad.sync["ZECUSDT"]["last_u"], 102)
            await ad.handle(None, upd(103, 106, 102, a=[["101.0", "0"]]))            # pu = прошлый u — продолжение: убрать аск 101
            self.assertNotIn(101.0, book.asks)
            await ad.handle(None, upd(103, 106, 102, a=[["101.0", "7"]]))            # повтор того же события — игнорируем
            self.assertNotIn(101.0, book.asks)
            await ad.handle(None, upd(109, 110, 108, b=[["90.0", "1"]]))             # pu ≠ 106 — пропущено событие → пересинхронизация
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "none")
            self.assertNotIn(90.0, book.bids)
        asyncio.run(run())

    def test_first_live_event_after_empty_buffer(self):
        """Снимок пришёл, пока в буфере только старые дельты: первое живое событие накрывает снимок (pu < lastUpdateId) — это не разрыв."""
        fc, ad = collector()
        ad._fetch = lambda sym: SNAP
        fc.db = None

        async def run():
            await ad.handle(None, upd(90, 95, 85, b=[["97.0", "1"]]))                # запускает снимок; само устарело
            await asyncio.sleep(0.2)
            st = ad.sync["ZECUSDT"]
            self.assertEqual((st["state"], st["last_u"], st["first"]), ("synced", 100, True))
            await ad.handle(None, upd(99, 104, 98, b=[["99.5", "3"]]))               # U ≤ 100 ≤ u, pu=98 ≠ 100 — но это первое событие
            self.assertEqual(st["state"], "synced")
            self.assertIn(99.5, fc.books["ZECUSDT"].bids)
            self.assertFalse(st["first"])
            await ad.handle(None, upd(106, 108, 105, b=[["98.5", "1"]]))             # а дальше pu ≠ 104 — разрыв
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "none")
        asyncio.run(run())

    def test_first_event_continues_snapshot_exactly(self):
        """Снимок совпал с u события: следующее событие начинается после lastUpdateId, но pu = lastUpdateId — не разрыв (сервер 09.11)."""
        fc, ad = collector()
        ad._fetch = lambda sym: SNAP
        fc.db = None

        async def run():
            await ad.handle(None, upd(90, 95, 85))
            await asyncio.sleep(0.2)
            await ad.handle(None, upd(101, 104, 100, b=[["99.5", "3"]]))
            self.assertEqual(ad.sync["ZECUSDT"]["state"], "synced")
            self.assertIn(99.5, fc.books["ZECUSDT"].bids)
        asyncio.run(run())

    def test_commands_reach_both_connections(self):
        fc, ad = collector()

        async def run():
            fc.loop = asyncio.get_running_loop()
            for slot in fc.slots:
                slot["queues"] = {r: asyncio.Queue() for r in fc.roles}
            fc.set_symbols(["ZECUSDT", "SOLUSDT"])
            await asyncio.sleep(0)
            slot = fc._slot_of("SOLUSDT")
            self.assertEqual({r: q.get_nowait() for r, q in slot["queues"].items()},
                             {"market": ("subscribe", "SOLUSDT"), "public": ("subscribe", "SOLUSDT")})
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
