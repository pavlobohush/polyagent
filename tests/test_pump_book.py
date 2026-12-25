"""Запись стакана по монетам разгона (12.11): лестница уровней, «дела», которые переживают чистку, закрепление кандидатов."""
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.learn.book import LADDER_EDGES, Book  # noqa: E402
from polyagent.learn.flow import SCHEMA, FlowCollector, prune, unpack_levels  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.pump_fade import PumpFade, PumpParams  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731


def book(mid=100.0):
    """Стакан вокруг 100: биды 99.99 / 99.92 / 99.1 / 95.5 / 85.0, аски 100.01 / 100.17 / 103.0."""
    b = Book("X")
    b.apply("snapshot", {"b": [["99.99", "10"], ["99.92", "20"], ["99.1", "30"], ["95.5", "40"], ["85", "50"]],
                         "a": [["100.01", "5"], ["100.17", "7"], ["103", "9"]]}, 1.0)
    return b


def quiet_bars(n=260, price=1.0, hourly_turnover=40_000.0, now=T0):
    out = [Bar(now - (n - i) * H, price, price * 1.002, price * 0.998, price, 1.0, hourly_turnover) for i in range(n)]
    return out + [Bar(now, price, price, price, price, 1.0, 0.0)]


class Ladder(unittest.TestCase):
    def test_bins_by_distance_from_mid(self):
        lad = book().ladder()
        self.assertAlmostEqual(lad["mid"], 100.0)
        self.assertEqual((lad["bid"], lad["ask"]), (99.99, 100.01))
        self.assertAlmostEqual(lad["bid_usd"], 999.9)
        self.assertAlmostEqual(lad["ask_usd"], 500.05)
        self.assertEqual(len(lad["bids"]), len(LADDER_EDGES))
        k = lambda dist: next(i for i, e in enumerate(LADDER_EDGES) if dist <= e)
        self.assertAlmostEqual(lad["bids"][k(0.0001)], 999.9)                  # 99.99 — первая полоса (до 0.05%)
        self.assertAlmostEqual(lad["bids"][k(0.0008)], 99.92 * 20)             # 99.92 — 0.08% от середины, полоса 0.05–0.1%
        self.assertAlmostEqual(lad["bids"][k(0.009)], 99.1 * 30)               # 99.1 — 0.9%, полоса 0.75–1%
        self.assertAlmostEqual(lad["bids"][k(0.045)], 95.5 * 40)               # 95.5 — 4.5%, полоса 4–6%
        self.assertAlmostEqual(sum(lad["bids"]), 999.9 + 1998.4 + 2973 + 3820)  # 85 (15% от цены) за последней границей — не пишется
        self.assertAlmostEqual(lad["asks"][k(0.0017)], 100.17 * 7)
        self.assertAlmostEqual(sum(lad["asks"]), 500.05 + 701.19 + 927)
        self.assertIsNone(Book("Y").ladder())                                  # пустой стакан


class Collector(unittest.TestCase):
    def collector(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["X", "Y"], log=QUIET)
        fc.db = sqlite3.connect(":memory:")
        fc.db.executescript(SCHEMA)
        return fc

    def test_ladder_is_written_only_for_detail_symbols(self):
        fc = self.collector()
        for sym in ("X", "Y"):
            fc.books[sym].apply("snapshot", {"b": [["99.99", "10"], ["99", "30"]], "a": [["100.01", "5"]]}, 1.0)
        fc.set_detail(["X"])
        fc._snapshot("X", fc.books["X"], 10.0)
        fc._snapshot("Y", fc.books["Y"], 10.0)
        fc._snapshot("X", fc.books["X"], 20.0)
        self.assertEqual(fc.db.execute("SELECT COUNT(*) FROM book_snap").fetchone()[0], 3)       # обычные срезы — у обеих
        rows = fc.db.execute("SELECT symbol, ts, mid, bid, bid_usd, ask, ask_usd, bids, asks FROM book_levels ORDER BY ts").fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [("X", 10), ("X", 20)])                   # лестница — только у закреплённой
        bids, asks = unpack_levels(rows[0][7]), unpack_levels(rows[0][8])
        self.assertEqual((len(bids), len(asks)), (len(LADDER_EDGES), len(LADDER_EDGES)))
        self.assertAlmostEqual(sum(bids), 999.9 + 2970, places=1)
        self.assertAlmostEqual(sum(asks), 500.05, places=2)
        self.assertEqual(fc.stats["levels"], 2)
        fc.set_detail([])                                                                       # сняли с подробной записи
        fc._snapshot("X", fc.books["X"], 30.0)
        self.assertEqual(fc.db.execute("SELECT COUNT(*) FROM book_levels").fetchone()[0], 2)

    def test_keep_range_extends_and_waits_for_the_db(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["X"], log=QUIET)
        self.assertFalse(fc.keep_range("X", 100.0, 200.0, "разгон"))          # коллектор ещё не открыл базу
        fc.db = sqlite3.connect(":memory:")
        fc.db.executescript(SCHEMA)
        self.assertTrue(fc.keep_range("X", 100.0, 200.0, "разгон"))
        self.assertTrue(fc.keep_range("X", 150.0, 400.0, "разгон"))            # пересекается — то же дело, продлили
        self.assertTrue(fc.keep_range("X", 1000.0, 1100.0, "разгон"))          # новый разгон той же монеты — отдельное дело
        self.assertTrue(fc.keep_range("Y", 100.0, 200.0, "разгон"))
        self.assertEqual(fc.db.execute("SELECT symbol, t0, t1 FROM keep ORDER BY symbol, t0").fetchall(),
                         [("X", 100.0, 400.0), ("X", 1000.0, 1100.0), ("Y", 100.0, 200.0)])


