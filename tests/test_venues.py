"""Market: Binance — основной источник, Bybit — для монет, которых на Binance нет; тикеры с двух бирж, OI по кругу, откат на Bybit."""
import unittest

from polyagent.market.binance import BinanceFut
from polyagent.market.bybit import Ticker
from polyagent.market.venues import Market


class FakeBinance:
    def __init__(self):
        self.calls: list[str] = []
        self.fail = False

    def exchange_info(self):
        return {"AUSDT": 0.0, "BUSDT": 0.0}

    def _get(self, path, weight=1, **params):
        self.calls.append(path)
        if self.fail:
            raise RuntimeError("binance down")
        if path == "/fapi/v1/ticker/24hr":
            return [{"symbol": "AUSDT", "lastPrice": "2", "priceChangePercent": "5", "highPrice": "2.2", "lowPrice": "1.8", "quoteVolume": "1000000"},
                    {"symbol": "BUSDT", "lastPrice": "1", "priceChangePercent": "-1", "highPrice": "1.1", "lowPrice": "0.9", "quoteVolume": "500"},
                    {"symbol": "AUSDT_260327", "lastPrice": "2", "priceChangePercent": "0", "quoteVolume": "1"}]
        if path == "/fapi/v1/premiumIndex":
            return [{"symbol": "AUSDT", "lastFundingRate": "0.0001"}]
        raise AssertionError(path)

    def open_interest_now(self, s):
        if self.fail:
            raise RuntimeError("binance down")
        return 123.0

    def klines(self, s, iv, limit):
        return ["binance", s, iv, limit]

    def open_interest_hist(self, s, iv, limit):
        return [("binance", limit)]

    def account_ratio(self, s, period="1h"):
        return 0.6

    def recent_trades(self, s, limit=1000):
        return (1.0, 2.0, 3.0)


class ClockBinance:
    """Биржа, чьи часы впереди часов компьютера на shift секунд."""

    def __init__(self, shift):
        self.shift, self.calls = shift, 0

    def _get(self, path, weight=1, **params):
        import time as _t
        assert path == "/fapi/v1/time"
        self.calls += 1
        return {"serverTime": int((_t.time() + self.shift) * 1000)}


class Clock(unittest.TestCase):
    def test_lagging_computer_clock_is_measured_and_reported_once(self):
        logs, b = [], ClockBinance(5.8)
        m = Market(binance=b, bybit=None, start=False, log=logs.append)
        self.assertIsNone(m.clock_offset)
        self.assertAlmostEqual(m.check_clock(), 5.8, delta=0.2)
        self.assertAlmostEqual(m.check_clock(), 5.8, delta=0.2)                    # второй вызов — без запроса
        self.assertEqual((b.calls, len(logs)), (1, 1))
        self.assertIn("отстают от биржи на 5.8 с", logs[0])
        m._clock_ts = 0.0
        m.check_clock()                                                           # расхождение то же — второй раз не пишем
        self.assertEqual((b.calls, len(logs)), (2, 1))

    def test_small_offset_and_failed_request_are_silent(self):
        logs = []
        m = Market(binance=ClockBinance(0.4), bybit=None, start=False, log=logs.append)
        self.assertAlmostEqual(m.check_clock(), 0.4, delta=0.2)
        bad = Market(binance=FakeBinance(), bybit=None, start=False, log=logs.append)   # у этой биржи нет такого запроса
        self.assertIsNone(bad.check_clock())
        self.assertEqual(logs, [])


class FakeBybit:
    def usdt_perps(self):
        return ["AUSDT", "XUSDT"]

    def tickers(self):
        return {"AUSDT": Ticker("AUSDT", 1.0, 2.1, 2.0, 0.05, 2.2, 1.8, 50.0, 105.0, 999.0, 0.0002),
                "XUSDT": Ticker("XUSDT", 1.0, 9.0, 9.0, 0.0, 9.0, 9.0, 7.0, 63.0, 100.0, 0.0)}

    def klines(self, s, iv, limit):
        return ["bybit", s]

    def open_interest_hist(self, s, iv, limit):
        return [("bybit", limit)]

    def account_ratio(self, s, period="1h"):
        return 0.7

    def recent_trades(self, s, limit=1000):
        return (9.0, 9.0, 9.0)


def market():
    m = Market(binance=FakeBinance(), bybit=FakeBybit(), start=False, log=lambda *a: None)
    m.refresh_universe()
    return m


