"""Правила входа от 18.11.2026 (решения автора после разбора по группам): ренж-бот и книга сетапов не берут лонг, когда цена
прижата к лою суток; сетапы не входят вдогонку; правило «против хода суток» у ренж-бота выключено, у сетапов — только шорты."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.context import day_context, move4  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)


def hourly(closes, spread=0.2, now=T0):
    """Закрытые часовые свечи с заданными закрытиями (последняя закрылась в now) и текущая незакрытая."""
    n, out, prev = len(closes), [], closes[0]
    for i, c in enumerate(closes):
        out.append(Bar(now - (n - i) * H, prev, max(prev, c) + spread, min(prev, c) - spread, c, 1.0, 1e6))
        prev = c
    out.append(Bar(now, prev, prev, prev, prev, 1.0, 0.0))
    return out


PRESSED_LOW = [106.0] * 18 + [103.0] * 6 + [101.6] * 6        # сутки −4%, шесть последних часов у лоя суток
FLUSH_LOW = [106.0] * 29 + [101.6]                            # те же −4%, но одним часом: у лоя цена не сидела
PRESSED_HIGH = [112.0] * 18 + [116.0] * 6 + [118.4] * 6       # зеркально: шесть часов у хая суток
FALL = [118.0] * 6 + [118.0 - 16.0 * i / 23 for i in range(24)]   # сутки −13.5% ровным ходом
RISE = [103.0] * 6 + [103.0 + 15.5 * i / 23 for i in range(24)]   # сутки +15%


def tick(sym, price, bars):
    return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=5e6), range=R, range_ts=T0, bars=bars)


class Helpers(unittest.TestCase):
    def test_move4_is_the_same_number_as_px4_in_the_snapshot(self):
        bars = hourly([100.0] * 26 + [100.0, 101.0, 103.0, 106.0])
        self.assertAlmostEqual(move4(bars), bars[-1].c / bars[-5].c - 1)
        self.assertAlmostEqual(move4(bars), 0.06)
        self.assertIsNone(move4(bars[:5]))
        self.assertIsNone(move4(None))
        self.assertIsNone(move4([SimpleNamespace(c=0)] * 6))

    def test_scenarios_are_what_they_claim(self):
        self.assertEqual(day_context(hourly(PRESSED_LOW), 101.5, 1, T0).hours, 6)
        self.assertEqual(day_context(hourly(FLUSH_LOW), 101.5, 1, T0).hours, 1)
        self.assertLess(day_context(hourly(PRESSED_LOW), 101.5, 1, T0).run, 0.10)        # до правила «против хода суток» не дотягивает
        self.assertEqual(day_context(hourly(PRESSED_HIGH), 118.5, -1, T0).hours, 6)


class RangeBotPressed(unittest.TestCase):
    def setUp(self):
        self.skips, self.logs = [], []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: "")

    def bot(self, **kw):
        return PaperTrader(sqlite3.connect(":memory:"), Params(max_run=0.0, **kw), Costs(), log=self.logs.append, journal=self.journal)

    def enter(self, pt, bars, mid=110.0, edge=101.5, t=T0):
        pt.on_tick(tick("AUSDT", mid, bars), t)
        pt.on_tick(tick("AUSDT", edge, bars), t + 5)
        return pt

    def test_long_at_a_pressed_low_is_skipped_and_journaled(self):
        pt = self.enter(self.bot(pressed_long=0.5), hourly(PRESSED_LOW))
        self.assertEqual((pt.positions, pt.stats["skipped_pressed"], pt.stats["opened"], pt.stats["transitions"]), ({}, 1, 0, 1))
        (a, kw), = self.skips
        self.assertEqual(a[:3] + (a[5],), ("range", "AUSDT", 1, "pressed"))
        self.assertEqual((kw["extra"]["lo"], kw["extra"]["hi"]), (100.0, 120.0))
        self.assertTrue(any("цена прижата к лою суток (6 из 6 последних часов у края)" in x for x in self.logs))

    def test_long_after_a_one_hour_flush_is_taken(self):
        pt = self.enter(self.bot(pressed_long=0.5), hourly(FLUSH_LOW))
        self.assertEqual((pt.positions["AUSDT"].side, pt.stats["skipped_pressed"], self.skips), (1, 0, []))

    def test_short_at_a_pressed_high_is_taken_unless_switched_on(self):
        pt = self.enter(self.bot(pressed_long=0.5), hourly(PRESSED_HIGH), edge=118.5)
        self.assertEqual(pt.positions["AUSDT"].side, -1)                              # правило только для лонгов
        strict = self.enter(self.bot(pressed_long=0.5, pressed_short=0.5), hourly(PRESSED_HIGH), edge=118.5)
        self.assertEqual((strict.positions, self.skips[-1][0][5]), ({}, "pressed"))

    def test_rule_is_off_in_params_and_on_in_the_live_config(self):
        pt = self.enter(self.bot(), hourly(PRESSED_LOW))
        self.assertEqual((pt.positions["AUSDT"].side, pt.stats["skipped_pressed"]), (1, 0))
        self.assertEqual((config.PAPER_PRESSED_LONG, config.PAPER_MAX_RUN), (0.5, 0.0))   # прижатость включена, «против хода суток» выключено
        no_bars = self.enter(self.bot(pressed_long=0.5), None)                          # свечей нет — не фильтруем
        self.assertIn("AUSDT", no_bars.positions)

    def test_trembling_price_is_journaled_once_in_two_hours(self):
        pt = self.bot(pressed_long=0.5)
        bars = hourly(PRESSED_LOW)
        for i, px in enumerate((110.0, 101.5, 110.0, 101.5, 110.0, 101.5)):
            pt.on_tick(tick("AUSDT", px, bars), T0 + 5 * i)
        self.assertEqual((len(self.skips), pt.stats["skipped_pressed"]), (1, 3))

    def test_pressed_comes_before_the_wide_stop_rule(self):
        pt = self.enter(self.bot(pressed_long=0.5, max_stop=0.001), hourly(PRESSED_LOW))   # подходят оба правила — в журнале причина pressed
        self.assertEqual((self.skips[0][0][5], pt.stats["skipped_pressed"], pt.stats["skipped_wide"]), ("pressed", 1, 0))

    def test_summary_carries_the_switches_for_the_dashboard(self):
        s = self.bot(pressed_long=0.5).summary({})
        self.assertEqual((s["pressed_long"], s["max_run"], s["skipped_pressed"]), (0.5, 0.0, 0))


class SetupsRules(unittest.TestCase):
    def setUp(self):
        self.skips = []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append(a), snapshot=lambda *a, **kw: "")

    def book(self, **kw):
        return PaperSetups(sqlite3.connect(":memory:"), SetupParams(**kw), Costs(), log=QUIET, journal=self.journal)

    def test_pressed_long_is_skipped(self):
        b = self.book(pressed_long=0.5, max_run=0.0)
        self.assertIsNone(b.on_setup("AUSDT", "Снят лой", 1, 8.0, 101.5, T0, atr=2.0, bars=hourly(PRESSED_LOW)))
        self.assertEqual(self.skips[0][:3] + (self.skips[0][5], self.skips[0][6]), ("setups", "AUSDT", 1, "pressed", "Снят лой"))
        self.assertEqual(b.on_setup("BUSDT", "Снят лой", 1, 8.0, 101.5, T0, atr=2.0, bars=hourly(FLUSH_LOW)).side, 1)   # резкий пролив — берём
        self.assertEqual(self.book(max_run=0.0).on_setup("AUSDT", "Снят лой", 1, 8.0, 101.5, T0, atr=2.0, bars=hourly(PRESSED_LOW)).side, 1)

    def test_pressed_short_is_taken_while_the_rule_is_for_longs_only(self):
        b = self.book(pressed_long=0.5, max_run=0.0)
        self.assertEqual(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 118.5, T0, atr=2.0, bars=hourly(PRESSED_HIGH)).side, -1)

    def test_chasing_entry_is_skipped_in_both_directions(self):
        up = hourly([100.0] * 26 + [100.0, 101.0, 103.0, 106.0])                  # +6% за 4 часа
        dn = hourly([100.0] * 26 + [100.0, 99.0, 97.0, 94.0])                     # −6% за 4 часа
        b = self.book(max_chase=0.05, max_run=0.0)
        self.assertIsNone(b.on_setup("AUSDT", "Сходятся факторы", 1, 8.0, 106.0, T0, atr=2.0, bars=up))      # лонг вдогонку росту
        self.assertIsNone(b.on_setup("BUSDT", "Сходятся факторы", -1, 8.0, 94.0, T0, atr=2.0, bars=dn))     # шорт вдогонку падению
        self.assertEqual([s[5] for s in self.skips], ["chase", "chase"])
        self.assertEqual(b.on_setup("CUSDT", "Снят хай", -1, 8.0, 106.0, T0, atr=2.0, bars=up).side, -1)       # против хода — не «вдогонку»
        self.assertEqual(self.book(max_run=0.0).on_setup("AUSDT", "Сходятся факторы", 1, 8.0, 106.0, T0, atr=2.0, bars=up).side, 1)   # выключено — как раньше

    def test_chasing_card_does_not_flip_an_open_position(self):
        up = hourly([100.0] * 26 + [100.0, 101.0, 103.0, 106.0])
        b = self.book(max_chase=0.05, max_run=0.0)
        short = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0 - 5 * H, atr=2.0, bars=hourly([100.0] * 30, now=T0 - 5 * H))
        self.assertIsNone(b.on_setup("AUSDT", "Сходятся факторы", 1, 9.0, 106.0, T0, atr=2.0, bars=up))
        self.assertEqual((b.positions["AUSDT"], len(b.trades)), (short, 0))            # шорт жив, переворота по карточке «вдогонку» нет

    def test_run_rule_can_be_limited_to_one_side(self):
        shorts_only = self.book(max_run=0.10, max_run_sides=-1)
        self.assertEqual(shorts_only.on_setup("AUSDT", "Снят лой", 1, 8.0, 102.0, T0, atr=2.0, bars=hourly(FALL)).side, 1)    # лонг после −13% берём
        self.assertIsNone(shorts_only.on_setup("BUSDT", "Снят хай", -1, 8.0, 118.5, T0, atr=2.0, bars=hourly(RISE)))          # шорт после +15% — нет
        self.assertEqual(self.skips[-1][5], "run")
        both = self.book(max_run=0.10)
        self.assertIsNone(both.on_setup("AUSDT", "Снят лой", 1, 8.0, 102.0, T0, atr=2.0, bars=hourly(FALL)))                 # по умолчанию — обе стороны
        longs_only = self.book(max_run=0.10, max_run_sides=1)
        self.assertEqual(longs_only.on_setup("BUSDT", "Снят хай", -1, 8.0, 118.5, T0, atr=2.0, bars=hourly(RISE)).side, -1)

    def test_live_config(self):
        self.assertEqual((config.PAPER_SETUP_PRESSED_LONG, config.PAPER_SETUP_MAX_CHASE, config.PAPER_SETUP_MAX_RUN), (0.5, 0.05, 0.0))
        self.assertEqual((config.PAPER_SETUP_REVERSE, config.PAPER_SETUP_REENTRY_H), (True, 0.0))      # переворот и пауза проверены 18.11: сами по себе ничего не дают — как было
        self.assertEqual((config.PAPER_MIN_TURNOVER, config.PAPER_MAX_STOP, config.PAPER_SCALP_MIN_TURNOVER), (0.0, 0.0, 2e6))   # у ренж-бота порог оборота снят, у скальпа оставлен

    def test_opposite_card_does_not_flip_when_reversal_is_off(self):
        b = self.book(reverse=False, max_run=0.0)
        flat = hourly([100.0] * 30)
        short = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=2.0, bars=flat)
        self.assertIsNone(b.on_setup("AUSDT", "Снят лой", 1, 9.0, 100.5, T0 + 600, atr=2.0, bars=flat))
        self.assertEqual((b.positions["AUSDT"], len(b.trades)), (short, 0))            # шорт жив: ни закрытия, ни переворота
        self.assertEqual(self.skips[-1][:3] + (self.skips[-1][5], self.skips[-1][6]), ("setups", "AUSDT", 1, "noflip", "Снят лой"))
        b.on_setup("AUSDT", "Снят лой", 1, 9.0, 100.6, T0 + 900, atr=2.0, bars=flat)   # та же карточка ещё раз — в журнал не чаще раза в 2 часа
        self.assertEqual(sum(1 for s in self.skips if s[5] == "noflip"), 1)
        self.assertIsNone(b.on_setup("AUSDT", "Снят хай", -1, 9.0, 100.6, T0 + 1000, atr=2.0, bars=flat))   # карточка в ту же сторону — как раньше, без записи
        self.assertEqual(sum(1 for s in self.skips if s[5] == "noflip"), 1)
        on = self.book(max_run=0.0)                                                 # переворот включён (по умолчанию в параметрах) — как раньше
        on.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=2.0, bars=flat)
        self.assertEqual(on.on_setup("AUSDT", "Снят лой", 1, 9.0, 100.5, T0 + 600, atr=2.0, bars=flat).side, 1)
        self.assertEqual(on.trades[-1].reason, "reverse")

    def test_pause_after_an_exit(self):
        b = self.book(reentry_h=1.0, max_run=0.0)
        flat = hourly([100.0] * 30)
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=2.0, bars=flat)
        b.on_tick("AUSDT", 96.0, 0.0, T0 + 600)                                      # цель 1.5 ATR = 97 — закрылась
        self.assertEqual((b.positions, b.trades[-1].reason), ({}, "tp"))
        self.assertIsNone(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 96.5, T0 + 1800, atr=2.0, bars=flat))     # через 20 минут после выхода — пауза
        self.assertEqual((self.skips[-1][5], b.positions), ("reentry", {}))
        self.assertIsNone(b.on_setup("AUSDT", "Снят лой", 1, 8.0, 96.5, T0 + 2400, atr=2.0, bars=flat))      # в другую сторону — тоже пауза
        self.assertEqual(b.on_setup("BUSDT", "Снят хай", -1, 8.0, 100.0, T0 + 2400, atr=2.0, bars=flat).side, -1)   # другая монета — берём
        self.assertEqual(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 96.5, T0 + 600 + 3700, atr=2.0, bars=flat).side, -1)   # прошёл час — берём
        off = self.book(max_run=0.0)                                                # пауза выключена (по умолчанию в параметрах)
        off.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=2.0, bars=flat)
        off.on_tick("AUSDT", 96.0, 0.0, T0 + 600)
        self.assertEqual(off.on_setup("AUSDT", "Снят хай", -1, 8.0, 96.5, T0 + 1800, atr=2.0, bars=flat).side, -1)

    def test_pause_survives_a_restart(self):
        db = sqlite3.connect(":memory:")
        flat = hourly([100.0] * 30)
        b = PaperSetups(db, SetupParams(reentry_h=1.0, max_run=0.0), Costs(), log=QUIET, journal=self.journal)
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=2.0, bars=flat)
        b.on_tick("AUSDT", 96.0, 0.0, T0 + 600)
        again = PaperSetups(db, SetupParams(reentry_h=1.0, max_run=0.0), Costs(), log=QUIET, journal=self.journal)   # перезапуск: время выхода — из сделок
        self.assertIsNone(again.on_setup("AUSDT", "Снят хай", -1, 8.0, 96.5, T0 + 1800, atr=2.0, bars=flat))


if __name__ == "__main__":
    unittest.main()