class CommandsDuringConnect(unittest.TestCase):
    """Монеты книги разгона закрепляются на первом же тике — пока соединение с биржей ещё устанавливается. Команда подписки,
    пришедшая в это окно, не должна теряться (раньше очередь сбрасывалась после подключения)."""

    def test_queued_commands_are_replayed_without_duplicates(self):
        import asyncio

        calls = []

        class Adapter:
            async def subscribe(self, ws, syms, role, trades_only=False):
                calls.append(("+", tuple(syms)))

            async def unsubscribe(self, ws, syms, role, trades_only=False):
                calls.append(("-", tuple(syms)))

        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A"], log=QUIET)
        fc.adapter = Adapter()

        async def run():
            q = asyncio.Queue()
            for cmd in (("subscribe", "A"),        # уже в наборе, с которым соединение подписалось, — пропустить
                        ("subscribe", "PUMP"),     # пришла, пока подключались, — выполнить
                        ("unsubscribe", "GONE"),   # на неё не подписывались — пропустить
                        ("unsubscribe", "A"),      # настоящая отписка
                        ("subscribe", "PUMP")):    # повтор — пропустить
                q.put_nowait(cmd)
            task = asyncio.create_task(fc._commands(None, q, "", False, {"A"}))
            for _ in range(20):
                await asyncio.sleep(0)
            task.cancel()
        asyncio.run(run())
        self.assertEqual(calls, [("+", ("PUMP",)), ("-", ("A",))])


class BybitSubscribesPerCoin(unittest.TestCase):
    """Bybit отклоняет всю подписку, если в ней есть монета, которой на нём нет. При пачках по десять тем такая монета молча
    лишала стакана соседей по пачке — 12.11 так осталась без стакана Bybit сделка книги разгона KGEN."""

    def test_one_message_per_coin_and_refusals_are_logged(self):
        import asyncio
        import json

        from polyagent.learn.flow import BybitWS

        logged = []
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["KGENUSDT"], log=logged.append)
        ad = BybitWS(fc)

        class WS:
            sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        async def run():
            ws = WS()
            await ad.subscribe(ws, ["KGENUSDT", "IDOLUSDT", "PRLUSDT"])
            self.assertEqual([m["args"] for m in ws.sent],
                             [["publicTrade.KGENUSDT", "allLiquidation.KGENUSDT", "orderbook.200.KGENUSDT"],
                              ["publicTrade.IDOLUSDT", "allLiquidation.IDOLUSDT", "orderbook.200.IDOLUSDT"],
                              ["publicTrade.PRLUSDT", "allLiquidation.PRLUSDT", "orderbook.200.PRLUSDT"]])
            ws.sent.clear()
            await ad.subscribe(ws, [f"C{k}USDT" for k in range(40)], trades_only=True)     # лента по многим монетам — тоже по одной
            self.assertEqual((len(ws.sent), ws.sent[7]["args"]), (40, ["publicTrade.C7USDT", "allLiquidation.C7USDT"]))
            refusal = json.dumps({"success": False, "ret_msg": "error:handler not found,topic:orderbook.200.IDOLUSDT", "op": "subscribe"})
            await ad.handle(ws, refusal)
            await ad.handle(ws, refusal)                                                    # тот же отказ второй раз в лог не пишем
            await ad.handle(ws, json.dumps({"success": True, "ret_msg": "", "op": "subscribe"}))
        asyncio.run(run())
        self.assertEqual(len(logged), 1)
        self.assertIn("подписка отклонена", logged[0])
        self.assertIn("IDOLUSDT", logged[0])


