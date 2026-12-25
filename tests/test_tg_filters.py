"""Фильтры Telegram 08.11: всплески цены не идут (MARKET_SPIKE_TELEGRAM=0), из ленты — только виды из LEARN_FLOW_TG_KINDS."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market import scanner as scanner_mod  # noqa: E402
from polyagent.market.bybit import Ticker  # noqa: E402
from polyagent.market.scanner import Scanner, SymbolState  # noqa: E402


class FakeApi:
    def open_interest_hist(self, symbol, *a, **k):
        return []

    def account_ratio(self, symbol, *a, **k):
        return 0.5


class TelegramFilters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (config.MARKET_DB, scanner_mod.send_telegram, scanner_mod.tg_enabled, config.MARKET_SPIKE_TELEGRAM, config.LEARN_FLOW_TG_KINDS)
        config.MARKET_DB = Path(self.tmp.name) / "m.db"
        self.sent = []
        scanner_mod.send_telegram = lambda text: self.sent.append(text) or True
        scanner_mod.tg_enabled = lambda: True
        self.sc = Scanner(api=FakeApi(), telegram=True, log=lambda *a: None, paper=False)
        self.st = SymbolState("AUSDT")
        self.st.last = Ticker("AUSDT", 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 1.0, 5e7, 0.0001)   # оборот $50M — выше порога Telegram
        self.sc.symbols["AUSDT"] = self.st

    def tearDown(self):
        self.sc.db.close()
        (config.MARKET_DB, scanner_mod.send_telegram, scanner_mod.tg_enabled, config.MARKET_SPIKE_TELEGRAM, config.LEARN_FLOW_TG_KINDS) = self.saved
        self.tmp.cleanup()

    @staticmethod
    def ev(kind, strength=3):
        return {"symbol": "AUSDT", "kind": kind, "strength": strength, "text": f"Binance Fut: {kind}", "ts": 0.0, "side": "Buy"}

    def test_campaigns_and_single_big_trades_stay_out(self):
        for kind in ("campaign_big", "campaign_fading", "big_trade"):
            self.sc.on_flow_event(self.ev(kind))
        self.assertEqual(self.sent, [])                          # перетягивания и одиночные сделки — только дашборд
        self.sc.on_flow_event(self.ev("burst"))
        self.sc.on_flow_event(self.ev("liq_cascade"))
        self.assertEqual(len(self.sent), 2)                      # вынос и каскад ликвидаций уровня 3 — в Telegram
        self.sc.on_flow_event(self.ev("big_cluster", strength=2))
        self.assertEqual(len(self.sent), 2)                      # ниже уровня — нет
        self.assertEqual(len(self.sc.alerts), 6)                 # в ленте алертов дашборда есть всё

    def test_kinds_configurable(self):
        config.LEARN_FLOW_TG_KINDS = frozenset({"campaign_big"})
        self.sc.on_flow_event(self.ev("campaign_big"))
        self.assertEqual(len(self.sent), 1)

    def test_spikes_off_by_default(self):
        self.assertFalse(config.MARKET_SPIKE_TELEGRAM)
        self.assertFalse(self.sc._tg_spike(self.st))
        config.MARKET_SPIKE_TELEGRAM = True
        self.assertTrue(self.sc._tg_spike(self.st))               # включили — порог оборота работает как раньше


if __name__ == "__main__":
    unittest.main()
