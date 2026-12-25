"""Метрики и всплески сканера на синтетических тиках."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Ticker  # noqa: E402
from polyagent.market.scanner import SymbolState, activity_score, spike_kind  # noqa: E402

T0 = 1_800_000_000.0


def tick(st, minute, price, oi=1000.0):
    st.add(Ticker("XUSDT", T0 + minute * 60, price, price, 0.0, price, price, oi, oi * price, 5e7, 0.0001))


class Metrics(unittest.TestCase):
    def test_returns_and_oi(self):
        st = SymbolState("XUSDT")
        for m in range(70):
            tick(st, m, 100 + 0.01 * (m % 3), oi=1000 + m)   # почти плоско, OI растёт на 0.1%/мин
        tick(st, 70, 102.0, oi=1200)
        self.assertAlmostEqual(st.ret(5), 102 / (100 + 0.01 * (65 % 3)) - 1, places=4)
        self.assertAlmostEqual(st.oi_change(15), 1200 / 1055 - 1, places=4)
        m = st.metrics()
        self.assertIsNotNone(m["z5"])
        self.assertGreater(m["z5"], 4)          # +2% при почти нулевой волатильности — явный всплеск
        self.assertEqual(spike_kind(m), "price+oi")

    def test_no_history_no_z(self):
        st = SymbolState("XUSDT")
        for m in range(10):
            tick(st, m, 100)
        m = st.metrics()
        self.assertIsNone(m["z5"])
        self.assertIsNone(m["r15"])
        self.assertIsNone(spike_kind(m))

    def test_r15_fallback_without_vol(self):
        st = SymbolState("XUSDT")
        for m in range(20):
            tick(st, m, 100)
        tick(st, 20, 104)   # +4% за 15 мин без оценки волатильности
        self.assertEqual(spike_kind(st.metrics()), "price")

    def test_quiet_market(self):
        st = SymbolState("XUSDT")
        for m in range(90):
            tick(st, m, 100 * (1 + 0.001 * ((m * 7) % 5 - 2)), oi=1000)
        self.assertIsNone(spike_kind(st.metrics()))
        self.assertLess(activity_score(st.metrics()), 4)

    def test_same_minute_updates_last_sample(self):
        st = SymbolState("XUSDT")
        st.add(Ticker("XUSDT", T0, 100, 100, 0, 100, 100, 10, 1000, 5e7, 0))
        st.add(Ticker("XUSDT", T0 + 20, 101, 100, 0, 100, 100, 11, 1100, 5e7, 0))
        self.assertEqual(len(st.minutes), 1)
        self.assertEqual(st.minutes[-1].price, 101)


if __name__ == "__main__":
    unittest.main()
