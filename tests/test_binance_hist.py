"""История Binance Futures для озера: разбор выгрузок metrics, пагинация свечей/фандинга, склейка выгрузок и REST-хвоста,
ограничитель веса; озеро с доп. рядами биржи."""
import calendar
import tempfile
import unittest
from pathlib import Path

from polyagent.learn.lake import KlineLake
from polyagent.market.binance import AUX_PAGE, DAY, HOUR, PAGE, BinanceFut, _Limiter, _share, parse_metrics

T0 = calendar.timegm((2026, 11, 6, 0, 0, 0))   # 2026-11-06 00:00 UTC
CSV = """create_time,symbol,sum_open_interest,sum_open_interest_value,count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,count_long_short_ratio,sum_taker_long_short_vol_ratio
2026-11-06 00:15:00,ETHUSDT,100,1,4.0,2.0,3.0,1.0
2026-11-06 00:05:00,ETHUSDT,101,1,4.0,2.0,3.0,1.0
2026-11-06 01:30:00,ETHUSDT,120,1,4.0,1.0,1.0,0.5
2026-11-06 01:00:00,ETHUSDT,110,1,4.0,1.0,1.0,0.5
плохая строка
"""


class ParseMetrics(unittest.TestCase):
    def test_nearest_to_hour_and_shares(self):
        rows = parse_metrics(CSV)
        self.assertEqual(sorted(rows), [T0, T0 + HOUR])
        self.assertEqual(rows[T0]["oi"], 101.0)                 # 00:05 ближе к началу часа, чем 00:15
        self.assertAlmostEqual(rows[T0]["lsr"], 0.75)            # long/short 3:1 → 75% счетов в лонге, как buyRatio у Bybit
        self.assertAlmostEqual(rows[T0]["toplsr"], 2 / 3)
        self.assertAlmostEqual(rows[T0]["taker"], 0.5)           # buy/sell 1:1 → половина
        self.assertEqual(rows[T0 + HOUR]["oi"], 110.0)           # ровно :00 выигрывает у :30
        self.assertEqual(_share(0.0), 0.0)


class Fake(BinanceFut):
    """Клиент без сети: REST и выгрузки подменены."""

    def __init__(self):
        super().__init__()
        self.calls: list[tuple[str, dict]] = []
        self.downloads: list[int] = []
        self.days: dict[int, dict | None] = {}
        self.rest_rows: dict[str, list] = {}

    def _get(self, path, weight=1, **params):
        self.calls.append((path, params))
        if path == "/fapi/v1/klines":
            start, end = params["startTime"], params["endTime"]
            rows, t = [], start
            while t <= end and len(rows) < PAGE:
                rows.append([t, "1", "2", "0.5", "1.5", "10", t + 3599_999, "15", 3, "5", "7.5", "0"])
                t += 3_600_000
            return rows
        if path == "/fapi/v1/fundingRate":
            return [{"fundingTime": params["startTime"] + i * 8 * 3_600_000, "fundingRate": "0.0001"} for i in range(3)]
        return [r for r in self.rest_rows.get(path, []) if r["timestamp"] >= params.get("startTime", 0)]

    def _download_day(self, symbol, day):
        self.downloads.append(day)
        return self.days.get(day)


class Klines(unittest.TestCase):
    def test_pagination_forward_and_bar_fields(self):
        api = Fake()
        start = T0
        bars = api.klines_range("ETHUSDT", "60", start, start + (PAGE + 4) * HOUR)
        self.assertEqual(len(bars), PAGE + 5)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(api.calls[0][1]["interval"], "1h")
        self.assertEqual(api.calls[1][1]["startTime"], (start + (PAGE - 1) * HOUR) * 1000 + 1)   # следующая страница сразу за последней свечой
        b = bars[0]
        self.assertEqual((b.ts, b.o, b.h, b.l, b.c, b.v, b.turnover), (start, 1.0, 2.0, 0.5, 1.5, 10.0, 15.0))   # оборот — quote volume

    def test_funding_keys_in_seconds(self):
        api = Fake()
        f = api.funding_history("ETHUSDT", T0, T0 + DAY)
        self.assertEqual(sorted(f), [T0, T0 + 8 * HOUR, T0 + 16 * HOUR])
        self.assertEqual(f[T0], 0.0001)


