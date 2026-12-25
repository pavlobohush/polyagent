"""Лента без стакана по всем монетам: набор tape у коллектора, переходы лента ↔ стакан, потоки только ленты, ретеншн минут,
выбор монет сканером."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from polyagent.learn.flow import SCHEMA, BinanceFuturesWS, BybitWS, FlowCollector, prune


class TapeCollector(unittest.TestCase):
    def fc(self, **kw):
        return FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A", "B"], per_conn=2, max_symbols=4, tape_per_conn=3, max_tape=6,
                             log=lambda *a: None, **kw)

    def test_tape_without_books_and_transitions(self):
        fc = self.fc(tape=["C", "D", "A"])                                   # A уже в стакане — в ленту не дублируется
        self.assertEqual(sorted(fc.tape), ["C", "D"])
        self.assertEqual(sorted(fc.books), ["A", "B"])
        self.assertEqual(sorted(fc.trades), ["A", "B", "C", "D"])
        self.assertEqual(sum(len(s["symbols"]) for s in fc.tape_slots), 2)
        self.assertEqual(len(fc.tape_slots), 2)                              # 6 монет по 3 на соединение
        agg_c, agg_b = fc.trades["C"], fc.trades["B"]
        agg_c.add(1_800_000_000.0, "Buy", 10.0, 1.0)
        added, removed = fc.set_symbols(["A", "C"], tape=["B", "D", "E", "A", "C"])
        self.assertEqual((added, removed), (["C"], ["B"]))
        self.assertIs(fc.trades["C"], agg_c)                                 # проснулась: лента → стакан, статистика с собой
        self.assertIn("C", fc.books)
        self.assertNotIn("C", fc.tape)
        self.assertIs(fc.trades["B"], agg_b)                                 # уснула: стакан → лента, статистика с собой
        self.assertNotIn("B", fc.books)
        self.assertIn("B", fc.tape)
        self.assertEqual(sorted(fc.tape), ["B", "D", "E"])
        self.assertEqual(sorted(fc.symbols), ["A", "C"])
        self.assertTrue(all(s not in sl["symbols"] for sl in fc.slots for s in ("B", "D", "E")))
        self.assertTrue(all(s not in sl["symbols"] for sl in fc.tape_slots for s in ("A", "C")))
        self.assertEqual(fc.status()["tape"], 3)
        fc.set_symbols(["A", "C"], tape=["D"])                               # B и E ушли из ленты совсем
        self.assertEqual(sorted(fc.trades), ["A", "C", "D"])
        self.assertEqual(fc.set_symbols(["A", "C"]), ([], []))               # tape=None — набор ленты не трогаем
        self.assertEqual(sorted(fc.tape), ["D"])

    def test_tape_capped_and_filtered(self):
        fc = self.fc(tape=[f"T{i}" for i in range(10)])
        self.assertEqual(len(fc.tape), 6)
        fb = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["AUSDT"], exchange="binance_fut", universe={"AUSDT", "BUSDT"},
                           tape=["BUSDT", "INTCUSDT"], log=lambda *a: None)
        self.assertEqual(sorted(fb.tape), ["BUSDT"])                        # чего нет на бирже — не слушаем
        self.assertEqual(list(fb.tape_roles), ["market"])                    # ленте фьючерсов нужно только соединение market


class TradesOnlyStreams(unittest.TestCase):
    def test_bybit_and_binance(self):
        self.assertEqual(BybitWS(None).topics("XUSDT", trades_only=True), ["publicTrade.XUSDT", "allLiquidation.XUSDT"])
        self.assertEqual(len(BybitWS(None).topics("XUSDT")), 3)                                   # + стакан
        ad = BinanceFuturesWS(None, universe={"XUSDT"})
        self.assertEqual(ad.streams(["XUSDT"], "market", trades_only=True), ["xusdt@aggTrade", "xusdt@forceOrder"])
        self.assertEqual(ad.streams(["XUSDT"], "public", trades_only=True), [])
        self.assertEqual(len(ad.streams(["XUSDT"])), 3)


class TapePrune(unittest.TestCase):
    def test_tape_minutes_live_shorter(self):
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        now = 1_800_000_000
        old = now - 10 * 86400
        db.executemany("INSERT INTO flow_1m VALUES (?,?,?,?,?,?,?,?)",
                       [("A", old, 1, 1, 1, 0, 1, 1), ("C", old, 1, 1, 1, 0, 1, 1), ("C", now - 60, 1, 1, 1, 0, 1, 1)])
        n = prune(db, now, 30, 120, 365, keep_tape_minutes_days=3, book_symbols=["A"])
        self.assertEqual(n, 1)                                               # старая минута монеты без стакана
        self.assertEqual(sorted(r[0] for r in db.execute("SELECT symbol FROM flow_1m")), ["A", "C"])
        self.assertEqual(prune(db, now, 30, 120, 365), 0)                    # без параметров ленты — как раньше


class ScannerTape(unittest.TestCase):
    def test_split_between_binance_and_bybit(self):
        from polyagent import config
        from polyagent.market.scanner import Scanner

        def mk(sym, turn):
            return SimpleNamespace(symbol=sym, last=SimpleNamespace(turnover24h=turn))

        fut = SimpleNamespace(exchange="binance_fut", adapter=SimpleNamespace(supports=lambda s: s in {"AUSDT", "BUSDT"}))
        byb, spot = SimpleNamespace(exchange="bybit"), SimpleNamespace(exchange="binance_spot")
        fake = SimpleNamespace(lock=threading.Lock(), flows={"binance_fut": fut, "bybit": byb, "binance_spot": spot},
                               symbols={"AUSDT": mk("AUSDT", 5e6), "BUSDT": mk("BUSDT", 9e6), "INTCUSDT": mk("INTCUSDT", 1e6),
                                        "BTCUSDT": mk("BTCUSDT", 1e10), "NEWUSDT": SimpleNamespace(symbol="NEWUSDT", last=None)})
        old = config.LEARN_FLOW_TAPE_ALL
        config.LEARN_FLOW_TAPE_ALL = True
        try:
            self.assertEqual(Scanner.tape_symbols(fake, fut), ["BUSDT", "AUSDT", "INTCUSDT", "NEWUSDT"])   # по обороту, без тяжей
            self.assertEqual(Scanner.tape_symbols(fake, byb), ["INTCUSDT", "NEWUSDT"])                    # чего нет на Binance
            self.assertEqual(Scanner.tape_symbols(fake, spot), [])
            config.LEARN_FLOW_TAPE_ALL = False
            self.assertEqual(Scanner.tape_symbols(fake, fut), [])
        finally:
            config.LEARN_FLOW_TAPE_ALL = old


if __name__ == "__main__":
    unittest.main()
