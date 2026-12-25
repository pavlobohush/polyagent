"""Ренж-бот не берёт широкие коридоры (18.11.2026):
стоп от входа в 3.5% или дальше — не входим, сигнал пишем в журнал пропусков с причиной wide."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
QUIET = lambda *a, **k: None  # noqa: E731
NARROW = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)   # шорт с 118.5: стоп 122 — 3.0%
WIDE = Range(lo=100.0, hi=140.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)     # шорт с 136: стоп 144 — 5.9%


def tick(sym, price, r):
    return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=5e6), range=r, range_ts=T0, bars=None)


class WideCorridor(unittest.TestCase):
    def setUp(self):
        self.skips, self.logs = [], []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: "")
        self.db = sqlite3.connect(":memory:")
        self.pt = PaperTrader(self.db, Params(max_stop=0.035), Costs(), log=self.logs.append, journal=self.journal)

    def enter(self, pt, sym, r, mid, edge, t=T0):
        pt.on_tick(tick(sym, mid, r), t)
        pt.on_tick(tick(sym, edge, r), t + 5)

    def test_wide_corridor_is_skipped_and_journaled(self):
        self.enter(self.pt, "WUSDT", WIDE, 120.0, 136.0)                       # верхняя зона, стоп на 144
        self.assertEqual(self.pt.positions, {})
        st = self.pt.stats
        self.assertEqual((st["skipped_wide"], st["opened"], st["transitions"]), (1, 0, 1))
        (a, kw), = self.skips
        self.assertEqual(a[:3] + (a[5],), ("range", "WUSDT", -1, "wide"))
        self.assertEqual((kw["extra"]["lo"], kw["extra"]["hi"]), (100.0, 140.0))
        self.assertAlmostEqual(kw["extra"]["stop_dist"], 0.0594, places=3)       # то же, что риск / сумма у сделки
        self.assertTrue(any("стоп в 5.9% от входа (предел 3.5%)" in x for x in self.logs))

    def test_long_at_the_bottom_of_a_wide_corridor_is_skipped_too(self):
        self.enter(self.pt, "WUSDT", WIDE, 120.0, 104.0)                       # нижняя зона, стоп на 96 — 7.7%
        self.assertEqual((self.pt.positions, self.skips[0][0][2], self.skips[0][0][5]), ({}, 1, "wide"))

    def test_narrow_corridor_is_traded_as_before(self):
        self.enter(self.pt, "NUSDT", NARROW, 110.0, 118.5)
        self.assertEqual((self.pt.positions["NUSDT"].side, self.pt.stats["skipped_wide"], self.skips), (-1, 0, []))
        pos = self.pt.positions["NUSDT"]
        self.assertLess(abs(pos.entry - pos.stop) / pos.entry, 0.035)

    def test_distance_depends_on_the_entry_price_not_only_on_the_corridor(self):
        self.enter(self.pt, "NUSDT", NARROW, 110.0, 117.2)                     # тот же коридор, но вход дальше от края: стоп в 4.1%
        self.assertEqual((self.pt.positions, self.pt.stats["skipped_wide"]), ({}, 1))

    def test_rule_is_off_by_default_and_since_18_11_also_in_the_live_config(self):
        off = PaperTrader(sqlite3.connect(":memory:"), Params(), Costs(), log=QUIET, journal=self.journal)
        self.enter(off, "WUSDT", WIDE, 120.0, 136.0)
        self.assertEqual((off.positions["WUSDT"].side, off.stats["skipped_wide"], self.skips), (-1, 0, []))
        self.assertEqual(config.PAPER_MAX_STOP, 0.0)      # 18.11: при правиле прижатости любой предел стопа хуже, чем без предела — выключено

    def test_trembling_price_is_journaled_once_in_two_hours(self):
        for i, px in enumerate((120.0, 136.0, 120.0, 136.0, 120.0, 136.0)):
            self.pt.on_tick(tick("WUSDT", px, WIDE), T0 + 5 * i)
        self.assertEqual((len(self.skips), self.pt.stats["skipped_wide"], self.pt.stats["transitions"]), (1, 3, 3))
        self.enter(self.pt, "WUSDT", WIDE, 120.0, 136.0, T0 + 7300)            # через два часа — новая запись
        self.assertEqual(len(self.skips), 2)

    def test_open_positions_are_not_touched(self):
        old = PaperTrader(self.db, Params(), Costs(), log=QUIET)                 # позиция открыта до правила
        self.enter(old, "WUSDT", WIDE, 120.0, 136.0)
        new = PaperTrader(self.db, Params(max_stop=0.035), Costs(), log=QUIET, journal=self.journal)
        self.assertIn("WUSDT", new.positions)
        new.on_tick(tick("WUSDT", 130.0, WIDE), T0 + 60)                       # живёт дальше по своим уровням
        self.assertIn("WUSDT", new.positions)
        new.on_tick(tick("WUSDT", 119.0, WIDE), T0 + 120)                      # цель — середина коридора (120)
        self.assertEqual((new.positions, new.trades[-1].reason), ({}, "tp"))

    def test_summary_carries_the_limit_for_the_dashboard(self):
        s = self.pt.summary({})
        self.assertEqual((s["max_stop"], s["skipped_wide"]), (0.035, 0))


if __name__ == "__main__":
    unittest.main()
