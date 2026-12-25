"""Шаблоны событий на реальных заголовках. Запуск: .venv\\Scripts\\python -m unittest discover -s tests"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.news.events import match_events  # noqa: E402
from polyagent.news.fetch import NewsItem  # noqa: E402

NOW = time.time()


def mk(source, title, summary="", tier=2, url="https://example.com/x"):
    return NewsItem("id", source, tier, title, summary, url, NOW - 60, NOW, True)


class FakeBody:
    def __init__(self, text):
        self._t = text

    def text(self):
        return self._t


def one(item, body=None, kind=None):
    evs = match_events(item, body)
    if kind:
        evs = [e for e in evs if e.kind == kind]
    return evs[0] if evs else None


class Listings(unittest.TestCase):
    def test_binance_list(self):
        ev = one(mk("binance_ann", "Binance Will List Predict (PREDICT) with Seed Tag Applied"))
        self.assertEqual((ev.kind, ev.entity, ev.direction, ev.strength), ("listing", "PREDICT", "up", 2))
        self.assertEqual(ev.market_hint, "Will Binance list PREDICT?")

    def test_binance_hodler(self):
        ev = one(mk("binance_ann", "Introducing Kite (KITE) on Binance HODLer Airdrops! KITE Will Be Listed on Binance"))
        self.assertEqual((ev.kind, ev.entity), ("listing", "KITE"))

    def test_binance_futures(self):
        ev = one(mk("binance_ann", "Binance Futures Will Launch USDⓈ-Margined PREDICTUSDT Perpetual Contract With up to 50x Leverage"))
        self.assertEqual((ev.kind, ev.entity, ev.strength), ("futures_listing", "PREDICT", 1))

    def test_binance_delist(self):
        ev = one(mk("binance_ann", "Binance Will Delist ALPACA, PDA, VIB, WING on 2025-05-02"))
        self.assertEqual((ev.kind, ev.direction), ("delisting", "down"))

    def test_bybit_new_listing(self):
        ev = one(mk("bybit_ann", "New Listing: Predict (PREDICT) — Grab a Share of the 1,000,000 PREDICT Prize Pool!"))
        self.assertEqual((ev.kind, ev.entity), ("listing", "PREDICT"))

    def test_bybit_promo_is_not_listing(self):
        self.assertIsNone(one(mk("bybit_ann", "This November, Make Every Day Black Friday: Spend With Bybit Card Or Bybit Pay")))


class Fomc(unittest.TestCase):
    item = mk("fed_press", "Federal Reserve issues FOMC statement", tier=1)

    def test_cut(self):
        body = FakeBody("In support of its goals, the Committee decided to lower the target range for the federal funds "
                        "rate by 1/4 percentage point to 4 to 4-1/4 percent.")
        ev = one(self.item, body)
        self.assertEqual((ev.kind, ev.data["decision"], ev.data["bps"], ev.direction, ev.strength),
                         ("fomc_decision", "cut", 25, "up", 3))
        self.assertIn("decreases interest rates by 25 bps", ev.market_hint)

    def test_hold(self):
        body = FakeBody("the Committee decided to maintain the target range for the federal funds rate at 4-1/4 to 4-1/2 percent.")
        ev = one(self.item, body)
        self.assertEqual((ev.data["decision"], ev.data["range"]), ("hold", "4-1/4 to 4-1/2"))

    def test_hike_half(self):
        body = FakeBody("the Committee decided to raise the target range for the federal funds rate by 1/2 percentage point to 5 to 5-1/4 percent.")
        ev = one(self.item, body)
        self.assertEqual((ev.data["decision"], ev.data["bps"], ev.direction), ("hike", 50, "down"))

    def test_no_text(self):
        ev = one(self.item, FakeBody(""))
        self.assertEqual((ev.kind, ev.strength), ("fomc_statement", 2))

    def test_other_fed_release(self):
        self.assertIsNone(one(mk("fed_press", "Federal Reserve Board announces approval of application by BancFirst Corporation")))


class Sec(unittest.TestCase):
    def test_crypto_approval(self):
        ev = one(mk("sec_press", "SEC Approves Rule Changes to Allow Generic Listing Standards for Crypto ETPs", tier=1))
        self.assertEqual((ev.kind, ev.strength, ev.direction), ("sec_approval", 3, "up"))

    def test_non_crypto_enforcement(self):
        ev = one(mk("sec_press", "SEC Charges South Florida Resident and His Company for Alleged Investment Scheme", tier=1))
        self.assertEqual((ev.kind, ev.strength, ev.direction), ("sec_enforcement", 1, "none"))

    def test_notice_without_crypto_ignored(self):
        self.assertIsNone(one(mk("sec_press", "SEC Announces New Exam Handbook", tier=1)))


class CryptoEvents(unittest.TestCase):
    def test_hack(self):
        ev = one(mk("coindesk", "Bybit hacked for $1.4 billion in largest crypto theft ever"), kind="hack")
        self.assertEqual((ev.entity, ev.strength, ev.direction, ev.data["usd"]), ("Bybit", 3, "down", 1.4e9))

    def test_small_hack(self):
        ev = one(mk("theblock", "DeFi protocol Example drained of $2.3M in exploit"), kind="hack")
        self.assertEqual((ev.strength, ev.direction), (1, "none"))

    def test_hack_followup_is_weak(self):
        for title in ("Elliptic says Binance hackers swapped stolen tokens for $124M in bitcoin",
                      "Fed, OCC check US banks after Binance hack as experts flag security risks",
                      "Binance’s $6.3B hack leaves questions over hot wallet safeguards"):
            ev = one(mk("theblock", title), kind="hack")
            self.assertEqual((ev.entity, ev.strength, ev.direction, ev.data["primary"]), ("Binance", 1, "none", False), title)

    def test_hack_breach_exposes(self):
        ev = one(mk("cointelegraph", "Gnosis Pay breach exposes card details, personal data and crypto wallet information"), kind="hack")
        self.assertEqual((ev.entity, ev.data["primary"]), ("Gnosis Pay", True))

    def test_polymarket_funds_stolen(self):
        ev = one(mk("cnbc_finance", "Some Polymarket user funds stolen by hackers; exchange referring matter to U.K. authorities"), kind="hack")
        self.assertEqual((ev.entity, ev.data["primary"], ev.strength), ("Polymarket", True, 1))

    def test_routine_delisting_is_weak(self):
        ev = one(mk("binance_ann", "Notice of Removal of Spot Trading Pairs - 2026-10-30"))
        self.assertEqual((ev.kind, ev.strength), ("delisting", 1))
        ev = one(mk("binance_ann", "Binance Will Delist EPIC, QUICK on 2026-10-28"))
        self.assertEqual((ev.entity, ev.strength), ("EPIC, QUICK", 2))

    def test_halt_entity_from_title(self):
        ev = one(mk("bitcoinmagazine", "South Korean Crypto Exchange Gopax Suspends Withdrawals and Trading After Hacking Threat"),
                 kind="exchange_halt")
        self.assertEqual((ev.entity, ev.strength), ("South Korean Crypto Exchange Gopax", 2))

    def test_halt(self):
        ev = one(mk("cointelegraph", "Coinbase halts withdrawals amid outage"), kind="exchange_halt")
        self.assertEqual((ev.entity, ev.strength), ("Coinbase", 3))

    def test_maintenance_is_not_halt(self):
        self.assertIsNone(one(mk("binance_ann", "Binance Will Suspend Deposits and Withdrawals on Solana (SOL) Network",
                                 "Binance: Wallet Maintenance"), kind="exchange_halt"))

    def test_non_crypto_halt_ignored(self):
        self.assertIsNone(one(mk("bbc_world", "Trump halts trading talks with China"), kind="exchange_halt"))

    def test_btc_purchase(self):
        ev = one(mk("bitcoinmagazine", "Strategy acquires 11,000 BTC for $1.1 billion"), kind="btc_purchase")
        self.assertEqual((ev.entity, ev.data["btc"], ev.strength, ev.direction), ("Strategy", 11000, 2, "up"))

    def test_etf_flow(self):
        ev = one(mk("coindesk", "Spot bitcoin ETFs see $1.2 billion in inflows, biggest day since July"), kind="etf_flow")
        self.assertEqual((ev.direction, ev.strength), ("up", 2))

    def test_etf_approval(self):
        ev = one(mk("theblock", "SEC approves first spot Solana ETF"), kind="etf_approval")
        self.assertEqual((ev.direction, ev.strength), ("up", 3))


class Macro(unittest.TestCase):
    def test_cpi(self):
        ev = one(mk("cnbc_economy", "US CPI rose 2.9% in October, in line with expectations"), kind="cpi_print")
        self.assertEqual(ev.data["value"], "2.9")

    def test_foreign_cpi_ignored(self):
        self.assertIsNone(one(mk("bbc_business", "UK inflation rose to 3.4% in October"), kind="cpi_print"))

    def test_payrolls(self):
        ev = one(mk("wsj_markets", "U.S. payrolls rose by 119,000 in September, unemployment rate climbed to 4.4%"), kind="jobs_print")
        self.assertIsNotNone(ev)


class Politics(unittest.TestCase):
    def test_resignation(self):
        ev = one(mk("wsj_world", "Paraguay’s President Resigns as Collapse of Bank With Close Ties to Him Sparks Crisis"), kind="resignation")
        self.assertEqual((ev.entity, ev.strength), ("Paraguay’s President", 2))

    def test_tariff(self):
        ev = one(mk("politico", "Trump announces 25% tariffs on Mexico and Canada"), kind="tariff")
        self.assertEqual((ev.data["pct"], ev.entity), (25, "Mexico, Canada"))

    def test_shutdown(self):
        ev = one(mk("thehill", "Senate passes deal to end government shutdown"), kind="shutdown")
        self.assertIsNotNone(ev)

    def test_ceasefire(self):
        ev = one(mk("aljazeera", "Israel and Hamas agree to ceasefire deal in Gaza"), kind="ceasefire")
        self.assertEqual(ev.entity, "Israel, Hamas, Gaza")

    def test_ceasefire_wish_is_not_event(self):
        self.assertIsNone(one(mk("aljazeera", "Iran war live: Qatar says US, Iran should not wait to reach a peace deal"), kind="ceasefire"))

    def test_impeachment(self):
        ev = one(mk("bbc_world", "Paraguay's President Santiago Peña impeached and arrested"), kind="resignation")
        self.assertEqual((ev.entity, ev.strength), ("Paraguay's President Santiago Peña", 2))

    def test_resignation_prefix_stripped(self):
        ev = one(mk("decrypt", "Bitcoin Fixes This? Paraguay President Resigns After Bank Lockout Hits 60% of Country"), kind="resignation")
        self.assertEqual((ev.entity, ev.strength), ("Paraguay President", 2))

    def test_executive_order(self):
        ev = one(mk("whitehouse", "President Trump signs executive order on digital asset reserve", tier=1), kind="executive_order")
        self.assertEqual(ev.strength, 2)


class NoFalsePositives(unittest.TestCase):
    def test_plain_news(self):
        self.assertEqual(match_events(mk("aljazeera", "Protesters storm site of Microsoft’s planned Amsterdam data centre")), [])

    def test_insider_sale(self):
        self.assertEqual(match_events(mk("investing", "HCA Healthcare EVP and COO Jon Foster sells $15.9M in stock")), [])

    def test_market_talk(self):
        self.assertEqual(match_events(mk("wsj_markets", "Basic Materials Roundup: Market Talk")), [])


if __name__ == "__main__":
    unittest.main()
