"""Метки автора: хранение, список, удаление; признаки на момент метки из озера."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.lake import KlineLake  # noqa: E402
from polyagent.learn.marks import Marks, mark_features  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402

HOUR = 3600
T0 = 1_800_000_000


class MarksTest(unittest.TestCase):
    def test_crud(self):
        m = Marks(Path(tempfile.mkdtemp()) / "m.db")
        a = m.add("zecusdt", T0 + 100, 1234.5, "15", 1, "вкат после закола хая", "хороший вкат")
        self.assertEqual((a["symbol"], a["side"], a["kind"]), ("ZECUSDT", 1, "вкат после закола хая"))
        self.assertEqual(len(m.list("ZECUSDT")), 1)
        self.assertEqual(m.list("BTCUSDT"), [])
        self.assertTrue(m.delete(a["id"]))
        self.assertEqual(m.count(), 0)
        m.db.close()

    def test_features_at_mark(self):
        d = Path(tempfile.mkdtemp())
        lake = KlineLake(d / "k.db")
        bars = [Bar(T0 + i * HOUR, 100, 101, 99, 100 + (i % 7) * 0.1, 10, 1e6) for i in range(420)]
        lake.upsert("XUSDT", "60", bars)
        lake.upsert("BTCUSDT", "60", bars)
        m = {"symbol": "XUSDT", "ts": T0 + 400 * HOUR + 1800, "price": 100.0}
        f = mark_features(lake, m)
        self.assertIsNotNone(f)
        self.assertIn("ret_24h", f)
        self.assertIn("r4", f)                                                 # что было после метки
        self.assertIsNone(mark_features(lake, {"symbol": "NOUSDT", "ts": T0, "price": 1}))
        lake.db.close()


if __name__ == "__main__":
    unittest.main()
