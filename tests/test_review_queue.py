"""Очередь тренажёра: по умолчанию только закрытые сделки бота по сетапам; ренж-бот и открытые позиции — по настройке."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0


class FakeApi:
    def open_interest_hist(self, symbol, *a, **k):
        return []

    def account_ratio(self, symbol, *a, **k):
        return 0.5


class ReviewQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (config.MARKET_DB, config.LEARN_DIR, config.REVIEW_BOTS, config.REVIEW_INCLUDE_OPEN)
        config.MARKET_DB = Path(self.tmp.name) / "m.db"
        config.LEARN_DIR = Path(self.tmp.name)
        self.sc = Scanner(api=FakeApi(), telegram=False, log=lambda *a: None, paper=True)   # бумага включена — таблицы есть
        db = self.sc.db
        db.execute("INSERT INTO paper_trades(symbol, side, entry_ts, exit_ts, entry, exit, reason, notional, pnl, ret, fees, funding, lo, hi) "
                   "VALUES ('RUSDT', 1, ?, ?, 1, 1.02, 'tp', 100, 2, 0.02, 0.1, 0, 0.9, 1.1)", (T0 + 100, T0 + 1000))
        db.execute("INSERT INTO paper_positions(symbol, side, entry, entry_ts, notional, stop, tp, deadline, lo, hi, fees, funding, last_check) "
                   "VALUES ('ROPEN', -1, 2, ?, 100, 2.1, 1.8, ?, 1.7, 2.1, 0, 0, ?)", (T0 + 300, T0 + 9000, T0 + 300))
        db.execute("INSERT INTO paper_setup_trades(symbol, side, entry_ts, exit_ts, entry, exit, reason, notional, pnl, ret, fees, funding, lo, hi, setup, score) "
                   "VALUES ('SUSDT', -1, ?, ?, 1, 0.99, 'stop', 100, -1, -0.01, 0.1, 0, 0, 0, 'Снят хай', 8)", (T0 + 200, T0 + 900))
        db.execute("INSERT INTO paper_setup_positions(symbol, side, entry, entry_ts, notional, stop, tp, deadline, lo, hi, fees, funding, last_check, setup, score) "
                   "VALUES ('SOPEN', 1, 3, ?, 100, 2.9, 0, ?, 0, 0, 0, 0, ?, 'Снят лой', 7)", (T0 + 400, T0 + 9000, T0 + 400))
        db.commit()

    def tearDown(self):
        self.sc.db.close()
        self.sc.reviews.db.close()
        self.sc.marks.db.close()
        (config.MARKET_DB, config.LEARN_DIR, config.REVIEW_BOTS, config.REVIEW_INCLUDE_OPEN) = self.saved
        self.tmp.cleanup()

    def test_default_only_closed_setup_trades(self):
        config.REVIEW_BOTS, config.REVIEW_INCLUDE_OPEN = frozenset({"setups"}), False
        q = self.sc.review_queue()
        self.assertEqual([(s["bot"], s["symbol"], s["open"]) for s in q], [("setups", "SUSDT", False)])

    def test_everything_when_configured(self):
        config.REVIEW_BOTS, config.REVIEW_INCLUDE_OPEN = frozenset({"setups", "range"}), True
        q = self.sc.review_queue()
        self.assertEqual([s["symbol"] for s in q], ["SOPEN", "ROPEN", "SUSDT", "RUSDT"])   # новые первыми


if __name__ == "__main__":
    unittest.main()
