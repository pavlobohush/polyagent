"""learn: стакан (снапшот/дельта, глубина, стены и их судьба), лента (минуты, крупные, выносы), озеро свечей (докачка)."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.book import Book, TradeAgg, WallTracker  # noqa: E402
from polyagent.learn.lake import KlineLake  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402


def snapshot(mid=100.0, n=20, size=10.0):
    """Ровный стакан: n уровней с шагом 0.1% по обе стороны, по size монет на уровне."""
    bids = [[f"{mid * (1 - 0.001 * i):.4f}", f"{size}"] for i in range(1, n + 1)]
    asks = [[f"{mid * (1 + 0.001 * i):.4f}", f"{size}"] for i in range(1, n + 1)]
    return {"b": bids, "a": asks}


class BookTest(unittest.TestCase):
    def test_snapshot_delta_and_depth(self):
        b = Book("X")
        b.apply("snapshot", snapshot(), 1.0)
        bid, ask = b.best()
        self.assertAlmostEqual(bid, 99.9, 3)
        self.assertAlmostEqual(ask, 100.1, 3)
        st = b.stats()
        self.assertAlmostEqual(st["spread_bps"], 20.0, 0)
        self.assertAlmostEqual(st["imb_1pct"], 0.0, 1)                      # почти симметрично (биды чуть дешевле асков)
        b.apply("delta", {"b": [[f"{99.9:.4f}", "0"]], "a": [[f"{100.1:.4f}", "50"]]}, 2.0)   # лучший бид снят, аск вырос
        self.assertAlmostEqual(b.best()[0], 99.8, 3)
        self.assertEqual(b.asks[100.1], 50.0)
        self.assertLess(b.stats()["imb_1pct"], 0)                            # асков стало больше

    def test_wall_detection_and_outcomes(self):
        b = Book("X")
        snap = snapshot()
        snap["b"][4][1] = "3000"                                               # бид на 99.5 → $298k при обычных $1k
        b.apply("snapshot", snap, 1.0)
        walls = b.walls(min_usd=2e5, ratio=8)
        self.assertEqual([(w[0], round(w[1], 1)) for w in walls], [("bid", 99.5)])
        tr = WallTracker(2e5, 8)
        self.assertEqual(tr.update(b, 1.0), [])                                # появилась — ещё не событие
        self.assertEqual(len(tr.active), 1)
        b.apply("delta", {"b": [[snap["b"][4][0], "0"]]}, 40.0)                # сняли, цена не дошла
        ev = tr.update(b, 40.0)
        self.assertEqual((ev[0]["outcome"], ev[0]["life_s"]), ("pulled", 0.0))  # жила один срез
        # вторая стена: цена проходит сквозь неё → filled
        snap2 = snapshot(mid=100.0)
        snap2["a"][2][1] = "3000"                                              # аск на 100.3
        b.apply("snapshot", snap2, 50.0)
        tr.update(b, 50.0)
        b.apply("snapshot", snapshot(mid=101.0), 80.0)                         # рынок ушёл выше 100.3, стены нет
        ev = tr.update(b, 80.0)
        self.assertEqual(ev[0]["outcome"], "filled")


class RelativeThresholdsTest(unittest.TestCase):
    def test_majors_vs_small_alts(self):
        btc = TradeAgg("BTCUSDT", big_floor=10_000, burst_floor=30_000, burst_ratio=8, turnover_per_min=50e6)   # $50M в минуту
        alt = TradeAgg("ALTUSDT", big_floor=10_000, burst_floor=30_000, burst_ratio=8, turnover_per_min=5_000)  # $5k в минуту
        self.assertGreater(btc.big_threshold(), 1e6)                             # для BTC $300k — обычная сделка
        self.assertEqual(alt.big_threshold(), 10_000)                            # для мелкой альты планка $10k
        self.assertGreater(btc.campaign_threshold(), 1e8)
        self.assertEqual(alt.campaign_threshold(), 50_000)
        for i in range(60):                                                      # у альты накопилась своя лента: $2k в минуту
            alt.add(1_800_000_000.0 + i * 60, "Buy", 1.0, 2000.0)
        self.assertAlmostEqual(alt.typical_minute(), 2000.0)
        self.assertEqual(alt.big_threshold(), 30_000)                            # 15 × медианная сделка $2k

    def test_campaign_lifecycle(self):
        a = TradeAgg("ALTUSDT", big_floor=10_000, burst_floor=1e12, burst_ratio=8, turnover_per_min=2_000, camp_floor=50_000, camp_mult=10)
        t0 = 1_800_000_000.0
        for i in range(12):                                                      # $60k покупок за 48 с при обычных $2k/мин → перетягивают
            a.add(t0 + i * 4, "Buy", 1.0 + i * 0.001, 5000.0)
        kinds = [e["kind"] for e in a.take_events()]
        self.assertIn("campaign_start", kinds)
        self.assertEqual(a.campaign.side, "Buy")
        for i in range(12, 40):                                                  # продолжают лить: $140k ещё
            a.add(t0 + i * 4, "Buy", 1.04 + i * 0.001, 5000.0)
        a.take_events()
        self.assertGreater(a.campaign.cum_usd, 150_000)
        a.tick(t0 + 40 * 4 + 35)                                                 # 35 с тишины: темп упал до нуля против пика
        kinds = [e["kind"] for e in a.take_events()]
        self.assertIn("campaign_fading", kinds)
        a.tick(t0 + 40 * 4 + 130)                                                # ещё 90+ с тишины → конец
        kinds = [e["kind"] for e in a.take_events()]
        self.assertIn("campaign_end", kinds)
        self.assertIsNone(a.campaign)
        t1 = t0 + 40 * 4 + 300                                                   # через 5 минут снова льют → волна 2
        for i in range(14):
            a.add(t1 + i * 4, "Buy", 1.1, 5000.0)
        ev = next(e for e in a.take_events() if e["kind"] == "campaign_start")
        self.assertEqual(ev["wave"], 2)
        st = a.campaign_state(t1 + 60)
        self.assertEqual((st["side"], st["wave"]), ("Buy", 2))


class TradeAggTest(unittest.TestCase):
    def test_burst_floor_follows_turnover(self):
        mk = lambda day, frac=0.005: TradeAgg("X", burst_floor=30_000, burst_floor_min=5_000, burst_floor_frac=frac, day_turnover=day)
        self.assertEqual(mk(0).burst_floor_now(), 30_000)                     # оборот неизвестен — общая планка
        self.assertEqual(mk(400_000).burst_floor_now(), 5_000)                # совсем тихая — минимум
        self.assertEqual(mk(2_000_000).burst_floor_now(), 10_000)             # 0.5% оборота
        self.assertEqual(mk(50_000_000).burst_floor_now(), 30_000)            # ликвидная — как раньше
        self.assertEqual(mk(1_000_000, frac=0).burst_floor_now(), 30_000)     # доля выключена
        self.assertEqual(TradeAgg("X", burst_floor=30_000).burst_floor_now(), 30_000)

    def _quiet(self, **kw):
        a = TradeAgg("X", burst_floor=30_000, burst_floor_min=5_000, burst_floor_frac=0.005, day_turnover=1_000_000, **kw)
        t0 = 1_800_000_000.0
        for i in range(600):                                                   # 10 минут тихой ленты: $10 каждую секунду
            a.add(t0 + i, "Buy" if i % 2 else "Sell", 10.0, 1.0)
        a.take_events()
        return a, t0 + 600

    def test_quiet_coin_burst_is_chart_only(self):
        a, t = self._quiet()
        for i in range(8):                                                     # $8k продаж за 8 с: выше планки монеты ($5k), ниже общей
            a.add(t + i, "Sell", 10.0, 100.0)
        self.assertEqual(len(a.bursts), 1)
        self.assertEqual(a.bursts[0]["side"], "Sell")
        self.assertLess(a.bursts[0]["usd"], 30_000)
        self.assertNotIn("burst", [e["kind"] for e in a.take_events()])        # в сигналы и Telegram не идёт
        b = TradeAgg("X", burst_floor=30_000)                                  # без скидки тихой монете такого выноса нет
        t0 = 1_800_000_000.0
        for i in range(600):
            b.add(t0 + i, "Buy" if i % 2 else "Sell", 10.0, 1.0)
        for i in range(8):
            b.add(t0 + 600 + i, "Sell", 10.0, 100.0)
        self.assertEqual(b.bursts, [])

    def test_quiet_coin_burst_grows_into_signal(self):
        a, t = self._quiet()
        for i in range(8):                                                     # $40k за 8 с: сначала пересекает $5k, потом общие $30k
            a.add(t + i, "Sell", 10.0, 500.0)
        ev = [e for e in a.take_events() if e["kind"] == "burst"]
        self.assertEqual(len(ev), 1)                                           # сигнал по общей планке не потерян
        self.assertGreaterEqual(ev[0]["usd"], 30_000)
        self.assertEqual(ev[0]["strength"], 1)
        self.assertEqual(len(a.bursts), 1)                                     # и это одна строка, а не две
        self.assertGreaterEqual(a.bursts[0]["usd"], 30_000)

    def test_quiet_coin_signal_after_row_flushed(self):
        a, t = self._quiet()
        for i in range(3):
            a.add(t + i, "Sell", 10.0, 250.0)                                  # $7.5k — строка для графика
        self.assertEqual(len(a.take_bursts()), 1)                              # ушла в базу
        for i in range(3, 9):
            a.add(t + i, "Sell", 10.0, 600.0)                                  # ещё $36k в том же окне → сигнал и своя строка
        self.assertEqual(len([e for e in a.take_events() if e["kind"] == "burst"]), 1)
        self.assertEqual(len(a.bursts), 1)

    def test_liquid_coin_burst_as_before(self):
        a = TradeAgg("X", burst_floor=30_000, burst_floor_min=5_000, burst_floor_frac=0.005, day_turnover=80_000_000)
        t0 = 1_800_000_000.0
        for i in range(600):
            a.add(t0 + i, "Buy" if i % 2 else "Sell", 10.0, 1.0)
        for i in range(8):                                                     # $8k: у ликвидной монеты это не вынос
            a.add(t0 + 600 + i, "Sell", 10.0, 100.0)
        self.assertEqual(a.bursts, [])
        for i in range(8):                                                     # $40k → вынос и сигнал разом
            a.add(t0 + 700 + i, "Sell", 10.0, 500.0)
        self.assertEqual(len(a.bursts), 1)
        self.assertEqual(len([e for e in a.take_events() if e["kind"] == "burst"]), 1)

    def test_minutes_big_and_burst(self):
        a = TradeAgg("X", big_floor=50_000, burst_floor=100_000, burst_ratio=8)
        t0 = 1_800_000_000.0
        for i in range(600):                                                   # 10 минут ровной ленты: $1k каждую секунду
            a.add(t0 + i, "Buy" if i % 2 else "Sell", 10.0, 100.0)
        self.assertEqual(a.bursts, [])
        self.assertGreater(a.baseline, 0)
        a.add(t0 + 600, "Sell", 10.0, 6000.0)                                  # одна сделка $60k → крупная
        self.assertEqual(len(a.big), 1)
        for i in range(8):                                                     # ещё $160k продаж за 8 с → вынос
            a.add(t0 + 601 + i, "Sell", 9.9, 2000.0)
        self.assertEqual(len(a.bursts), 1)
        self.assertEqual(a.bursts[0]["side"], "Sell")
        self.assertGreaterEqual(a.bursts[0]["usd"], 100_000)
        mins = a.flush_minutes(t0 + 660)
        self.assertEqual(len(mins), 11)                                        # минуты до t0+600 включительно закрыты
        m = mins[0]
        self.assertEqual(m.n, 60)
        self.assertAlmostEqual(m.buy_usd + m.sell_usd, 60_000)
        self.assertAlmostEqual(m.vwap, 10.0)
        self.assertEqual(len(a.take_big()), 1)
        self.assertEqual(a.big, [])
        buy, sell = a.flow_between(t0, t0 + 59)                                # первая минута: 30 покупок и 30 продаж по $1k
        self.assertAlmostEqual(buy, 30_000)
        self.assertAlmostEqual(sell, 30_000)


class SignalsTest(unittest.TestCase):
    def test_tape_events(self):
        a = TradeAgg("X", big_floor=50_000, burst_floor=1e9, burst_ratio=8, camp_floor=1e12)
        t0 = 1_800_000_000.0
        a.add(t0, "Buy", 10.0, 30_000.0)                                        # $300k — одна сделка впятеро больше порога
        kinds = [e["kind"] for e in a.take_events()]
        self.assertEqual(kinds, ["big_trade"])
        for i in range(3):                                                     # три крупные покупки за 5 минут → серия
            a.add(t0 + 10 + i, "Buy", 10.0, 6_000.0)
        self.assertEqual([e["kind"] for e in a.take_events()], ["big_cluster"])
        a.add(t0 + 20, "Buy", 10.0, 6_000.0)                                   # кулдаун серии 10 минут
        self.assertEqual(a.take_events(), [])

    def test_wall_signals_and_describe(self):
        from polyagent.learn.flow import FlowCollector, describe
        got = []
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["X"], log=lambda *a: None, on_event=got.append, wall_quiet_s=0)
        fc.db = sqlite3.connect(":memory:")
        fc.db.executescript(__import__("polyagent.learn.flow", fromlist=["SCHEMA"]).SCHEMA)
        b = fc.books["X"]
        snap = snapshot()
        snap["a"][2][1] = "3000"                                               # аск-стена на 100.3 ($300k)
        b.apply("snapshot", snap, 1.0)
        fc._snapshot("X", b, 1.0)                                              # первый срез: стена замечена, но не объявлена
        fc._emit_events()
        self.assertEqual(got, [])
        b.apply("delta", {}, 11.0)
        fc._snapshot("X", b, 11.0)                                             # второй срез → сигнал «стена»
        fc._emit_events()
        self.assertEqual([e["kind"] for e in got], ["wall_new"])
        self.assertIn("стена $301k на асках", got[0]["text"])   # 3000 × 100.3
        for i in range(70):                                                    # покупками бьют в стену: $350k за минуту
            fc.trades["X"].add(20.0 + i * 0.5, "Buy", 100.3, 50.0)
        b.apply("delta", {}, 70.0)
        fc._snapshot("X", b, 70.0)                                             # стена всё ещё стоит: жила уже больше минуты
        fc._emit_events()
        b.apply("snapshot", snapshot(mid=100.0), 80.0)                         # стену сняли у самой цены
        fc._snapshot("X", b, 80.0)
        fc._emit_events()
        self.assertEqual([e["kind"] for e in got], ["wall_new", "spoof"])
        self.assertIn("спуф", got[1]["text"])
        self.assertEqual(fc.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 2)
        self.assertTrue(describe({"kind": "burst", "side": "Sell", "usd": 400_000, "ratio": 9, "price": 1.5}).startswith("вынос продажами"))


class DynamicSymbolsTest(unittest.TestCase):
    def test_set_symbols_adds_and_removes(self):
        from polyagent.learn.flow import FlowCollector
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A", "B", "C"], per_conn=2, max_symbols=4, log=lambda *a: None)
        self.assertEqual(sorted(fc.symbols), ["A", "B", "C"])
        self.assertEqual(sum(len(s["symbols"]) for s in fc.slots), 3)
        fc.trades["C"].add(1_800_000_000.0, "Buy", 10.0, 1.0)                 # накопленная минута у монеты, которую уберём
        added, removed = fc.set_symbols(["A", "B", "D", "E", "F"], {"D": "всплеск"})   # F не влезает в max_symbols=4
        self.assertEqual((added, removed), (["D", "E"], ["C"]))
        self.assertEqual(sorted(fc.symbols), ["A", "B", "D", "E"])
        self.assertNotIn("C", fc.books)
        self.assertIn("D", fc.trades)
        self.assertEqual(sum(len(s["symbols"]) for s in fc.slots), 4)
        self.assertTrue(all(len(s["symbols"]) <= 2 for s in fc.slots))      # новые монеты ушли в наименее загруженный слот
        self.assertEqual(fc.stats["subs_added"], 2)
        self.assertEqual(fc.set_symbols(["A", "B", "D", "E"]), ([], []))     # без изменений — ничего не делает


class PruneTest(unittest.TestCase):
    def test_prune_by_age(self):
        from polyagent.learn.flow import SCHEMA, prune
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        now = 1_800_000_000.0
        db.execute("INSERT INTO book_snap VALUES ('X', ?, 1,1,1,1,1,1,0,0,0)", (int(now - 40 * 86400),))   # старше 30 дн
        db.execute("INSERT INTO book_snap VALUES ('X', ?, 1,1,1,1,1,1,0,0,0)", (int(now - 10 * 86400),))
        db.execute("INSERT INTO bursts(ts, symbol, side, usd, ratio, price) VALUES (?, 'X', 'Sell', 1, 1, 1)", (now - 200 * 86400,))
        db.execute("INSERT INTO bursts(ts, symbol, side, usd, ratio, price) VALUES (?, 'X', 'Sell', 1, 1, 1)", (now - 5 * 86400,))
        n = prune(db, now, 30, 120, 365)
        self.assertEqual(n, 2)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM book_snap").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM bursts").fetchone()[0], 1)


class FakeApi:
    def __init__(self, step):
        self.step = step
        self.calls = []

    def klines_range(self, symbol, iv, start, end):
        self.calls.append((symbol, iv, start, end))
        t = int(start // self.step) * self.step
        out = []
        while t <= end:                                                        # последняя — незакрытая
            out.append(Bar(t, 1, 2, 0.5, 1.5, 10, 100))
            t += self.step
        return out


class LakeTest(unittest.TestCase):
    def test_sync_closed_only_and_resume(self):
        d = tempfile.mkdtemp()
        lake = KlineLake(Path(d) / "k.db")
        api = FakeApi(3600)
        now = 1_800_000_000.0 + 1800                                           # середина часа
        n = lake.sync_symbol(api, "XUSDT", "60", days=1, now=now)
        self.assertEqual(n, 24)                                                # сутки закрытых часов, незакрытый отброшен
        self.assertEqual(lake.last_ts("XUSDT", "60"), int(now // 3600) * 3600 - 3600)
        n2 = lake.sync_symbol(api, "XUSDT", "60", days=1, now=now)
        self.assertEqual(n2, 0)                                                # свежо — запроса нет
        self.assertEqual(len(api.calls), 1)
        n3 = lake.sync_symbol(api, "XUSDT", "60", days=1, now=now + 2 * 3600)  # прошло два часа
        self.assertEqual(n3, 2)
        self.assertEqual(api.calls[-1][2], lake.last_ts("XUSDT", "60") - 3600)  # докачка от последней свечи
        bars = lake.load("XUSDT", "60", start=now - 5 * 3600)
        self.assertEqual(len(bars), 6)
        self.assertEqual(lake.status()["60"]["bars"], 26)
        lake.db.close()


if __name__ == "__main__":
    unittest.main()


class ImportanceTest(unittest.TestCase):
    """Третий уровень важности (→ Telegram): крупное перетягивание и его затухание, экстремальные сделки; остальное — дашборд."""

    def test_big_trade_levels(self):
        a = TradeAgg("ALTUSDT", big_floor=10_000, turnover_per_min=2_000, big_tg=200_000)   # крупная = $10k, событие от $50k
        t0 = 1_800_000_000.0
        a.add(t0, "Sell", 1.0, 60_000.0)
        a.add(t0 + 1, "Sell", 1.0, 250_000.0)
        ev = [e for e in a.take_events() if e["kind"] == "big_trade"]
        self.assertEqual([e["strength"] for e in ev], [2, 3])                  # $60k — сильная, $250k — супер важная

    def test_campaign_big_then_fading_is_important(self):
        a = TradeAgg("ALTUSDT", big_floor=1e12, burst_floor=1e12, turnover_per_min=2_000, camp_floor=50_000, camp_mult=10, camp_big=300_000)
        t0 = 1_800_000_000.0
        for i in range(12):                                                      # $60k за 48 с → перетягивание (strength 2)
            a.add(t0 + i * 4, "Buy", 1.0, 5000.0)
        self.assertEqual([(e["kind"], e["strength"]) for e in a.take_events()], [("campaign_start", 2)])
        for i in range(12, 70):                                                  # льют дальше: за $300k → «крупное» (3), один раз
            a.add(t0 + i * 4, "Buy", 1.0, 5000.0)
        kinds = [(e["kind"], e["strength"]) for e in a.take_events()]
        self.assertEqual(kinds.count(("campaign_big", 3)), 1)
        self.assertTrue(a.campaign.big_sent)
        a.tick(t0 + 70 * 4 + 35)                                                 # затухание крупного — тоже важно
        fading = next(e for e in a.take_events() if e["kind"] == "campaign_fading")
        self.assertEqual(fading["strength"], 3)
        from polyagent.learn.flow import describe
        self.assertIn("крупное перетягивание вверх", describe({"kind": "campaign_big", "side": "Buy", "usd": 310_000, "duration_s": 240,
                                                                "ratio": 155, "rate": 20_000, "change": 0.012, "start_price": 1.0, "wave": 1}))

    def test_small_campaign_stays_strength_two(self):
        a = TradeAgg("ALTUSDT", big_floor=1e12, burst_floor=1e12, turnover_per_min=2_000, camp_floor=50_000, camp_mult=10, camp_big=300_000)
        t0 = 1_800_000_000.0
        for i in range(30):                                                      # $150k всего — заметно, но не для Telegram
            a.add(t0 + i * 4, "Buy", 1.0, 5000.0)
        a.tick(t0 + 30 * 4 + 35)
        self.assertEqual(max(e["strength"] for e in a.take_events()), 2)


class WallQuietTest(unittest.TestCase):
    def test_preexisting_walls_not_announced(self):
        from polyagent.learn.flow import SCHEMA, FlowCollector
        got = []
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["X"], log=lambda *a: None, on_event=got.append, wall_quiet_s=90)
        fc.db = sqlite3.connect(":memory:")
        fc.db.executescript(SCHEMA)
        b = fc.books["X"]
        snap = snapshot()
        snap["a"][2][1] = "3000"                                               # стена уже стоит, когда мы подключились
        b.apply("snapshot", snap, 1.0)
        fc._snapshot("X", b, 1.0)
        b.apply("delta", {}, 11.0)
        fc._snapshot("X", b, 11.0)
        fc._emit_events()
        self.assertEqual(got, [])                                              # не новость
        b.apply("delta", {"b": [["99.8", "3000"]]}, 200.0)                     # а вот эта появилась при нас
        fc._snapshot("X", b, 200.0)
        b.apply("delta", {}, 210.0)
        fc._snapshot("X", b, 210.0)
        fc._emit_events()
        self.assertEqual([(e["kind"], e["side"]) for e in got], [("wall_new", "bid")])


class OwnTurnoverTest(unittest.TestCase):
    def test_exchange_turnover_beats_scanner_seeds(self):
        from polyagent.learn.flow import FlowCollector
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "fb.db", ["AUSDT"], exchange="binance_spot", universe={"AUSDT", "BUSDT"},
                           seeds={"AUSDT": 1440 * 100.0}, log=lambda *a: None)
        self.assertAlmostEqual(fc.trades["AUSDT"].turnover_per_min, 100.0)     # пока только сид сканера (Bybit)
        fc.adapter.load_turnover = lambda timeout=20: {"AUSDT": 1440 * 5000.0}   # оборот с самой биржи в 50 раз больше
        fc.refresh_turnover()
        self.assertAlmostEqual(fc.trades["AUSDT"].turnover_per_min, 5000.0)
        fc.set_symbols(["AUSDT", "BUSDT"], seeds={"AUSDT": 1440 * 100.0, "BUSDT": 1440 * 70.0})
        self.assertAlmostEqual(fc.trades["AUSDT"].turnover_per_min, 5000.0)    # сид сканера не перебивает оборот биржи
        self.assertAlmostEqual(fc.trades["BUSDT"].turnover_per_min, 70.0)      # биржа про BUSDT ничего не дала → сид сканера
