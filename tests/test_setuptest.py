"""Реплей сетапов по истории: новое появление против продолжения, доходность после."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.setuptest import Occurrence, replay_symbol, stats  # noqa: E402

HOUR = 3600


def flat(n, price=100.0, wick=0.004):
    return [Bar(i * HOUR, price, price * (1 + wick), price * (1 - wick), price, 1.0, 1e6) for i in range(n)]


class Replay(unittest.TestCase):
    def make_sweep(self):
        bars = flat(520)
        bars[200] = Bar(200 * HOUR, 100, 110, 100, 101, 1, 1e6)          # старый хай 110
        for i in range(396, 400):                                        # 4 часа падения перед сетапом
            bars[i] = Bar(i * HOUR, 101, 101, 99, 99, 1, 1e6)
        bars[398] = Bar(398 * HOUR, 100, 112, 99, 99, 1, 1e6)             # прокол выше хая
        for i in range(400, 520):                                        # потом цена падает на 10%
            bars[i] = Bar(i * HOUR, 99, 99, 90, 90, 1, 1e6)
        oi = {i * HOUR: 1000.0 + (60 if 396 <= i <= 405 else 0) for i in range(520)}   # OI растёт при падении
        return bars, oi

    def test_sweep_occurrence_and_forward_returns(self):
        bars, oi = self.make_sweep()
        occ = replay_symbol("X", bars, oi, {}, {}, min_score=4.0)
        sweeps = [o for o in occ if o.name == "Снят хай"]
        self.assertEqual(len(sweeps), 1, [o.name for o in occ])       # соседние часы — продолжение, не новое
        o = sweeps[0]
        self.assertEqual(o.bias, -1)
        self.assertAlmostEqual(o.r24, 90 / o.price - 1, places=6)
        self.assertGreater(o.dir(o.r24), 0)                            # медвежий сетап, цена упала → плюс
        self.assertGreater(o.fav, 0)
        self.assertLessEqual(o.adv, 0)

    def test_no_setups_on_flat(self):
        self.assertEqual(replay_symbol("X", flat(520), {}, {}, {}), [])


class Stats(unittest.TestCase):
    def test_directional_aggregation(self):
        occs = [Occurrence("A", 0, "T", 1, 5, 100, 0.01, 0.02, 0.03, 0.04, 0.05, -0.01, []),
                Occurrence("B", 0, "T", -1, 5, 100, 0.01, 0.01, -0.02, -0.03, 0.01, -0.03, []),   # медвежий, упало → плюс
                Occurrence("C", 0, "T", 0, 5, 100, 0.0, 0.0, 0.1, 0.1, 0.1, 0.0, [])]
        occs[0].m24, occs[1].m24 = 0.01, 0.01          # рынок за те же сутки +1%
        s = stats(occs)
        self.assertEqual((s["n"], s["n_dir"]), (3, 2))
        self.assertAlmostEqual(s["mean24"], (0.03 + 0.02) / 2)
        self.assertAlmostEqual(s["ex24"], ((0.03 - 0.01) + (-1) * (-0.02 - 0.01)) / 2)   # бычий +2%, медвежий +3%
        self.assertEqual(s["hit24"], 1.0)
        self.assertAlmostEqual(s["fav"], (0.05 + 0.03) / 2)
        self.assertAlmostEqual(s["adv"], (-0.01 - 0.01) / 2)


if __name__ == "__main__":
    unittest.main()
