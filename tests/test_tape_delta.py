"""Дельта сделок для кандидатов берётся из своей ленты (коллекторы слушают все монеты), REST — только когда ленты нет."""
import threading
import unittest
from types import SimpleNamespace

from polyagent.learn.book import TradeAgg
from polyagent.market.scanner import Scanner


class TapeDelta(unittest.TestCase):
    def test_from_tape_or_none(self):
        import time
        now = time.time()
        agg = TradeAgg("AUSDT", turnover_per_min=1000.0)
        for i in range(5):
            agg.add(now - 120 + i, "Buy", 2.0, 1000.0)          # $2k × 5 покупок две минуты назад
        agg.add(now - 60, "Sell", 2.0, 500.0)                   # $1k продажа
        c = SimpleNamespace(trades={"AUSDT": agg}, lock=threading.Lock())
        fake = SimpleNamespace(flows={"binance_fut": c})
        buy, sell, span = Scanner._tape_delta(fake, "AUSDT")
        self.assertEqual((buy, sell, span), (10000.0, 1000.0, 600.0))
        self.assertIsNone(Scanner._tape_delta(fake, "ZUSDT"))        # монету никто не слушает → REST


if __name__ == "__main__":
    unittest.main()
