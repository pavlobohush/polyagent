"""Утечка памяти 16.11.2026: 30-секундное окно ленты копило все сделки монеты, пока не начиналось «перетягивание»
(за 46 часов работы сканер занял 12.8 ГБ). Окна должны держать только сделки за свой срок."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.book import TradeAgg, _Window  # noqa: E402

T0 = 1_800_000_000.0


class WindowMemory(unittest.TestCase):
    def test_quiet_two_sided_tape_keeps_windows_small(self):
        """Ровная лента в обе стороны: перетягивания нет — раньше 30-секундное окно росло без конца."""
        agg = TradeAgg("AUSDT", turnover_per_min=1e6)
        for i in range(36_000):                                   # 10 часов, сделка раз в секунду, покупка-продажа по очереди
            agg.add(T0 + i, "Buy" if i % 2 else "Sell", 1.0, 100.0)
        self.assertIsNone(agg.campaign)
        sizes = {sec: len(w.q) for sec, w in agg._wins.items()}
        for sec, n in sizes.items():
            self.assertLessEqual(n, sec + 1, sizes)               # не больше сделок, чем секунд в окне
        self.assertLessEqual(len(agg.recent), 91)

    def test_window_sums_stay_exact_after_trimming_on_add(self):
        w = _Window(30.0)
        w.add(T0, "Buy", 10.0)
        w.add(T0 + 10, "Sell", 4.0)
        w.add(T0 + 35, "Buy", 1.0)                               # первая сделка ушла из окна при добавлении
        self.assertEqual(len(w.q), 2)
        self.assertEqual(w.at(T0 + 35), (1.0, 4.0))
        self.assertEqual(w.at(T0 + 41), (1.0, 0.0))
        self.assertEqual(w.at(T0 + 100), (0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
