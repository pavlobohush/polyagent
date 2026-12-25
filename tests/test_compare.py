"""Сравнение датасетов двух бирж: общее окно, сопоставление карточек, группы исходов."""
import unittest

from polyagent.learn.compare import compare, paths_side_by_side, print_report
from polyagent.learn.dataset import Sample

H = 3600


def smp(sym, ts, name="Снят хай", bias=-1, score=8.0, ex=0.01, **feats):
    f = {"oi_d4": 0.05, "lsr": 0.6, "shorts_building": 1.5, "score": score, "bias": float(bias), **feats}
    return Sample(sym, ts, name, bias, score, 1.0, f, r24=ex, m24=0.0)


class CompareTest(unittest.TestCase):
    def test_window_pairs_and_groups(self):
        a = [smp("AUSDT", 100 * H), smp("AUSDT", 200 * H), smp("AUSDT", 300 * H, bias=1, ex=-0.02), smp("AUSDT", 400 * H, name="Снят лой", bias=1),
             smp("BUSDT", 150 * H), smp("CUSDT", 100 * H)]                       # CUSDT на второй бирже нет
        b = [smp("AUSDT", 200 * H, oi_d4=0.10), smp("AUSDT", 250 * H, name="Ложный пробой вверх"), smp("AUSDT", 302 * H, bias=1, ex=-0.02, lsr=0.7),
             smp("AUSDT", 450 * H, name="Снят лой", bias=1), smp("BUSDT", 150 * H)]
        r = compare(a, b, "A", "B", min_score=4.0, loose_h=6)
        self.assertEqual(r["symbols"], 2)
        self.assertEqual(r["n_a"], 4)                                           # AUSDT 100 ч — до окна B (первая карточка B в 200 ч)
        self.assertEqual(r["n_b"], 4)                                           # AUSDT 450 ч — после окна A (последняя карточка A в 400 ч)
        self.assertEqual(r["pairs"], 3)                                         # 200=200, 300≈302, BUSDT 150; «Снят лой» 400 — пары нет
        self.assertEqual(r["exact"], 2)
        self.assertEqual((r["only_a"], r["only_b"]), (1, 1))
        self.assertEqual(r["same_bias"], 1.0)
        self.assertAlmostEqual(r["features"]["oi_d4"]["mad"], 0.05 / 3)
        self.assertEqual(r["factors"]["shorts_building"]["both"], 3)
        g = r["groups"]
        self.assertEqual(g["A, все"]["n"], 4)
        self.assertAlmostEqual(g["общие, по A"]["ex24"]["mean"], (-0.01 - 0.02 - 0.01) / 3)   # в сторону уклона: шорт при +1% → −1%
        self.assertEqual(g["только B"]["n"], 1)
        self.assertEqual(r["by_setup"]["Снят хай"]["pairs"], 3)
        out = []
        print_report(r, log=out.append)
        self.assertTrue(any("одна и та же ситуация" in line for line in out))

    def test_paths_side_by_side_prints_both(self):
        ra = {"targets": [0.0], "stop_atr": 2.0, "max_h": 48, "n": 10, "groups": {"все": {0.0: {"n": 10, "mean_r": 0.1, "win": 0.5, "t": 1.0}}}}
        rb = {"targets": [0.0], "stop_atr": 2.0, "max_h": 48, "n": 8, "groups": {"все": {0.0: {"n": 8, "mean_r": -0.1, "win": 0.4, "t": -0.5}},
                                                                                  "сетап X": {0.0: {"n": 3, "mean_r": 0.2, "win": 0.6, "t": 0.8}}}}
        out = []
        paths_side_by_side(ra, rb, "A", "B", log=out.append)
        self.assertEqual(len(out), 3)
        self.assertIn("+0.10R", out[1])
        self.assertIn("—", out[2])                                              # группы нет у A


if __name__ == "__main__":
    unittest.main()