class AuxHistory(unittest.TestCase):
    """Старые дни — из выгрузок (с кешем на монету), хвост — по REST, до листинга ничего не качаем."""

    def setUp(self):
        self.api = Fake()
        self.now = T0 + 10 * HOUR                                    # 06.11 10:00 UTC
        self.api._onboard = {"XUSDT": T0 - 2 * DAY}                  # залистили 04.11
        for day in (T0 - 2 * DAY, T0 - DAY):                         # выгрузки за 04.11 и 05.11; за 06.11 файла ещё нет
            self.api.days[day] = {day + h * HOUR: {"oi": 1000 + h, "lsr": 0.6, "toplsr": 0.5, "taker": 0.4} for h in range(24)}
        self.api.rest_rows["/futures/data/openInterestHist"] = [{"sumOpenInterest": "2000", "timestamp": (T0 + h * HOUR) * 1000} for h in range(10)]
        self.api.rest_rows["/futures/data/globalLongShortAccountRatio"] = [{"longAccount": "0.55", "timestamp": (T0 + h * HOUR) * 1000} for h in range(10)]

    def test_dumps_plus_rest_tail(self):
        oi = self.api.open_interest_range("XUSDT", T0 - 30 * DAY, self.now)
        self.assertEqual(min(self.api.downloads), T0 - 2 * DAY)                      # раньше листинга не ходили
        self.assertEqual(sorted(self.api.downloads), [T0 - 2 * DAY, T0 - DAY])        # сегодняшний день выгрузкой не бывает
        self.assertEqual(len(oi), 48 + 10)
        self.assertEqual(oi[T0 - 2 * DAY], 1000.0)
        self.assertEqual(oi[T0 + 3 * HOUR], 2000.0)
        rest = [c for c in self.api.calls if c[0] == "/futures/data/openInterestHist"]
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0][1]["startTime"], T0 * 1000)                          # хвост начинается сразу за последним часом выгрузок
        self.assertEqual(rest[0][1]["period"], "1h")
        lsr = self.api.account_ratio_range("XUSDT", T0 - 30 * DAY, self.now)        # второй ряд — из тех же файлов
        self.assertEqual(len(self.api.downloads), 2)
        self.assertEqual(lsr[T0 - DAY], 0.6)
        self.assertEqual(lsr[T0], 0.55)

    def test_rest_pagination(self):
        self.api.rest_rows["/futures/data/openInterestHist"] = [{"sumOpenInterest": "1", "timestamp": (T0 + h * HOUR) * 1000} for h in range(AUX_PAGE)]
        self.api.days = {}
        out = self.api._rest_aux("XUSDT", "oi", T0, T0 + (AUX_PAGE + 5) * HOUR)
        self.assertEqual(len(out), AUX_PAGE)                                          # второй запрос вернул то же — слилось
        self.assertEqual(len(self.api.calls), 2)
        self.assertEqual(self.api.calls[1][1]["startTime"], (T0 + (AUX_PAGE - 1) * HOUR) * 1000 + 1)


class Limiter(unittest.TestCase):
    def test_waits_when_budget_spent(self):
        clock = [0.0]
        slept = []

        def sleep(s):
            slept.append(s)
            clock[0] += s

        lim = _Limiter(10, clock=lambda: clock[0], sleep=sleep)
        lim.take(5)
        lim.take(5)
        self.assertEqual(slept, [])
        lim.take(5)                                                   # бюджет исчерпан — ждём, пока первые записи не устареют
        self.assertTrue(slept)
        self.assertGreater(clock[0], 60)


class FakeAuxApi:
    EXTRA_AUX = ("taker",)

    def open_interest_range(self, symbol, s, e):
        return {int(e // HOUR) * HOUR - HOUR: 5.0}

    def account_ratio_range(self, symbol, s, e):
        return {int(e // HOUR) * HOUR - HOUR: 0.5}

    def funding_history(self, symbol, s, e):
        return {int(e // HOUR) * HOUR - HOUR: 0.0001}

    def extra_aux_range(self, symbol, kind, s, e):
        assert kind == "taker"
        return {int(e // HOUR) * HOUR - HOUR: 0.4}


class LakeExtraAux(unittest.TestCase):
    def test_extra_kind_stored(self):
        lake = KlineLake(Path(tempfile.mkdtemp()) / "k.db")
        n = lake.sync_aux_symbol(FakeAuxApi(), "XUSDT", days=2, now=T0 + 1800)
        self.assertEqual(n, 4)
        kinds = {r[0] for r in lake.db.execute("SELECT DISTINCT kind FROM aux")}
        self.assertEqual(kinds, {"oi", "lsr", "funding", "taker"})
        self.assertEqual(lake.aux("XUSDT", "taker"), {T0 - HOUR: 0.4})
        lake.db.close()


if __name__ == "__main__":
    unittest.main()
