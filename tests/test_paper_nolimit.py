"""Лимит позиций снят (08.11): при max_positions=0, как теперь по умолчанию, оба бумажных бота открывают сколько угодно монет."""
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.paper import PaperTrader, Params  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402


class NoPositionLimit(unittest.TestCase):
    def test_defaults_are_unlimited(self):
        self.assertEqual((config.PAPER_MAX_POSITIONS, config.PAPER_SETUP_MAX_POSITIONS), (0, 0))

    def test_range_bot_opens_many(self):
        pt = PaperTrader(sqlite3.connect(":memory:"), p=Params(), notional=100, log=lambda *a: None)
        r = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
        now = time.time()
        for i in range(15):
            st = SimpleNamespace(symbol=f"C{i}USDT", last=SimpleNamespace(last=110.0, funding=0.0), range=r, range_ts=now)
            pt.on_tick(st, now)                                    # середина
            st.last.last = 101.0
            pt.on_tick(st, now + 5)                                # нижняя зона → лонг, лимита нет
        s = pt.summary({})
        self.assertEqual((len(pt.positions), s["opened"], s["skipped_limit"], s["max_positions"]), (15, 15, 0, 0))

    def test_setups_bot_opens_many(self):
        b = PaperSetups(sqlite3.connect(":memory:"), SetupParams(stop_mode="atr", reverse=False), notional=100.0, log=lambda *a, **k: None)
        for i in range(15):
            self.assertIsNotNone(b.on_setup(f"C{i}USDT", "x", 1, 7.0, 100.0, 1_800_000_000.0))
        self.assertEqual(len(b.positions), 15)
        self.assertEqual(b.summary({})["max_positions"], 0)


if __name__ == "__main__":
    unittest.main()
