"""Мульти-бот (18.11.2026, автор): одна
книга, сигналы четырёх источников, свой набор фильтров на источник, одна позиция на монету."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.multibot import DEFAULT_FILTERS, FILTERS, SOURCES, MultiBot, load_filters  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_archive import BOOKS  # noqa: E402
from polyagent.market.paper_scalp import ScalpParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
UP, DOWN = ("Снят лой", 1, 7.5), ("Снят хай", -1, 8.0)
NONE = {s: [] for s in SOURCES}


def hourly(closes, spread=0.2, now=T0):
    n, out, prev = len(closes), [], closes[0]
    for i, c in enumerate(closes):
        out.append(Bar(now - (n - i) * H, prev, max(prev, c) + spread, min(prev, c) - spread, c, 1.0, 1e6))
        prev = c
    out.append(Bar(now, prev, prev, prev, prev, 1.0, 0.0))
    return out


FLAT = hourly([110.0] * 30)
FLUSH = hourly([106.0] * 29 + [101.6])                         # к лою одним часом: не прижата
PRESSED_LOW = hourly([106.0] * 18 + [103.0] * 6 + [101.6] * 6)
PRESSED_HIGH = hourly([112.0] * 18 + [116.0] * 6 + [118.4] * 6)
FALL = hourly([118.0] * 6 + [118.0 - 16.0 * i / 23 for i in range(24)])   # сутки −13.5%
RISE = hourly([103.0] * 6 + [103.0 + 15.5 * i / 23 for i in range(24)])   # сутки +15%
UP6 = hourly([100.0] * 26 + [100.0, 101.0, 103.0, 106.0])      # +6% за 4 часа


class Base(unittest.TestCase):
    def setUp(self):
        self.skips, self.cards, self.logs = [], [], []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: json.dumps(kw.get("extra") or {}),
                                       cards=lambda sym, exclude="": [c for c in self.cards if c[0] != exclude])
        self.db = sqlite3.connect(":memory:")

    def bot(self, filters=None, db=None, **kw):
        return MultiBot(db or self.db, NONE if filters is None else {**NONE, **filters}, {"source": "тест"},
                        scalp_p=ScalpParams(setups={"Ложный пробой вниз": 1, "Ложный пробой вверх": -1}), c=Costs(), log=self.logs.append, journal=self.journal, **kw)

    def st(self, sym, price, bars=FLAT, turnover=5e6, r=R):
        return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=turnover), range=r, range_ts=T0, bars=bars)


class Filters(Base):
    def check(self, key, side, price, bars=FLAT, stop_dist=0.02, atr=2.0, turnover=5e6, name="Снят лой"):
        b = self.bot({"range": [key]})
        return b.blocked("range", "AUSDT", name, side, price, T0, stop_dist, atr, turnover, bars)

    def test_each_filter_uses_the_research_definition(self):
        self.assertEqual(self.check("pl", 1, 101.5, PRESSED_LOW), "pl")
        self.assertIsNone(self.check("pl", 1, 101.5, FLUSH))
        self.assertIsNone(self.check("pl", -1, 101.5, PRESSED_LOW))               # только лонги
        self.assertEqual(self.check("ps", -1, 118.5, PRESSED_HIGH), "ps")
        self.assertIsNone(self.check("ps", 1, 118.5, PRESSED_HIGH))
        self.assertEqual(self.check("runl", 1, 102.0, FALL), "runl")
        self.assertIsNone(self.check("runl", -1, 102.0, FALL))
        self.assertEqual(self.check("runs", -1, 118.5, RISE), "runs")
        self.assertEqual(self.check("thin", 1, 110.0, turnover=1.5e6), "thin")
        self.assertIsNone(self.check("thin", 1, 110.0, turnover=2.5e6))
        self.assertIsNone(self.check("thin", 1, 110.0, turnover=0.0))              # оборот неизвестен — не фильтруем
        self.assertEqual(self.check("wild", 1, 100.0, atr=4.6), "wild")
        self.assertIsNone(self.check("wild", 1, 100.0, atr=4.4))
        self.assertEqual(self.check("wide35", 1, 110.0, stop_dist=0.035), "wide35")
        self.assertIsNone(self.check("wide35", 1, 110.0, stop_dist=0.0349))
        self.assertEqual(self.check("chase", 1, 106.0, UP6), "chase")
        self.assertIsNone(self.check("chase", -1, 106.0, UP6))                     # шорт против хода — не «вдогонку»
        self.assertEqual(self.check("nocard", 1, 110.0), "nocard")                 # карточек нет
        self.assertIsNone(self.check("nocard", -1, 110.0))
        self.cards = [UP, DOWN]
        self.assertEqual(self.check("nocard", 1, 110.0, name="Снят лой"), "nocard")   # карточка самого входа не считается
        self.assertIsNone(self.check("nocard", 1, 110.0, name="Ложный пробой вниз"))
        self.assertEqual(self.check("conf", 1, 110.0), "conf")
        self.assertEqual(self.check("conf", -1, 110.0, name="Снят хай"), "conf")     # для шорта встречная — «Снят лой»
        self.cards = [DOWN]
        self.assertIsNone(self.check("conf", -1, 110.0, name="Ложный пробой вверх"))  # карточка в ту же сторону — не конфликт
        self.assertIsNone(self.check("conf", 1, 110.0, name="Снят хай"))             # карточка самого входа не считается
        self.assertEqual(set(FILTERS), {"pl", "ps", "runl", "runs", "thin", "wild", "conf", "chase", "nocard", "wide35"})

    def test_sets_are_per_source(self):
        b = self.bot({"range": ["wide35"], "setups": []})
        self.assertEqual(b.blocked("range", "AUSDT", "", 1, 110.0, T0, 0.05, 2.0, 5e6, FLAT), "wide35")
        self.assertIsNone(b.blocked("setups", "AUSDT", "", 1, 110.0, T0, 0.05, 2.0, 5e6, FLAT))

    def test_load_filters(self):
        sets, meta = load_filters(Path(tempfile.gettempdir()) / "нет_такого_файла.json")
        self.assertEqual((sets, meta["source"]), ({k: list(v) for k, v in DEFAULT_FILTERS.items()}, "по умолчанию"))
        p = Path(tempfile.mkdtemp()) / "f.json"
        p.write_text(json.dumps({"built": "2026-11-18 10:00", "days": "11.11–18.11", "filters": {"range": ["pl", "нет такого"], "scalp": ["thin"]}}), encoding="utf-8")
        sets, meta = load_filters(p)
        self.assertEqual((sets, meta["source"], meta["days"]), ({"range": ["pl"], "setups": [], "scalp": ["thin"], "rscalp": []}, "файл", "11.11–18.11"))
        p.write_text("не json", encoding="utf-8")
        self.assertEqual(load_filters(p)[1]["source"], "по умолчанию")


class Sources(Base):
    def test_range_signal_is_the_zone_entry_with_corridor_levels(self):
        b = self.bot()
        self.assertIsNone(b.on_range(self.st("AUSDT", 110.0), T0))
        pos = b.on_range(self.st("AUSDT", 101.5), T0 + 5, atr=lambda: 2.0)
        self.assertEqual((pos.side, pos.setup, pos.stop, pos.tp, pos.notional), (1, "ренж: край коридора", 98.0, 110.0, 100.0))   # стоп 10% высоты за краем, цель — середина
        self.assertEqual(pos.deadline, T0 + 5 + 48 * H)
        self.assertIsNone(b.on_range(self.st("AUSDT", 101.6), T0 + 10))             # стоит в зоне — не новый сигнал
        short = b.on_range(self.st("BUSDT", 110.0), T0) or b.on_range(self.st("BUSDT", 118.5), T0 + 5)
        self.assertEqual((short.side, short.stop, short.tp), (-1, 122.0, 110.0))
        self.assertIsNone(b.on_range(self.st("CUSDT", 101.5, r=None), T0))          # коридора нет

    def test_setup_signal_has_structure_stop_atr_target_and_profit_lock(self):
        b = self.bot()
        self.assertIsNone(b.on_setup("AUSDT", "Снят хай", -1, 6.5, 110.0, T0, atr=2.0, bars=FLAT))    # балл ниже порога
        pos = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)
        self.assertEqual((pos.setup, pos.side, round(pos.tp, 3), pos.notional, pos.deadline), ("сетап: Снят хай", -1, round(pos.entry - 3.0, 3), 100.0, T0 + 48 * H))
        self.assertTrue(2.0 <= pos.stop - pos.entry <= 8.0)                         # 1–4 ATR
        b.on_tick("AUSDT", 107.5, 0.0, T0 + 600)                                    # ход в плюс 2.4 — больше 1 ATR: замок включён
        self.assertIn("AUSDT", b.positions)
        b.on_tick("AUSDT", 109.5, 0.0, T0 + 1200)                                   # отдала больше 70% хода — замок прибыли
        self.assertEqual((b.positions, b.trades[-1].reason, b.trades[-1].setup), ({}, "lock", "сетап: Снят хай"))

    def test_scalp_and_range_scalp_signals_use_scalp_levels(self):
        b = self.bot()
        self.assertIsNone(b.on_card("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, turnover=5e6, bars=FLAT))             # карточка не из списка скальпа
        self.assertIsNone(b.on_card("AUSDT", "Ложный пробой вниз", -1, 8.0, 110.0, T0, atr=2.0, turnover=5e6, bars=FLAT))   # стрелка не та
        self.assertIsNone(b.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.0, T0, atr=0.5, turnover=5e6, bars=FLAT))    # слишком тихая монета
        pos = b.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT)
        sl, tp = (pos.entry - pos.stop) / pos.entry, pos.tp / pos.entry - 1
        self.assertEqual((pos.setup, round(sl, 4), round(tp, 4), round(pos.risk, 2), pos.deadline), ("скальп: Ложный пробой вниз", 0.04, 0.03, 3.0, T0 + 24 * H))
        e = b.on_edge("BUSDT", "снят хай у верха коридора", -1, 118.5, T0, atr=2.0, turnover=5e6, bars=FLAT)
        self.assertEqual((e.setup, e.side), ("ренж-скальп: снят хай у верха коридора", -1))
        b.on_tick("AUSDT", 103.2, 0.0, T0 + 600)                                    # цель скальпа
        self.assertEqual((b.trades[-1].reason, b.trades[-1].exit), ("tp", pos.tp))

    def test_one_position_per_coin_across_sources_and_scalp_cooldown(self):
        b = self.bot()
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)
        self.assertIsNone(b.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 110.0, T0 + 60, atr=2.0, turnover=5e6, bars=FLAT))   # монета занята сделкой от сетапа
        b.on_range(self.st("AUSDT", 110.0), T0 + 60)
        self.assertIsNone(b.on_range(self.st("AUSDT", 118.5), T0 + 65))
        self.assertEqual((len(b.positions), b.stats["busy"], b.fstats["scalp"]["занята"], b.fstats["range"]["занята"]), (1, 2, 1, 1))
        b.on_tick("AUSDT", 130.0, 0.0, T0 + 120)                                    # стоп
        self.assertEqual(b.trades[-1].reason, "stop")
        self.assertIsNone(b.on_card("AUSDT", "Ложный пробой вниз", 1, 6.0, 130.0, T0 + 600, atr=2.5, turnover=5e6, bars=FLAT))   # скальп: пауза 30 минут после выхода
        self.assertEqual(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 130.0, T0 + 600, atr=2.5, bars=FLAT).side, -1)              # сетап — без паузы

    def test_filtered_signal_is_journaled_once_per_half_hour(self):
        b = self.bot({"range": ["pl"]})
        for i, px in enumerate((110.0, 101.5, 110.0, 101.5)):
            b.on_range(self.st("AUSDT", px, PRESSED_LOW), T0 + 5 * i)
        self.assertEqual((b.positions, b.fstats["range"]["pl"], len(self.skips)), ({}, 2, 1))
        a, kw = self.skips[0]
        self.assertEqual((a[0], a[1], a[2], a[5], a[6]), ("multi", "AUSDT", 1, "pl", "ренж: край коридора"))
        self.assertEqual((kw["extra"]["src"], kw["extra"]["stop_dist"] > 0.03), ("range", True))
        self.assertTrue(any("пропуск: прижатый лонг" in x for x in self.logs))
        free = self.bot(db=sqlite3.connect(":memory:"))                             # тот же сигнал без фильтра берётся
        free.on_range(self.st("AUSDT", 110.0, PRESSED_LOW), T0)
        self.assertEqual(free.on_range(self.st("AUSDT", 101.5, PRESSED_LOW), T0 + 5).side, 1)

    def test_signal_with_price_beyond_the_stop_is_not_a_trade(self):
        b = self.bot()
        b.on_range(self.st("AUSDT", 110.0), T0)
        self.assertIsNone(b.on_range(self.st("AUSDT", 97.0), T0 + 5))               # цена уже ниже стопа 98 — не входим
        self.assertEqual(b.positions, {})


class EqualRisk(Base):
    """21.11.2026: в стоп каждой сделки мульти-бота заложен один и тот же риск."""

    def test_every_source_risks_the_same_amount(self):
        b = self.bot(risk_usd=3.0, max_notional=500.0)
        b.on_range(self.st("AUSDT", 110.0), T0)
        r = b.on_range(self.st("AUSDT", 101.5), T0 + 5, atr=lambda: 2.0)
        s = b.on_setup("BUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)
        c = b.on_card("CUSDT", "Ложный пробой вниз", 1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT)
        e = b.on_edge("DUSDT", "снят хай у верха коридора", -1, 118.5, T0, atr=2.0, turnover=5e6, bars=FLAT)
        for pos in (r, s, c, e):
            dist = abs(pos.entry - pos.stop) / pos.entry
            self.assertAlmostEqual(pos.risk, 3.0, places=6)
            self.assertAlmostEqual(pos.notional, 3.0 / dist, places=6)              # сумма позиции = риск / расстояние до стопа
        self.assertNotAlmostEqual(r.notional, s.notional, places=2)                 # суммы разные, риск один
        b.on_tick("AUSDT", 97.99, 0.0, T0 + 600)                                    # стоп ренж-сделки: убыток около заложенного риска
        self.assertTrue(-3.6 < b.trades[-1].pnl < -3.0)
        self.assertEqual((b.summary({})["risk_usd"], b.summary({})["max_notional"]), (3.0, 500.0))

    def test_short_stop_is_capped_by_max_notional(self):
        b = self.bot(risk_usd=3.0, max_notional=500.0)
        tight = Range(lo=100.0, hi=100.5, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
        b.range_p = __import__("dataclasses").replace(b.range_p, min_width=0.0)
        b.on_range(self.st("AUSDT", 100.25, r=tight), T0)
        pos = b.on_range(self.st("AUSDT", 100.05, r=tight), T0 + 5)
        self.assertEqual(pos.notional, 500.0)                                       # коридор 0.5%: стоп около 0.15% — позиция упирается в потолок
        self.assertTrue(0 < pos.risk < 3.0)
        s = b.on_setup("BUSDT", "Снят хай", -1, 8.0, 100.0, T0, atr=0.05, bars=hourly([100.0] * 30, spread=0.02))   # ATR 0.05%: стоп 0.05–0.2%
        self.assertEqual(s.notional, 500.0)
        self.assertTrue(0 < s.risk < 3.0)

    def test_zero_keeps_source_sizes(self):
        b = self.bot()
        b.on_range(self.st("AUSDT", 110.0), T0)
        r = b.on_range(self.st("AUSDT", 101.5), T0 + 5)
        s = b.on_setup("BUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)
        c = b.on_card("CUSDT", "Ложный пробой вниз", 1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT)
        self.assertEqual((r.notional, s.notional, round(c.risk, 2), b.risk_usd), (100.0, 100.0, 3.0, 0.0))

    def test_config_default(self):
        self.assertEqual((config.PAPER_MULTI_RISK_USD, config.PAPER_MULTI_MAX_NOTIONAL), (3.0, 500.0))


class Book(Base):
    def test_summary_by_source_and_restart(self):
        b = self.bot({"range": ["pl", "nocard"], "scalp": ["thin"]})
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)
        b.on_card("BUSDT", "Ложный пробой вверх", -1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT)
        b.on_tick("BUSDT", 96.9, 0.0, T0 + 600)                                     # цель
        s = b.summary({"AUSDT": 109.0})
        self.assertEqual((s["by_source"]["scalp"]["n"], s["by_source"]["scalp"]["wins"], s["by_source"]["setups"]["open"], s["by_source"]["range"]["n"]), (1, 1, 1, 0))
        self.assertEqual((s["filters"]["range"], s["filters"]["scalp"], s["filters"]["setups"], s["filters_meta"]["source"]), (["nocard", "pl"], ["thin"], [], "тест"))
        self.assertEqual((s["stats"]["n"], len(s["open"]), s["fstats"]["scalp"]["взято"]), (1, 1, 1))
        again = self.bot()                                                          # перезапуск: позиции и сделки — из базы
        self.assertEqual((list(again.positions), len(again.trades), again.positions["AUSDT"].setup), (["AUSDT"], 1, "сетап: Снят хай"))
        self.assertEqual(MultiBot.source_of("ренж-скальп: снят лой у низа коридора"), "rscalp")
        self.assertEqual((again.since, s["since"]), (b.since, b.since))            # начало учёта книги помнится между запусками
        self.db.execute("INSERT OR REPLACE INTO paper_meta VALUES ('reset_ts', ?)", (str(b.since + 500),))
        self.assertEqual(self.bot().since, b.since + 500)                           # общий сброс книг позже — учёт с него

    def test_registered_for_archive_config_and_scanner(self):
        self.assertIn(("multi", "Мульти-бот", "paper_multi_trades", "paper_multi_positions"), BOOKS)
        self.assertTrue(config.PAPER_MULTI)
        sc = Scanner.__new__(Scanner)                                               # по умолчанию книги нет; ошибка мульти-бота не роняет сканер
        sc.log = self.logs.append
        self.assertIsNone(sc.paper_multi)
        self.assertIsNone(sc._multi(lambda: 1 / 0))
        self.assertTrue(any("мульти-бот: ZeroDivisionError" in x for x in self.logs))
        sc.paper_multi = self.bot()
        self.assertEqual(sc.trades_list("multi"), []) if hasattr(sc, "lock") else None


if __name__ == "__main__":
    unittest.main()
