"""Пропуски по контексту суток (11.11, разбор ERA): ренж-бот и книга сетапов не входят против хода суток от 10%,
скальп и ренж-скальп не берут лонг, когда цена часами прижата к лою суток."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.context import day_context  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600        # ровно начало часа
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)


def hourly(closes, spread=0.2, now=T0):
    """Закрытые часовые свечи с заданными закрытиями (последняя закрылась в now) + текущая незакрытая."""
    n = len(closes)
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Bar(now - (n - i) * H, prev, max(prev, c) + spread, min(prev, c) - spread, c, 1.0, 1e6))
        prev = c
    return out + [Bar(now, prev, prev, prev, prev, 1.0, 1e6)]


RALLY = [100.0] * 6 + [100 + 15 * i / 23 for i in range(24)]          # сутки роста 100 → 115, последние часы у хая
DUMP = [100.0] * 6 + [100 - 15 * i / 23 for i in range(24)]           # сутки падения 100 → 85
FLAT = [110.0 + (0.5 if i % 2 else -0.5) for i in range(30)]          # спокойные сутки
FLUSH = [110.0] * 29 + [109.0]                                        # весь день наверху, сейчас резкий пролив
PRESSED = [110.0] * 22 + [104.0, 101.5, 101.0, 100.8, 101.2, 100.9, 101.1, 100.7]   # упали и шесть часов стоим у лоя


class Context(unittest.TestCase):
    def test_run_against_the_trade(self):
        short = day_context(hourly(RALLY), 115.0, -1, T0)
        self.assertAlmostEqual(short.run, 0.15, places=2)              # шорт против роста на 15%
        self.assertEqual(short.hold, 1.0)                              # и все шесть часов у хая
        self.assertGreater(short.pos, 0.95)
        long = day_context(hourly(RALLY), 115.0, 1, T0)
        self.assertAlmostEqual(long.run, -0.15, places=2)              # лонг по ходу — минус
        self.assertEqual(long.hold, 0.0)
        self.assertAlmostEqual(day_context(hourly(DUMP), 85.0, 1, T0).run, 0.15, places=2)

    def test_pressed_versus_flush(self):
        self.assertEqual(day_context(hourly(FLUSH), 100.5, 1, T0).hold, 0.0)       # пролили только что: у лоя ни одного закрытого часа
        c = day_context(hourly(PRESSED), 100.9, 1, T0)
        self.assertEqual((c.hold, c.hours), (1.0, 6))
        half = day_context(hourly([110.0] * 27 + [101.0, 101.2, 100.9]), 101.0, 1, T0)
        self.assertEqual(half.hours, 3)

    def test_unknown_when_history_is_short_stale_or_malformed(self):
        self.assertIsNone(day_context(hourly(RALLY[-20:]), 115.0, -1, T0))         # меньше суток
        self.assertIsNone(day_context(hourly(RALLY), 115.0, -1, T0 + 5 * H))       # свечи не обновлялись 5 часов
        self.assertIsNotNone(day_context(hourly(RALLY), 115.0, -1, T0 + 2 * H))
        self.assertIsNone(day_context([SimpleNamespace(h=1, l=1, c=1)] * 30, 1.0, -1, T0))   # свечи без времени
        self.assertIsNone(day_context([], 1.0, -1, T0))
        self.assertIsNone(day_context(hourly(RALLY), 115.0, 0, T0))
        self.assertIsNotNone(day_context(hourly(RALLY), 115.0, -1))                # без now: последняя свеча считается текущей


def tick(sym, price, bars, turnover=5e6):
    return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=turnover), range=R, range_ts=T0, bars=bars)


class RangeBot(unittest.TestCase):
    def enter_top(self, bars, **params):
        pt = PaperTrader(sqlite3.connect(":memory:"), Params(**params), Costs(), log=QUIET)
        pt.on_tick(tick("AUSDT", 110.0, bars), T0)            # середина коридора
        pt.on_tick(tick("AUSDT", 118.5, bars), T0 + 5)        # верхняя зона -> шорт
        return pt

    def test_short_against_a_strong_day_is_skipped(self):
        rally = hourly([103.0] * 6 + [103 + 15.5 * i / 23 for i in range(24)])     # за сутки 103 → 118.5 (+15%)
        pt = self.enter_top(rally)
        self.assertEqual((pt.positions, pt.stats["skipped_run"], pt.stats["opened"], pt.stats["transitions"]), ({}, 1, 0, 1))
        self.assertEqual(self.enter_top(rally, max_run=0.0).positions["AUSDT"].side, -1)   # правило выключено — как раньше

    def test_ordinary_touch_of_the_edge_is_taken(self):
        calm = hourly([112.0 + 6.0 * i / 29 for i in range(30)])                   # за сутки +5%
        pt = self.enter_top(calm)
        self.assertEqual((pt.positions["AUSDT"].side, pt.stats["skipped_run"]), (-1, 0))
        no_bars = self.enter_top(None)                                             # свечей нет — не фильтруем
        self.assertIn("AUSDT", no_bars.positions)

    def test_long_after_a_strong_fall_is_skipped(self):
        dump = hourly([117.0] * 6 + [117 - 15.5 * i / 23 for i in range(24)])      # за сутки 117 → 101.5 (−13%)
        pt = PaperTrader(sqlite3.connect(":memory:"), Params(), Costs(), log=QUIET)
        pt.on_tick(tick("AUSDT", 110.0, dump), T0)
        pt.on_tick(tick("AUSDT", 101.5, dump), T0 + 5)
        self.assertEqual((pt.positions, pt.stats["skipped_run"]), ({}, 1))


class RangeBotTurnover(unittest.TestCase):
    """Порог оборота проверяет сама книга: на тонкой монете не входит, но пишет сигнал в журнал пропусков."""

    def setUp(self):
        self.skips = []
        journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: "")
        self.pt = PaperTrader(sqlite3.connect(":memory:"), Params(), Costs(), log=QUIET, journal=journal, min_turnover=2e6)
        self.calm = hourly([112.0 + 6.0 * i / 29 for i in range(30)])

    def test_thin_coin_signal_is_logged_not_traded(self):
        self.pt.on_tick(tick("TUSDT", 110.0, self.calm, turnover=4e5), T0)
        self.pt.on_tick(tick("TUSDT", 118.5, self.calm, turnover=4e5), T0 + 5)      # верхняя зона на тонкой монете
        self.assertEqual(self.pt.positions, {})
        st = self.pt.stats
        self.assertEqual((st["skipped_turnover"], st["transitions"], st["opened"]), (1, 0, 0))   # в «переходы» тонкие не идут
        self.assertNotIn("TUSDT", self.pt.candidates)                               # и в «годные коридоры» тоже
        (a, kw), = self.skips
        self.assertEqual(a[:3] + (a[5],), ("range", "TUSDT", -1, "turnover"))
        self.assertEqual(kw["extra"], {"turnover": 4e5, "lo": R.lo, "hi": R.hi})         # по краям коридора потом восстановим стоп и цель
        self.pt.on_tick(tick("TUSDT", 118.6, self.calm, turnover=4e5), T0 + 10)     # стоит в зоне — второй раз не пишем
        self.assertEqual(len(self.skips), 1)

    def test_same_signal_is_logged_once_in_two_hours(self):
        for i, px in enumerate((110.0, 118.5, 110.0, 118.5, 110.0, 118.5)):         # цена дёргается на границе зоны
            self.pt.on_tick(tick("TUSDT", px, self.calm, turnover=4e5), T0 + 5 * i)
        self.assertEqual((len(self.skips), self.pt.stats["skipped_turnover"]), (1, 1))
        self.pt.on_tick(tick("TUSDT", 110.0, self.calm, turnover=4e5), T0 + 7300)
        self.pt.on_tick(tick("TUSDT", 118.5, self.calm, turnover=4e5), T0 + 7305)   # через два часа — новая запись
        self.assertEqual((len(self.skips), self.pt.stats["skipped_turnover"]), (2, 2))

    def test_liquid_coin_is_traded_as_before(self):
        self.pt.on_tick(tick("AUSDT", 110.0, self.calm), T0)
        self.pt.on_tick(tick("AUSDT", 118.5, self.calm), T0 + 5)
        self.assertEqual((self.pt.positions["AUSDT"].side, self.pt.stats["skipped_turnover"], self.skips), (-1, 0, []))
        self.assertIn("AUSDT", self.pt.candidates)

    def test_coin_that_got_liquid_while_at_the_edge_is_not_entered_late(self):
        self.pt.on_tick(tick("TUSDT", 110.0, self.calm, turnover=4e5), T0)
        self.pt.on_tick(tick("TUSDT", 118.5, self.calm, turnover=4e5), T0 + 5)      # сигнал был, пока монета тонкая
        self.pt.on_tick(tick("TUSDT", 118.5, self.calm, turnover=3e6), T0 + 10)     # оборот вырос, цена всё там же — это уже не вход в зону
        self.assertEqual(self.pt.positions, {})

    def test_threshold_off(self):
        pt = PaperTrader(sqlite3.connect(":memory:"), Params(), Costs(), log=QUIET)
        pt.on_tick(tick("TUSDT", 110.0, self.calm, turnover=4e5), T0)
        pt.on_tick(tick("TUSDT", 118.5, self.calm, turnover=4e5), T0 + 5)
        self.assertIn("TUSDT", pt.positions)


class SetupsBook(unittest.TestCase):
    def book(self, **kw):
        return PaperSetups(sqlite3.connect(":memory:"), SetupParams(**kw), Costs(), log=QUIET)

    def test_card_against_a_strong_day_is_ignored(self):
        b = self.book()
        self.assertIsNone(b.on_setup("ERAUSDT", "Снят хай", -1, 8.0, 115.0, T0, atr=2.0, bars=hourly(RALLY)))
        self.assertEqual(b.positions, {})
        self.assertEqual(b.on_setup("ERAUSDT", "Сходятся факторы", 1, 8.5, 115.0, T0 + 60, atr=2.0, bars=hourly(RALLY)).side, 1)   # по ходу — берём
        self.assertEqual(self.book(max_run=0.0).on_setup("ERAUSDT", "Снят хай", -1, 8.0, 115.0, T0, atr=2.0, bars=hourly(RALLY)).side, -1)

    def test_such_a_card_does_not_flip_an_open_position(self):
        b = self.book()
        long = b.on_setup("ERAUSDT", "Сходятся факторы", 1, 8.5, 108.0, T0 - 6 * H, atr=2.0, bars=hourly(FLAT, now=T0 - 6 * H))
        self.assertIsNone(b.on_setup("ERAUSDT", "Снят хай", -1, 9.0, 115.0, T0, atr=2.0, bars=hourly(RALLY)))
        self.assertEqual((b.positions["ERAUSDT"], len(b.trades)), (long, 0))       # лонг жив, переворота нет

    def test_modest_day_changes_nothing(self):
        b = self.book()
        self.assertEqual(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.5, T0, atr=2.0, bars=hourly(FLAT)).side, -1)


class ScalpBooks(unittest.TestCase):
    def scalp(self, **kw):
        return PaperScalp(sqlite3.connect(":memory:"), ScalpParams(**kw), Costs(), log=QUIET)

    def test_long_is_skipped_when_price_sits_at_the_day_low(self):
        s = self.scalp()
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.9, T0, atr=2.0, turnover=5e6, bars=hourly(PRESSED)))
        self.assertIsNone(s.on_signal("BUSDT", "снят лой у низа коридора", 1, 100.9, T0, atr=2.0, turnover=5e6, bars=hourly(PRESSED)))
        st = s.summary({})
        self.assertEqual((st["pressed"], st["opened"], st["cards"]), (2, 0, 2))

    def test_long_after_a_sharp_flush_is_taken(self):
        s = self.scalp()
        self.assertEqual(s.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.5, T0, atr=2.0, turnover=5e6, bars=hourly(FLUSH)).side, 1)
        self.assertEqual(s.on_card("BUSDT", "Ложный пробой вниз", 1, 6.0, 100.9, T0, atr=2.0, turnover=5e6).side, 1)       # без свечей — как раньше
        self.assertEqual(self.scalp(pressed_long=0.0).on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.9, T0, atr=2.0, turnover=5e6,
                                                              bars=hourly(PRESSED)).side, 1)

    def test_short_at_the_day_high_is_still_taken_unless_switched_on(self):
        era = hourly(RALLY)                                                         # +15% за сутки, шесть часов у хая — как ERA 11.11
        s = self.scalp()
        self.assertEqual(s.on_card("ERAUSDT", "Ложный пробой вверх", -1, 9.0, 115.0, T0, atr=2.0, turnover=5e6, bars=era).side, -1)
        strict = self.scalp(pressed_short=0.5)
        self.assertIsNone(strict.on_card("ERAUSDT", "Ложный пробой вверх", -1, 9.0, 115.0, T0, atr=2.0, turnover=5e6, bars=era))
        self.assertEqual(strict.stats["pressed"], 1)

    def test_scanner_hands_the_bars_to_both_scalp_books(self):
        sc = Scanner.__new__(Scanner)
        sc.log = QUIET
        sc.paper_setups = None
        sc.paper_scalp = self.scalp()
        st = SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=100.9, turnover24h=1e7), bars=hourly(PRESSED), range=R)
        card = SimpleNamespace(name="Ложный пробой вниз", bias=1, score=8.0)
        sc._paper_on_cards(st, [], [card], T0)
        self.assertEqual((sc.paper_scalp.positions, sc.paper_scalp.stats["pressed"]), ({}, 1))


if __name__ == "__main__":
    unittest.main()