class MarketTest(unittest.TestCase):
    def test_universe_and_routing(self):
        m = market()
        self.assertEqual(m.usdt_perps(), ["AUSDT", "BUSDT", "XUSDT"])
        self.assertEqual(m.extra_y, {"XUSDT"})
        self.assertEqual((m.venue("AUSDT"), m.venue("XUSDT"), m.venue("ZZZ")), ("binance_fut", "bybit", "bybit"))
        self.assertEqual(m.klines("AUSDT", "60", 10)[0], "binance")
        self.assertEqual(m.klines("XUSDT", "60", 10)[0], "bybit")
        self.assertEqual(m.open_interest_hist("AUSDT")[0], ("binance", 48))
        self.assertEqual((m.account_ratio("AUSDT"), m.account_ratio("XUSDT")), (0.6, 0.7))
        self.assertEqual(m.recent_trades("XUSDT"), (9.0, 9.0, 9.0))

    def test_tickers_merge_and_oi_from_poll(self):
        m = market()
        m._poll_round()                                                     # один круг опроса OI
        self.assertEqual(m.stats["oi_polls"], 2)
        t = m.tickers()
        self.assertEqual(sorted(t), ["AUSDT", "BUSDT", "XUSDT"])            # поставочный AUSDT_260327 отброшен
        a = t["AUSDT"]
        self.assertEqual((a.last, a.pct24h, a.funding, a.oi, a.oi_value, a.turnover24h), (2.0, 0.05, 0.0001, 123.0, 246.0, 1000000.0))
        self.assertEqual(a.prev1h, 0.0)                                     # у Binance нет цены час назад — сканер считает сам
        self.assertEqual(t["XUSDT"].last, 9.0)                              # только Bybit → с Bybit

    def test_binance_down_falls_back_to_bybit_keeping_oi(self):
        m = market()
        m._poll_round()
        m.tickers()                                                         # удачный тик — есть ориентир цены Binance
        m.binance.fail = True
        t = m.tickers()
        self.assertEqual(m.stats["binance_fail"], 1)
        self.assertEqual(t["AUSDT"].last, 2.1)                              # цена с Bybit
        self.assertEqual(t["AUSDT"].oi, 123.0)                              # OI — последний известный с Binance, не Bybit (иначе ложный всплеск)
        self.assertNotIn("BUSDT", t)                                        # на Bybit её нет
        self.assertEqual(t["XUSDT"].last, 9.0)

    def test_fallback_skips_other_asset_with_same_name(self):
        """ONUSDT 09.11: на Bybit под тем же именем акция за $63, на Binance токен за $0.24 — такую цену не подставляем."""
        m = market()
        m.tickers()
        m.binance.fail = True
        m.bybit.tickers = lambda: {"AUSDT": Ticker("AUSDT", 1.0, 63.0, 63.0, 0.0, 63.0, 63.0, 1.0, 63.0, 999.0, 0.0)}
        self.assertNotIn("AUSDT", m.tickers())
        m2 = market()                                                       # и без ориентира (Binance молчит с рестарта) — тоже пропуск
        m2.binance.fail = True
        self.assertNotIn("AUSDT", m2.tickers())


class FakeFut(BinanceFut):
    def __init__(self):
        super().__init__()
        self.last = None

    def _get(self, path, weight=1, **params):
        self.last = (path, params)
        if path == "/fapi/v1/aggTrades":
            return [{"p": "2", "q": "10", "T": 1000, "m": False}, {"p": "2", "q": "5", "T": 4000, "m": True}]
        if path == "/futures/data/globalLongShortAccountRatio":
            return [{"longAccount": "0.63"}]
        if path == "/fapi/v1/openInterest":
            return {"openInterest": "77.5"}
        raise AssertionError(path)


class BinanceScannerCalls(unittest.TestCase):
    def test_recent_trades_ratio_and_oi(self):
        api = FakeFut()
        self.assertEqual(api.recent_trades("AUSDT"), (20.0, 10.0, 3.0))   # m=True — продали по рынку
        self.assertEqual(api.account_ratio("AUSDT"), 0.63)
        self.assertEqual(api.last[1]["period"], "1h")
        self.assertEqual(api.open_interest_now("AUSDT"), 77.5)


if __name__ == "__main__":
    unittest.main()
