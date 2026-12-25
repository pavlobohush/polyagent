"""Датасет и модель: признаки без заглядывания вперёд, реплей на синтетике, walk-forward на данных с известной зависимостью."""
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.dataset import CONTEXT_KEYS, FACTOR_KEYS, Sample, make_features, market_r24, replay  # noqa: E402
from polyagent.learn.model import FEATURES, train_final, vector, walk_forward  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402

HOUR = 3600
T0 = 1_800_000_000


def bars(n, price=100.0, seed=1):
    rnd = random.Random(seed)
    out, p = [], price
    for i in range(n):
        o = p
        p *= 1 + rnd.gauss(0, 0.004)
        h, l = max(o, p) * 1.002, min(o, p) * 0.998
        out.append(Bar(T0 + i * HOUR, o, h, l, p, 1000.0, 1e6))
    return out


class Features(unittest.TestCase):
    def test_keys_and_ranges(self):
        w = bars(400)
        f = make_features(w, [], None, [(b.ts, 1000.0 + i) for i, b in enumerate(w[-48:])], 0.7, 0.6, 0.0001, 0.0002, 0.01, -0.02, w[-1].ts + HOUR)
        self.assertEqual(set(f), set(FACTOR_KEYS) | set(CONTEXT_KEYS))
        self.assertTrue(0 <= f["pos_7d"] <= 1 and 0 <= f["pos_14d"] <= 1)
        self.assertAlmostEqual(f["lsr_d24"], 0.1)
        self.assertGreater(f["oi_d24"], 0)
        self.assertEqual(f["in_range"], 0.0)
        self.assertTrue(0 <= f["hour"] <= 23 and 0 <= f["dow"] <= 6)

    def test_replay_labels_only_from_future(self):
        w = bars(600, seed=3)
        w[-30] = Bar(w[-30].ts, w[-30].o, w[-30].h * 1.3, w[-30].l, w[-30].c, 9000.0, 9e6)   # всплеск → факторов хватит на сетап
        samples = replay("XUSDT", w, {}, {}, {}, {}, min_score=0.0, warmup=336)
        self.assertTrue(samples)
        for s in samples:
            i = (s.ts - HOUR - T0) // HOUR                      # индекс свечи ситуации
            if s.r24 is not None:
                self.assertAlmostEqual(s.r24, w[i + 24].c / w[i].c - 1)
            self.assertIn("score", s.features)
            self.assertEqual(len(vector(s.features, s.name)), len(FEATURES))

    def test_market_from_lake(self):
        import sqlite3, tempfile
        from polyagent.learn.dataset import market_from_lake
        from polyagent.learn.lake import KlineLake
        lake = KlineLake(Path(tempfile.mkdtemp()) / "k.db")
        for sym, mult in (("A", 1.1), ("B", 0.9), ("C", 1.0)):
            lake.upsert(sym, "60", [Bar(T0 + i * HOUR, 1, 1, 1, (mult if i >= 24 else 1.0), 1, 1) for i in range(48)])
        m = market_from_lake(lake, start=T0 - 1)
        self.assertAlmostEqual(m[T0 + HOUR][0], (0.1 - 0.1 + 0.0) / 3)   # ключ — закрытие свечи T0, как Sample.ts
        self.assertEqual(m[T0 + HOUR][1], 3)
        lake.db.close()

    def test_market_r24(self):
        closes = {"A": {T0: 100.0, T0 + 24 * HOUR: 110.0}, "B": {T0: 50.0, T0 + 24 * HOUR: 45.0}, "C": {T0: 1.0, T0 + 24 * HOUR: 1.0}}
        m = market_r24(closes, min_symbols=3)
        self.assertAlmostEqual(m[T0][0], (0.1 - 0.1 + 0.0) / 3)
        self.assertEqual(m[T0][1], 3)


class WalkForward(unittest.TestCase):
    def test_learns_planted_signal(self):
        rnd = random.Random(7)
        samples = []
        for i in range(3000):
            ts = T0 + i * 2 * HOUR                                # 250 дней
            f = {k: 0.0 for k in FACTOR_KEYS + CONTEXT_KEYS}
            f["funding"] = rnd.gauss(0, 0.0005)
            f["ret_24h"] = rnd.gauss(0, 0.03)
            signal = -1 if f["funding"] > 0.0003 else 1          # зашитая зависимость: дорогой фандинг → вниз
            ex = signal * 0.02 + rnd.gauss(0, 0.03)
            samples.append(Sample("X", ts, "Сходятся факторы", rnd.choice([1, -1]), 5.0, 1.0, {**f, "score": 5.0, "bias": 0.0},
                                  ex, ex, ex, ex, 0.03, -0.03, 0.0))
        r = walk_forward(samples, test_days=30, min_train_days=90, log=lambda *a: None)
        self.assertGreater(r["folds"], 3)
        self.assertGreater(r["auc"], 0.6)                         # модель нашла зависимость out-of-sample
        self.assertGreater(r["model_conf60"]["mean"], r["hand_bias"]["mean"])   # случайный «рукописный» уклон хуже модели
        self.assertIn("funding", [k for k, _ in r["top_features"]])
        import tempfile
        p = Path(tempfile.mkdtemp()) / "m.pkl"
        meta = train_final(samples, p, r)
        self.assertEqual(meta["n"], 3000)
        from polyagent.learn.model import load_model
        self.assertTrue(meta["usable"])                            # сигнал найден → предохранитель пропускает
        m = load_model(p)
        pr = m.predict({**samples[0].features, "funding": 0.002}, "Сходятся факторы")
        self.assertEqual(pr["dir"], -1)
        bad = dict(r, auc=0.5, model_conf60={"n": 1000, "mean": -0.001, "t": -1.0})
        p2 = p.with_name("bad.pkl")
        meta2 = train_final(samples, p2, bad)
        self.assertFalse(meta2["usable"])
        self.assertIsNone(load_model(p2))                          # без доказанного качества модель не грузится
        self.assertIsNotNone(load_model(p2, force=True))


if __name__ == "__main__":
    unittest.main()
