"""Детектор боковиков на синтетических сериях. Запуск: .venv\\Scripts\\python -m unittest discover -s tests"""
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.ranges import detect_range, visits  # noqa: E402


def bars_from_closes(closes, wick=0.002):
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        hi, lo = max(prev, c) * (1 + wick), min(prev, c) * (1 - wick)
        out.append(Bar(i * 3600, prev, hi, lo, c, 1.0, 1.0))
        prev = c
    return out


def sideways(n, base=100.0, amp=0.05, period=40, noise=0.004, seed=1):
    rnd = random.Random(seed)
    return [base * (1 + amp * math.sin(2 * math.pi * i / period) + rnd.gauss(0, noise)) for i in range(n)]


class Detect(unittest.TestCase):
    def test_sine_is_range(self):
        r = detect_range(bars_from_closes(sideways(240)))
        self.assertIsNotNone(r)
        self.assertGreaterEqual(r.bars, 200)
        self.assertGreaterEqual(r.top_touches, 3)
        self.assertGreaterEqual(r.bot_touches, 3)
        self.assertAlmostEqual(r.width, 0.10, delta=0.03)

    def test_trend_is_not_range(self):
        closes = [100 * (1.003 ** i) for i in range(240)]
        self.assertIsNone(detect_range(bars_from_closes(closes)))

    def test_trend_then_range(self):
        trend = [100 * (1.004 ** i) for i in range(160)]
        flat = sideways(80, base=trend[-1], amp=0.04, period=20)
        r = detect_range(bars_from_closes(trend + flat))
        self.assertIsNotNone(r)
        self.assertLessEqual(r.bars, 100)
        self.assertGreaterEqual(r.bars, 60)

    def test_broken_range_is_dead(self):
        closes = sideways(200) + [140.0] * 10  # ушла на +40% от коридора
        self.assertIsNone(detect_range(bars_from_closes(closes)))

    def test_zones(self):
        r = detect_range(bars_from_closes(sideways(240)))
        self.assertEqual(r.zone(r.lo + 0.05 * (r.hi - r.lo)), "bottom")
        self.assertEqual(r.zone(r.hi - 0.05 * (r.hi - r.lo)), "top")
        self.assertEqual(r.zone(r.mid), "middle")
        self.assertEqual(r.zone(r.hi * 1.01), "break_up")
        self.assertEqual(r.zone(r.lo * 0.99), "break_down")

    def test_too_short(self):
        self.assertIsNone(detect_range(bars_from_closes(sideways(30))))


class Visits(unittest.TestCase):
    def test_counts_separate_visits(self):
        self.assertEqual(visits([True, True, False, False, False, True, False, True]), 2)
        self.assertEqual(visits([False] * 5), 0)
        self.assertEqual(visits([True] * 5), 1)


if __name__ == "__main__":
    unittest.main()
