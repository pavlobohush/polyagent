"""Лонг только с попутной карточкой по монете (18.11.2026, решение автора после полного перебора фильтров): ренж-бот, сетапы,
скальп и ренж-скальп не берут лонг, если по монете нет действующей карточки вверх (у книг, входящих по карточке, — кроме той,
по которой сам вход). У сетапов дополнительно включён «прижатый шорт»."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.journal import Journal  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
UP, DOWN = ("Снят лой", 1, 7.5), ("Снят хай", -1, 8.0)


def hourly(closes, spread=0.2, now=T0):
    n, out, prev = len(closes), [], closes[0]
    for i, c in enumerate(closes):
        out.append(Bar(now - (n - i) * H, prev, max(prev, c) + spread, min(prev, c) - spread, c, 1.0, 1e6))
        prev = c
    out.append(Bar(now, prev, prev, prev, prev, 1.0, 0.0))
    return out


FLUSH = hourly([106.0] * 29 + [101.6])          # цена пришла к лою одним часом: не «прижата»
PRESSED_HIGH = hourly([112.0] * 18 + [116.0] * 6 + [118.4] * 6)


class Base(unittest.TestCase):
    def setUp(self):
        self.skips, self.asked, self.cards = [], [], []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append(a), snapshot=lambda *a, **kw: "", cards=self._cards)

    def _cards(self, symbol, exclude=""):
        self.asked.append((symbol, exclude))
        return [c for c in self.cards if c[0] != exclude]


class RangeBot(Base):
    def bot(self, journal="std", **kw):
        return PaperTrader(sqlite3.connect(":memory:"), Params(max_run=0.0, **kw), Costs(), log=QUIET, journal=self.journal if journal == "std" else journal)

    def enter(self, pt, edge=101.5):
        st = lambda px: SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=px, funding=0.0, turnover24h=5e6), range=R, range_ts=T0, bars=FLUSH)   # noqa: E731
        pt.on_tick(st(110.0), T0)
        pt.on_tick(st(edge), T0 + 5)
        return pt

    def test_long_without_an_up_card_is_skipped(self):
        pt = self.enter(self.bot(need_card_long=True))
        self.assertEqual((pt.positions, pt.stats["skipped_nocard"], pt.stats["opened"]), ({}, 1, 0))
        self.assertEqual(self.skips[0][:3] + (self.skips[0][5],), ("range", "AUSDT", 1, "nocard"))
        self.cards = [DOWN]                                                   # карточка есть, но вниз — не считается
        self.assertEqual(self.enter(self.bot(need_card_long=True)).positions, {})

    def test_long_with_an_up_card_is_taken(self):
        self.cards = [DOWN, UP]
        pt = self.enter(self.bot(need_card_long=True))
        self.assertEqual((pt.positions["AUSDT"].side, pt.stats["skipped_nocard"], self.skips), (1, 0, []))

    def test_shorts_are_not_touched(self):
        pt = self.enter(self.bot(need_card_long=True), edge=118.5)
        self.assertEqual((pt.positions["AUSDT"].side, self.asked), (-1, []))        # для шорта карточки даже не спрашиваем

    def test_off_by_default_and_without_cards_source(self):
        self.assertEqual(self.enter(self.bot()).positions["AUSDT"].side, 1)        # в параметрах выключено
        no_cards = SimpleNamespace(skip=lambda *a, **kw: None, snapshot=lambda *a, **kw: "")
        self.assertEqual(self.enter(self.bot(journal=no_cards, need_card_long=True)).positions["AUSDT"].side, 1)   # журнал без карточек — не фильтруем
        self.assertEqual(self.enter(self.bot(journal=None, need_card_long=True)).positions["AUSDT"].side, 1)

    def test_summary_and_live_config(self):
        s = self.bot(need_card_long=True).summary({})
        self.assertEqual((s["need_card_long"], s["skipped_nocard"]), (True, 0))
        self.assertTrue(config.PAPER_NEED_CARD_LONG and config.PAPER_SETUP_NEED_CARD_LONG and config.PAPER_SCALP_NEED_CARD_LONG and config.PAPER_RSCALP_NEED_CARD_LONG)
        self.assertEqual((config.PAPER_SETUP_PRESSED_SHORT, config.PAPER_PRESSED_SHORT, config.PAPER_SCALP_PRESSED_SHORT), (0.5, 0.0, 0.0))   # зеркало — только у сетапов


class Setups(Base):
    def book(self, **kw):
        return PaperSetups(sqlite3.connect(":memory:"), SetupParams(max_run=0.0, **kw), Costs(), log=QUIET, journal=self.journal)

    def test_long_card_needs_another_up_card(self):
        b = self.book(need_card_long=True)
        self.cards = [UP]                                                     # единственная карточка вверх — та самая, по которой входим
        self.assertIsNone(b.on_setup("AUSDT", "Снят лой", 1, 8.0, 101.5, T0, atr=2.0, bars=FLUSH))
        self.assertEqual((self.skips[-1][5], self.skips[-1][6], self.asked[-1]), ("nocard", "Снят лой", ("AUSDT", "Снят лой")))
        self.cards = [UP, ("Ложный пробой вниз", 1, 6.0)]
        self.assertEqual(b.on_setup("AUSDT", "Снят лой", 1, 8.0, 101.5, T0 + 60, atr=2.0, bars=FLUSH).side, 1)

    def test_short_card_is_taken_as_before(self):
        b = self.book(need_card_long=True)
        self.assertEqual(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=hourly([110.0] * 30)).side, -1)
        self.assertEqual(self.asked, [])

    def test_pressed_short_is_skipped_when_switched_on(self):
        b = self.book(pressed_short=0.5)
        self.assertIsNone(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 118.5, T0, atr=2.0, bars=PRESSED_HIGH))
        self.assertEqual(self.skips[-1][5], "pressed")
        self.assertEqual(self.book().on_setup("AUSDT", "Снят хай", -1, 8.0, 118.5, T0, atr=2.0, bars=PRESSED_HIGH).side, -1)


class ScalpBooks(Base):
    def scalp(self, **kw):
        return PaperScalp(sqlite3.connect(":memory:"), ScalpParams(**kw), Costs(), log=QUIET, journal=self.journal)

    def test_long_needs_another_up_card(self):
        s = self.scalp(need_card_long=True)
        self.cards = [("Ложный пробой вниз", 1, 6.0)]                         # только карточка самого входа
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.5, T0, atr=2.0, turnover=5e6, bars=FLUSH))
        self.assertEqual((s.stats["nocard"], self.skips[-1][5]), (1, "nocard"))
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.5, T0 + 60, atr=2.0, turnover=5e6, bars=FLUSH))
        self.assertEqual((s.stats["nocard"], sum(1 for x in self.skips if x[5] == "nocard")), (2, 1))   # в журнал — раз в полчаса
        self.cards.append(UP)
        self.assertEqual(s.on_card("BUSDT", "Ложный пробой вниз", 1, 6.0, 100.5, T0, atr=2.0, turnover=5e6, bars=FLUSH).side, 1)

    def test_range_scalp_signal_counts_any_up_card(self):
        s = self.scalp(need_card_long=True, setups={})
        self.assertIsNone(s.on_signal("AUSDT", "снят лой у низа коридора", 1, 100.5, T0, atr=2.0, turnover=5e6, bars=FLUSH))
        self.cards = [UP]
        self.assertEqual(s.on_signal("BUSDT", "снят лой у низа коридора", 1, 100.5, T0, atr=2.0, turnover=5e6, bars=FLUSH).side, 1)

    def test_shorts_and_default_are_untouched(self):
        s = self.scalp(need_card_long=True)
        self.assertEqual(s.on_card("AUSDT", "Ложный пробой вверх", -1, 6.0, 110.0, T0, atr=2.0, turnover=5e6, bars=hourly([110.0] * 30)).side, -1)
        self.assertEqual(self.scalp().on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.5, T0, atr=2.0, turnover=5e6, bars=FLUSH).side, 1)


class JournalCards(unittest.TestCase):
    def test_cards_of_a_coin(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE setups (id INTEGER PRIMARY KEY, symbol TEXT, name TEXT, bias INTEGER, score REAL, active INTEGER)")
        db.executemany("INSERT INTO setups(symbol, name, bias, score, active) VALUES (?,?,?,?,?)",
                       [("AUSDT", "Снят лой", 1, 7.5, 1), ("AUSDT", "Снят хай", -1, 8.0, 1), ("AUSDT", "Сжатие у уровня", 0, 6.0, 1),
                        ("AUSDT", "Ложный пробой вниз", 1, 6.0, 0), ("BUSDT", "Снят лой", 1, 9.0, 1)])
        j = Journal(db, lambda s: None, log=QUIET)
        self.assertEqual(sorted(j.cards("AUSDT")), [("Снят лой", 1, 7.5), ("Снят хай", -1, 8.0)])     # без карточек без направления и снятых
        self.assertEqual(j.cards("AUSDT", exclude="Снят лой"), [("Снят хай", -1, 8.0)])
        self.assertEqual(j.cards("CUSDT"), [])


if __name__ == "__main__":
    unittest.main()
