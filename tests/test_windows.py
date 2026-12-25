"""TradeAgg после оптимизации 08.11: скользящие окна дают ровно то же, что честный пробег по сделкам за 90 с,
кэш typical_minute обновляется со сменой минуты, кэш typical_trade — раз в 25 сделок."""
import random
import sys
import unittest
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.book import TradeAgg  # noqa: E402

T0 = 1_800_000_000.0


def brute(agg: TradeAgg, ts: float, sec: float) -> tuple[float, float]:
    """Старая реализация _window: пробег по всем сделкам за 90 с."""
    buy = sell = 0.0
    for t, side, usd, _ in agg.recent:
        if t >= ts - sec:
            if side == "Buy":
                buy += usd
            else:
                sell += usd
    return buy, sell


def old_typical_minute(agg: TradeAgg) -> float:
    """Старая реализация typical_minute, без кэша."""
    if len(agg.hist) >= 16:
        cur = int(agg.last_ts // 60) * 60
        vals = sorted(b + s for k, (b, s) in agg.hist.items() if k != cur)[-60:]
        if len(vals) >= 15:
            return max(median(vals), 1.0)
    return max(agg.turnover_per_min, 1.0)


class SlidingWindows(unittest.TestCase):
    def test_matches_brute_force(self):
        rnd = random.Random(7)
        agg = TradeAgg("XUSDT", turnover_per_min=50_000.0)
        ts = T0
        for i in range(4000):
            ts += rnd.expovariate(1 / 0.15)                       # ~7 сделок в секунду
            if i % 700 == 0:
                ts += 75                                           # пауза дольше любого окна: окна должны опустеть и обнулиться
            side = "Buy" if rnd.random() < 0.55 else "Sell"
            agg.add(ts, side, 1.0 + rnd.random(), rnd.lognormvariate(5, 1.2))
            for sec in (10, 30, 60):
                b, s = agg._window(ts, sec)
                bb, ss = brute(agg, ts, sec)
                self.assertAlmostEqual(b, bb, delta=1e-6 * max(1.0, bb), msg=f"buy sec={sec} i={i}")
                self.assertAlmostEqual(s, ss, delta=1e-6 * max(1.0, ss), msg=f"sell sec={sec} i={i}")
        for ahead in (5, 25, 45, 100):                             # тик без сделки: окно уезжает вперёд, старое выпадает
            b, s = agg._window(ts + ahead, 30)
            bb, ss = brute(agg, ts + ahead, 30)
            self.assertAlmostEqual(b, bb, delta=1e-6 * max(1.0, bb))
            self.assertAlmostEqual(s, ss, delta=1e-6 * max(1.0, ss))
        self.assertEqual(agg._window(ts + 1000, 60), (0.0, 0.0))

    def test_unknown_window_falls_back_to_scan(self):
        agg = TradeAgg("XUSDT")
        agg.add(T0, "Buy", 2.0, 10.0)
        agg.add(T0 + 5, "Sell", 2.0, 5.0)
        self.assertEqual(agg._window(T0 + 5, 7), (20.0, 10.0))     # 7 с нет среди окон — считается пробегом


class ThresholdCaches(unittest.TestCase):
    def test_typical_minute_follows_minutes(self):
        agg = TradeAgg("XUSDT", turnover_per_min=1000.0)
        rnd = random.Random(3)
        t0 = T0 - T0 % 60
        for m in range(40):                                        # 40 минут с разным оборотом
            scale = rnd.choice((1.0, 3.0, 10.0, 0.3))
            for j in range(8):
                agg.add(t0 + m * 60 + j * 7, "Buy" if j % 3 else "Sell", 1.0, 100.0 * scale * (1 + j))
                self.assertAlmostEqual(agg.typical_minute(), old_typical_minute(agg), msg=f"m={m} j={j}")

    def test_typical_trade_refreshes_every_25_trades(self):
        agg = TradeAgg("XUSDT", turnover_per_min=1e6)
        for j in range(60):
            agg.add(T0 + j, "Buy", 1.0, 10.0)                      # 60 сделок по $10
        self.assertAlmostEqual(agg.typical_trade(), 10.0)
        for j in range(100):
            agg.add(T0 + 60 + j, "Buy", 1.0, 1000.0)               # сотня по $1000 — медиана последних 160 уже 1000
        self.assertAlmostEqual(agg.typical_trade(), max(median(agg.sizes), 1.0))
        self.assertAlmostEqual(agg.typical_trade(), 1000.0)


if __name__ == "__main__":
    unittest.main()