class PruneKeepsCases(unittest.TestCase):
    def test_rows_inside_a_case_survive(self):
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        now = 1_800_000_000.0
        d = 86400
        case0, case1 = now - 50 * d, now - 46 * d                              # разгон PUMP полтора месяца назад
        db.execute("INSERT INTO keep VALUES ('PUMP', ?, ?, 'разгон')", (case0, case1))
        for sym in ("PUMP", "OTHER"):
            for ts in (now - 48 * d, now - 40 * d, now - 1 * d):               # внутри дела / после дела / вчера
                db.execute("INSERT INTO flow_1m VALUES (?, ?, 1, 1, 1, 0, 1, 1)", (sym, int(ts)))
                db.execute("INSERT INTO book_snap VALUES (?, ?, 1,1,1,1,1,1,0,0,0)", (sym, int(ts)))
                db.execute("INSERT INTO book_levels VALUES (?, ?, 1,1,1,1,1, x'00', x'00')", (sym, int(ts)))
        prune(db, now, 30, 120, 365, keep_tape_minutes_days=3, book_symbols=[])
        left = lambda t: sorted((s, round((now - ts) / d)) for s, ts in db.execute(f"SELECT symbol, ts FROM {t}"))
        want = [("OTHER", 1), ("PUMP", 1), ("PUMP", 48)]                       # старое удалено, кроме строк внутри дела
        self.assertEqual(left("flow_1m"), want)                                # минуты ленты: правило трёх дней дело не трогает
        self.assertEqual(left("book_snap"), want)                              # срезы стакана: правило 30 дней тоже
        self.assertEqual(left("book_levels"), want)
        prune(db, now + 400 * d, 30, 120, 365, keep_tape_minutes_days=3, book_symbols=[])   # через год дело закрывается само
        self.assertEqual(db.execute("SELECT COUNT(*) FROM keep").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM flow_1m").fetchone()[0], 0)

    def test_old_database_without_new_tables(self):
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        db.executescript("DROP TABLE keep; DROP TABLE book_levels;")
        db.execute("INSERT INTO book_snap VALUES ('X', 1, 1,1,1,1,1,1,0,0,0)")
        self.assertEqual(prune(db, 1_800_000_000.0, 30, 120, 365, keep_tape_minutes_days=3, book_symbols=[]), 1)


class Candidates(unittest.TestCase):
    def test_detector_marks_coins_close_to_the_condition(self):
        d, b = PumpFade(), quiet_bars()
        d.on_tick("AUSDT", b, 1.05, 6e6, T0 + 10)                               # рост 5% — ещё далеко
        self.assertEqual(d.watch, {})
        d.on_tick("AUSDT", b, 1.08, 3e6, T0 + 20)                               # рост есть, оборот всего ×3
        self.assertEqual(d.watch, {})
        self.assertIsNone(d.on_tick("AUSDT", b, 1.08, 5e6, T0 + 30))            # +8% и ×5.2 — кандидат, но ещё не сигнал
        self.assertEqual(d.watch, {"AUSDT": T0 + 30})
        self.assertIsNotNone(d.on_tick("AUSDT", b, 1.13, 1e7, T0 + 40))         # сам разгон — тоже «близко»
        self.assertEqual(d.watch, {"AUSDT": T0 + 40})
        liquid = quiet_bars(hourly_turnover=200_000.0)                          # обычно ликвидная монета — не наш кандидат
        d.on_tick("BUSDT", liquid, 1.2, 1e8, T0 + 10)
        self.assertNotIn("BUSDT", d.watch)
        off = PumpFade(PumpParams(watch_mult=0.0))
        off.on_tick("AUSDT", b, 1.2, 1e7, T0 + 10)
        self.assertEqual(off.watch, {})


class FakeFlow:
    def __init__(self, ready=True):
        self.ready, self.kept, self.detail, self.symbols, self.tape, self.label, self.exchange = ready, [], None, [], [], "Fake", "bybit"

    def keep_range(self, symbol, t0, t1, why=""):
        if self.ready:
            self.kept.append((symbol, t0, t1, why))
        return self.ready

    def set_symbols(self, desired, why=None, seeds=None, tape=None):
        self.symbols, self.why = list(desired), dict(why or {})
        return [], []

    def set_detail(self, symbols):
        self.detail = set(symbols)


class ScannerPins(unittest.TestCase):
    def scanner(self):
        sc = Scanner.__new__(Scanner)
        sc.log, sc.lock, sc.symbols, sc.flow_pins, sc.pump_pins, sc._pump_todo, sc._flow_dirty = QUIET, threading.Lock(), {}, {}, {}, [], False
        sc.flows = {"bybit": FakeFlow()}
        return sc

    def test_candidate_is_pinned_and_refreshed_up_to_the_limit(self):
        sc = self.scanner()
        now = 1000.0
        sc._pump_candidate("AUSDT", now)
        self.assertEqual(sc.pump_pins["AUSDT"], (now + config.PAPER_PUMP_WATCH_H * H, "кандидат в разгон"))
        self.assertTrue(sc._flow_dirty)
        sc._flow_dirty = False
        sc._pump_candidate("AUSDT", now + 600)                                  # всё ещё близко — продлили, подписки не трогаем
        self.assertEqual(sc.pump_pins["AUSDT"][0], now + 600 + config.PAPER_PUMP_WATCH_H * H)
        self.assertFalse(sc._flow_dirty)
        for k in range(config.PAPER_PUMP_WATCH_MAX + 5):
            sc._pump_candidate(f"C{k}USDT", now)
        self.assertEqual(sum(1 for u, w in sc.pump_pins.values() if w == "кандидат в разгон"), config.PAPER_PUMP_WATCH_MAX)

    def test_trade_keeps_the_book_until_the_end_and_opens_a_case(self):
        sc = self.scanner()
        now = 5_000_000.0
        sc._pump_candidate("AUSDT", now - 600)
        until = now + (config.PAPER_PUMP_HOLD_H + config.PAPER_PUMP_KEEP_AFTER_H) * H
        sc._pump_case("AUSDT", now, until)                                      # разгон начался: вход или пропуск по форме
        self.assertEqual(sc.pump_pins["AUSDT"], (until, "сделка книги разгона"))
        sc._pump_candidate("AUSDT", now + 60)                                   # «кандидат» сделку не понижает и не укорачивает
        self.assertEqual(sc.pump_pins["AUSDT"], (until, "сделка книги разгона"))
        self.assertEqual(sc.pump_book_symbols(now), {"AUSDT": "сделка книги разгона"})
        sc._pump_book_sync()
        flow = sc.flows["bybit"]
        self.assertEqual(flow.kept, [("AUSDT", now - config.PAPER_PUMP_KEEP_BEFORE_H * H, until, "разгон")])
        self.assertEqual((sc._pump_todo, sc._flow_dirty), ([], False))
        self.assertEqual(sc.pump_book_symbols(until + 1), {})                   # после конца сделки и запаса закрепление снято

    def test_case_waits_until_the_collector_is_ready(self):
        sc = self.scanner()
        sc.flows = {"bybit": FakeFlow(ready=False)}
        sc._pump_case("AUSDT", 1000.0, 2000.0)
        sc._pump_book_sync()
        self.assertEqual(len(sc._pump_todo), 1)                                 # сборщик ещё не открыл базу — дело осталось в очереди
        sc.flows["bybit"].ready = True
        sc._pump_book_sync()
        self.assertEqual((sc._pump_todo, len(sc.flows["bybit"].kept)), ([], 1))

    def test_pinned_coins_get_the_book_and_the_ladder(self):
        sc = self.scanner()
        now = __import__("time").time()
        sc.pump_pins = {"TRADEUSDT": (now + 100, "сделка книги разгона"), "CANDUSDT": (now + 100, "кандидат в разгон"), "OLDUSDT": (now - 5, "кандидат в разгон")}
        sc.flow_pins = {"BTNUSDT": now + 100}
        chosen, why = sc.flow_symbols()
        self.assertEqual(chosen, ["TRADEUSDT", "BTNUSDT", "CANDUSDT"])           # сделки книги — первыми, истёкшие не берём
        self.assertEqual((why["TRADEUSDT"], why["CANDUSDT"], why["BTNUSDT"]), ("сделка книги разгона", "кандидат в разгон", "по кнопке «следить»"))
        sc._refresh_flow()
        self.assertEqual(sc.flows["bybit"].detail, {"TRADEUSDT", "CANDUSDT"})   # лестница — только монетам разгона

    def test_candidates_for_the_dashboard(self):
        """На вкладке «Разгон» таблица: кто близко к разгону, чего не хватает, что будет."""
        sc = self.scanner()
        sc.pump, sc.tradfi = PumpFade(), {"SOXLUSDT"}
        sc.paper_pump = SimpleNamespace(on_signal=lambda *a, **k: None, positions={})
        now = T0 + 600
        bars = quiet_bars()
        for sym, price, turn in (("WAITUSDT", 1.08, 5.5e6), ("BIGUSDT", 1.09, 8.6e6), ("FARUSDT", 1.02, 6e6)):
            sc._pump_fade(SimpleNamespace(symbol=sym, bars=bars), SimpleNamespace(last=1.0, turnover24h=1e6), now - 60)
            sc._pump_fade(SimpleNamespace(symbol=sym, bars=bars), SimpleNamespace(last=price, turnover24h=turn), now)
        sc.pump.last["BIGUSDT"] = now - 10 * H                                  # по ней сигнал был 10 часов назад — пауза 48 ч
        rows = sc.pump_candidates(now + 120)
        self.assertEqual([r["symbol"] for r in rows], ["BIGUSDT", "WAITUSDT"])    # по убыванию оборота к норме; FAR далеко — не кандидат
        big, wait = rows
        self.assertAlmostEqual(wait["r24"], 0.08)
        self.assertAlmostEqual(wait["mult"], 5.5e6 / 960_000)
        self.assertAlmostEqual(wait["base"], 960_000)
        self.assertEqual((wait["hot"], wait["shape"], wait["status"], wait["seen"]), (0, "sharp", "ждём условие", 120))
        self.assertEqual(big["status"], "пауза после прошлого сигнала, ещё 38 ч")
        sc.paper_pump.positions["WAITUSDT"] = object()
        self.assertEqual(sc.pump_candidates(now + 120)[1]["status"], "уже в сделке")
        sc.paper_pump.positions.clear()
        sc.pump.active.add("WAITUSDT")                                          # условие выполнено, но разгон шёл ещё на старте сканера
        self.assertIn("входа не будет", sc.pump_candidates(now + 120)[1]["status"])
        self.assertEqual(sc.pump_candidates(now + 7 * H), [])                   # закрепление истекло — из таблицы ушли

    def test_tape_delta_goes_into_the_trade_snapshot(self):
        from polyagent.learn.book import TradeAgg
        sc = self.scanner()
        now = 1_800_000_000.0
        agg = TradeAgg("AUSDT")
        agg.add(now - 50 * 60, "Buy", 1.0, 6000.0)                              # час назад покупали
        agg.add(now - 40 * 60, "Sell", 1.0, 2000.0)
        agg.add(now - 5 * 60, "Sell", 1.0, 3000.0)                              # последние 15 минут давят продажами
        agg.add(now - 2 * 60, "Buy", 1.0, 1000.0)
        fake = FakeFlow()
        fake.lock, fake.trades, fake.exchange = threading.Lock(), {"AUSDT": agg}, "binance_fut"
        sc.flows = {"binance_fut": fake}
        got = sc._pump_tape("AUSDT", now)
        self.assertEqual(got, {"d15": -0.5, "d60": round((7000 - 5000) / 12000, 3), "tape60": 12000, "tape": "binance_fut"})
        self.assertEqual(sc._pump_tape("NOTAPEUSDT", now), {})                   # монету никто не слушает — снимок просто без ленты
        sc.flows = {}
        self.assertEqual(sc._pump_tape("AUSDT", now), {})

    def test_detector_candidate_reaches_the_pins(self):
        sc = self.scanner()
        sc.pump, sc.tradfi, sc.paper_pump = PumpFade(), {"SOXLUSDT"}, SimpleNamespace(on_signal=lambda *a, **k: None)
        st = SimpleNamespace(symbol="AUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1e6), T0 + 10)
        self.assertEqual(sc.pump_pins, {})
        sc._pump_fade(st, SimpleNamespace(last=1.08, turnover24h=5.5e6), T0 + 20)   # близко к условию
        self.assertEqual(sc.pump_pins["AUSDT"][1], "кандидат в разгон")
        sc._pump_fade(st, SimpleNamespace(last=1.13, turnover24h=1.0e7), T0 + 30)   # разгон начался
        self.assertEqual(sc.pump_pins["AUSDT"][1], "сделка книги разгона")
        self.assertEqual([t[0] for t in sc._pump_todo], ["AUSDT"])


if __name__ == "__main__":
    unittest.main()
