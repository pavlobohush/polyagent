"""Расчётные зоны (ликвидации по приросту OI и плечам, стопы за равными хаями/лоями), трекер ликвидаций и их запись коллектором."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from polyagent.learn.book import LiqTracker
from polyagent.learn.flow import SCHEMA, FlowCollector
from polyagent.market.bybit import Bar
from polyagent.market.zones import liq_levels, stop_zones

H = 3600
T0 = 1_800_000_000


def bars(prices, turnover=1e5):
    return [Bar(T0 + i * H, p, p * 1.002, p * 0.998, p, 10.0, turnover) for i, p in enumerate(prices)]


def setb(bs, i, h=None, lo=None):
    b = bs[i]
    bs[i] = Bar(b.ts, b.o, h if h is not None else b.h, lo if lo is not None else b.l, b.c, b.v, b.turnover)


class LiqLevels(unittest.TestCase):
    def test_levels_from_oi_growth_and_sweeps(self):
        bs = bars([100.0] * 30)
        oi = [(bs[i].ts, 10000.0 + (1000.0 if i > 10 else 0.0)) for i in range(30)] + [(bs[-1].ts + H, 11000.0)]   # OI вырос только в час 10
        z = liq_levels(bs, oi, price=100.0, hours=48, top=4)
        self.assertEqual(len(z["liq_long"]), 4)                                     # плечи 10/25/50/100 → 90.4, 96.4, 98.4, 99.4
        self.assertTrue(all(x["price"] < 100 for x in z["liq_long"]))
        self.assertTrue(all(x["price"] > 100 for x in z["liq_short"]))
        top = max(z["liq_long"], key=lambda x: x["usd"])
        self.assertAlmostEqual(top["price"], 90.4, delta=0.3)                       # самое тяжёлое — плечо 10 (доля 0.35)
        self.assertAlmostEqual(top["usd"], 1000 * 100 * 0.35, delta=1)
        setb(bs, 20, lo=95.9)                                                       # цена потом сходила к 95.9 — уровни выше сняты
        z = liq_levels(bs, oi, price=100.0, hours=48, top=4)
        self.assertEqual(len(z["liq_long"]), 1)
        self.assertAlmostEqual(z["liq_long"][0]["price"], 90.4, delta=0.3)
        self.assertEqual(len(z["liq_short"]), 4)                                    # шорты выше никто не трогал

    def test_level_carries_when_it_appeared(self):
        """16.11: возле уровня — когда он появился. Уровень плеча 10 у цены 100 (~90.4) кладут два часа: час 5 немного,
        час 20 — основную часть; появился он с концом часа 5, основной объём — с концом часа 20."""
        bs = bars([100.0] * 30)
        add = {5: 100.0, 20: 1000.0}                                                # прирост OI по часам
        level, oi = 10000.0, []
        for i in range(30):
            oi.append((bs[i].ts, level))
            level += add.get(i, 0.0)
        oi.append((bs[-1].ts + H, level))
        top = max(liq_levels(bs, oi, price=100.0, hours=48, top=4)["liq_long"], key=lambda x: x["usd"])
        self.assertAlmostEqual(top["price"], 90.4, delta=0.3)
        self.assertEqual((top["ts"], top["ts_main"]), (bs[5].ts + H, bs[20].ts + H))
        one = {x["price"]: x for x in liq_levels(bs[:15], [o for o in oi if o[0] <= bs[14].ts + H], price=100.0, hours=48)["liq_short"]}
        self.assertTrue(one and all(x["ts"] == x["ts_main"] == bs[5].ts + H for x in one.values()))   # один час — оба времени совпадают

    def test_without_oi_uses_turnover_share(self):
        z = liq_levels(bars([100.0] * 20), [], 100.0)
        self.assertTrue(z["liq_long"] and z["liq_short"])

    def test_oi_history_without_these_hours_adds_nothing(self):
        bs = bars([100.0] * 20)
        z = liq_levels(bs, [(bs[0].ts - 100 * H, 1.0)], 100.0)
        self.assertEqual((z["liq_long"], z["liq_short"]), ([], []))


class StopZones(unittest.TestCase):
    def test_equal_highs_cluster_and_sweep(self):
        bs = bars([100.0] * 40)
        setb(bs, 10, h=110.0)
        setb(bs, 20, h=110.2)                                                       # равные хаи (в пределах 0.3%)
        setb(bs, 15, lo=90.0)
        z = stop_zones(bs, 100.0, lookback=168, tol=0.003)
        self.assertEqual(len(z["stops_above"]), 1)
        self.assertEqual(z["stops_above"][0]["n"], 2)
        self.assertAlmostEqual(z["stops_above"][0]["price"], 110.1, places=5)
        self.assertEqual(z["stops_above"][0]["age_h"], 39 - 20)
        self.assertEqual([(x["n"], x["price"]) for x in z["stops_below"]], [(1, 90.0)])
        setb(bs, 30, h=111.0)                                                       # хай выше — кластер 110 снят, зона теперь 111
        z = stop_zones(bs, 100.0)
        self.assertEqual([round(x["price"], 1) for x in z["stops_above"]], [111.0])

    def test_flat_series_has_no_swings(self):
        z = stop_zones(bars([100.0] * 40), 99.0)
        self.assertEqual((z["stops_above"], z["stops_below"]), ([], []))


class LiqTrackerTest(unittest.TestCase):
    def test_cascade_event_and_rows(self):
        lt = LiqTracker("XUSDT", floor=50_000, mult=2.0, big=200_000)
        lt.add(1000.0, "long", 10.0, 1000, typical_minute=10_000)                  # $10k — тихо
        self.assertEqual(lt.take_events(), [])
        lt.add(1010.0, "long", 10.0, 5000, typical_minute=10_000)                  # +$50k → $60k за минуту ≥ max(50k, 2×10k)
        ev = lt.take_events()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["kind"], ev[0]["side"], ev[0]["strength"], ev[0]["n"]), ("liq_cascade", "long", 2, 2))
        self.assertAlmostEqual(ev[0]["usd"], 60_000)
        lt.add(1020.0, "long", 10.0, 30000, typical_minute=10_000)                 # ещё $300k, но кулдаун 5 минут
        self.assertEqual(lt.take_events(), [])
        self.assertEqual(len(lt.take_rows()), 3)
        self.assertEqual(lt.take_rows(), [])
        lt.add(1400.0, "short", 10.0, 30000, typical_minute=10_000)                # $300k шортов за окно: ≥ 200k и ≥ 3 порогов → 3
        ev = lt.take_events()
        self.assertEqual((ev[0]["side"], ev[0]["strength"]), ("short", 3))


class CollectorLiq(unittest.TestCase):
    def test_on_liq_rows_and_flush(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A"], tape=["T"], log=lambda *a: None)
        fc.db = sqlite3.connect(":memory:")
        fc.db.executescript(SCHEMA)
        fc.on_liq("T", 1000.0, "long", 2.0, 100.0)                                 # монета только с лентой — тоже пишем
        fc.on_liq("ZZZ", 1000.0, "long", 2.0, 100.0)                               # не слушаем — мимо
        self.assertEqual(fc.stats["liqs"], 1)
        fc._flush(1001.0, force=True)
        self.assertEqual(fc.db.execute("SELECT symbol, side, usd FROM liqs").fetchall(), [("T", "long", 200.0)])
        fc.set_symbols(["A"], tape=[])                                               # T ушла совсем — трекер ликвидаций убран
        self.assertNotIn("T", fc.liqs)


if __name__ == "__main__":
    unittest.main()
