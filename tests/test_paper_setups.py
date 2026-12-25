"""Бумажный бот по сетапам: вход по карточке, стоп/цель/время, лимиты, фандинг, своя статистика, персист."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.paper import HOUR, Costs  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402

T0 = 1_800_000_000.0
QUIET = lambda *a, **k: None  # noqa: E731


def book(**kw):
    kw.setdefault("stop_mode", "atr")   # старые тесты считают стоп в ATR/процентах; структурный стоп проверяется отдельно
    p = SetupParams(**kw)
    return PaperSetups(sqlite3.connect(":memory:"), p, Costs(taker=0.001, maker=0.0002, slip=0.0005), notional=100.0, log=QUIET)


class Entries(unittest.TestCase):
    def test_short_on_bearish_card(self):
        b = book()
        pos = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0)
        self.assertEqual(pos.side, -1)
        self.assertAlmostEqual(pos.entry, 99.95)                      # продали чуть дешевле (проскальзывание)
        self.assertAlmostEqual(pos.stop, 99.95 * 1.05)
        self.assertEqual(pos.tp, 0.0)                                  # без цели
        self.assertEqual(pos.deadline, T0 + 48 * HOUR)                     # горизонт по умолчанию двое суток
        self.assertEqual((pos.setup, pos.score), ("Снят хай", 8.0))

    def test_atr_stop(self):
        b = book(stop_atr=2.0)
        pos = b.on_setup("AUSDT", "Снят хай", 1, 8.0, 100.0, T0, atr=1.5)      # лонг, 1R = 2 × 1.5 = 3.0
        self.assertAlmostEqual(pos.stop, pos.entry - 3.0)
        pos2 = b.on_setup("BUSDT", "Снят хай", -1, 8.0, 100.0, T0)             # ATR неизвестен → процентный стоп
        self.assertAlmostEqual(pos2.stop, pos2.entry * 1.05)

    def test_rejects(self):
        b = book(max_positions=2, reverse=False)
        self.assertIsNone(b.on_setup("AUSDT", "x", 0, 9.0, 100.0, T0))          # без уклона
        self.assertIsNone(b.on_setup("AUSDT", "x", 1, 6.5, 100.0, T0))          # ниже порога
        self.assertIsNotNone(b.on_setup("AUSDT", "x", 1, 7.0, 100.0, T0))
        self.assertIsNone(b.on_setup("AUSDT", "y", -1, 9.0, 100.0, T0))         # уже в позиции, переворот выключен
        self.assertIsNotNone(b.on_setup("BUSDT", "x", 1, 7.0, 100.0, T0))
        self.assertIsNone(b.on_setup("CUSDT", "x", 1, 7.0, 100.0, T0))          # лимит позиций
        self.assertEqual(len(b.positions), 2)


class Exits(unittest.TestCase):
    def test_stop_by_market(self):
        b = book()
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0)
        b.on_tick("AUSDT", 103.0, 0.0, T0 + HOUR)                          # шорт, цена выше: ещё не стоп
        self.assertIn("AUSDT", b.positions)
        b.on_tick("AUSDT", 106.0, 0.0, T0 + 2 * HOUR)                      # проскочили стоп — закрываемся по цене
        self.assertNotIn("AUSDT", b.positions)
        t = b.trades[-1]
        self.assertEqual(t.reason, "stop")
        self.assertLess(t.pnl, -6.0)                                       # ~−6% и комиссии
        self.assertEqual(t.setup, "Снят хай")

    def test_time_exit(self):
        b = book(hold_h=24)
        b.on_setup("AUSDT", "Лонги перегружены", -1, 7.5, 100.0, T0)
        b.on_tick("AUSDT", 98.0, 0.0, T0 + 23 * HOUR)
        self.assertIn("AUSDT", b.positions)
        b.on_tick("AUSDT", 98.0, 0.0, T0 + 24 * HOUR)
        t = b.trades[-1]
        self.assertEqual(t.reason, "time")
        self.assertGreater(t.pnl, 1.5)                                     # ~+2% минус комиссии и проскальзывание

    def test_tp_limit(self):
        b = book(tp=0.03)
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0)
        b.on_tick("AUSDT", pos.tp + 0.5, 0.0, T0 + HOUR)
        t = b.trades[-1]
        self.assertEqual(t.reason, "tp")
        self.assertAlmostEqual(t.exit, pos.tp)                             # исполнение по лимиту
        self.assertAlmostEqual(t.fees, 100 * 0.001 + 100 * 0.0002)        # вход тейкер, выход мейкер

    def test_funding_charged_to_long(self):
        b = book()
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0)
        b.on_tick("AUSDT", 100.0, 0.001, T0 + 9 * HOUR)                   # одна выплата 0.1% на $100
        self.assertAlmostEqual(b.positions["AUSDT"].funding, 0.1)


class Stats(unittest.TestCase):
    def test_summary_by_setup_and_persistence(self):
        db = sqlite3.connect(":memory:")
        b = PaperSetups(db, SetupParams(hold_h=24), Costs(), log=QUIET)
        b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0)
        b.on_setup("BUSDT", "Снят хай", -1, 9.0, 10.0, T0)
        b.on_setup("CUSDT", "Сжатие у уровня", 1, 7.0, 1.0, T0)
        b.on_tick("AUSDT", 95.0, 0.0, T0 + 24 * HOUR)                     # шорт в плюс по времени
        b.on_tick("BUSDT", 11.0, 0.0, T0 + 2 * HOUR)                       # стоп
        s = b.summary({"CUSDT": 1.02})
        self.assertEqual(len(s["open"]), 1)
        self.assertEqual(s["open"][0]["setup"], "Сжатие у уровня")
        self.assertEqual(s["stats"]["n"], 2)
        self.assertEqual(s["by_setup"]["Снят хай"]["n"], 2)
        self.assertEqual(s["by_setup"]["Снят хай"]["win_rate"], 0.5)
        self.assertGreater(s["unrealized"], 0)
        b2 = PaperSetups(db, SetupParams(hold_h=24), Costs(), log=QUIET)   # рестарт: всё на месте
        self.assertEqual(set(b2.positions), {"CUSDT"})
        self.assertEqual([t.symbol for t in b2.trades], ["AUSDT", "BUSDT"])
        self.assertEqual(b2.trades[0].setup, "Снят хай")


if __name__ == "__main__":
    unittest.main()


class FakeBar:
    def __init__(self, h, l):
        self.h, self.l = h, l


class Reversal(unittest.TestCase):
    def test_opposite_card_closes_and_flips(self):
        b = book()
        b.on_setup("AUSDT", "Снят хай", 1, 8.0, 100.0, T0, atr=1.0)
        pos = b.on_setup("AUSDT", "Ложный пробой вверх", -1, 9.0, 101.0, T0 + 3 * HOUR, atr=1.0)
        self.assertEqual(pos.side, -1)                                     # перевернулись в шорт
        self.assertEqual((pos.setup, pos.score), ("Ложный пробой вверх", 9.0))
        t = b.trades[-1]
        self.assertEqual(t.reason, "reverse")
        self.assertGreater(t.pnl, 0)                                       # лонг закрыт по 101 в плюс
        self.assertEqual(len(b.positions), 1)

    def test_same_direction_ignored(self):
        b = book()
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        self.assertIsNone(b.on_setup("AUSDT", "y", 1, 9.0, 102.0, T0 + HOUR, atr=1.0))
        self.assertEqual(len(b.trades), 0)

    def test_reverse_disabled(self):
        b = book(reverse=False)
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        self.assertIsNone(b.on_setup("AUSDT", "y", -1, 9.0, 100.0, T0 + HOUR, atr=1.0))
        self.assertEqual(b.positions["AUSDT"].side, 1)

    def test_second_flip_within_cooldown_only_closes(self):
        b = book(flip_cooldown_h=2.0)
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        self.assertEqual(b.on_setup("AUSDT", "y", -1, 8.0, 100.0, T0 + HOUR, atr=1.0).side, -1)   # переворот
        self.assertIsNone(b.on_setup("AUSDT", "z", 1, 8.0, 100.0, T0 + 2 * HOUR, atr=1.0))        # через час — только закрытие
        self.assertNotIn("AUSDT", b.positions)
        self.assertEqual([t.reason for t in b.trades], ["reverse", "reverse"])
        self.assertIsNone(b.on_setup("AUSDT", "z", 1, 8.0, 100.0, T0 + 2 * HOUR + 60, atr=1.0))   # монета дёргается — входов нет 2 ч
        self.assertIsNone(b.on_setup("AUSDT", "w", -1, 8.0, 100.0, T0 + 3 * HOUR, atr=1.0))       # ни в какую сторону
        pos = b.on_setup("AUSDT", "z", 1, 8.0, 100.0, T0 + 4 * HOUR + 60, atr=1.0)                # кулдаун прошёл — обычный вход
        self.assertEqual(pos.side, 1)
        self.assertEqual(b.on_setup("AUSDT", "y", -1, 8.0, 100.0, T0 + 6 * HOUR + 120, atr=1.0).side, -1)   # и переворот снова можно

    def test_flip_time_persists(self):
        db = sqlite3.connect(":memory:")
        b = PaperSetups(db, SetupParams(stop_mode="atr"), Costs(), log=QUIET)
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        b.on_setup("AUSDT", "y", -1, 8.0, 100.0, T0 + HOUR, atr=1.0)
        b2 = PaperSetups(db, SetupParams(stop_mode="atr"), Costs(), log=QUIET)                      # «рестарт»
        self.assertEqual(b2.flip_ts["AUSDT"], T0 + HOUR)
        self.assertIsNone(b2.on_setup("AUSDT", "z", 1, 8.0, 100.0, T0 + 2 * HOUR, atr=1.0))        # кулдаун пережил рестарт


class StructuralStop(unittest.TestCase):
    def bars(self):
        bars = [FakeBar(100 + i * 0.1, 99 + i * 0.1) for i in range(30)]
        bars[-3] = FakeBar(110.0, 104.0)                                   # закол хая
        return bars

    def test_short_stop_behind_high(self):
        b = book(stop_mode="structure")
        pos = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 105.0, T0, atr=2.0, bars=self.bars())
        self.assertAlmostEqual(pos.stop, 110.0 * 1.003)                    # за хай с запасом 0.3%

    def test_long_stop_behind_low(self):
        b = book(stop_mode="structure")
        pos = b.on_setup("AUSDT", "Снят лой", 1, 8.0, 105.0, T0, atr=2.0, bars=self.bars())
        self.assertAlmostEqual(pos.stop, 99.5 * 0.997)                     # за лой последних 24 ч (окно 25 баров из 30)

    def test_clamped_to_atr_bounds(self):
        b = book(stop_mode="structure", stop_min_atr=1.0, stop_max_atr=4.0)
        far = [FakeBar(106.0, 50.0)] * 5                                   # лой слишком далеко → не дальше 4 ATR
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 105.0, T0, atr=2.0, bars=far)
        self.assertAlmostEqual(pos.stop, pos.entry - 8.0)
        near = [FakeBar(105.2, 104.9)] * 5                                 # лой вплотную → не ближе 1 ATR
        pos2 = b.on_setup("BUSDT", "x", 1, 8.0, 105.0, T0, atr=2.0, bars=near)
        self.assertAlmostEqual(pos2.stop, pos2.entry - 2.0)

    def test_fallbacks(self):
        b = book(stop_mode="structure")
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 105.0, T0, atr=2.0, bars=None)                      # баров нет → 2 ATR
        self.assertAlmostEqual(pos.stop, pos.entry - 4.0)
        above = [FakeBar(104.0, 103.0)] * 5                                                        # вошли выше всех хаёв → шорту структуры нет → ATR
        pos2 = b.on_setup("BUSDT", "x", -1, 8.0, 105.0, T0, atr=2.0, bars=above)
        self.assertAlmostEqual(pos2.stop, pos2.entry + 4.0)


class ResetByToken(unittest.TestCase):
    def test_new_token_wipes_once(self):
        db = sqlite3.connect(":memory:")
        b = PaperSetups(db, SetupParams(stop_mode="atr"), Costs(), log=QUIET)
        b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        b.on_setup("AUSDT", "y", -1, 8.0, 101.0, T0 + 3 * HOUR, atr=1.0)          # сделка и переворот
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_setup_trades").fetchone()[0], 1)
        logs = []
        b2 = PaperSetups(db, SetupParams(stop_mode="atr"), Costs(), log=logs.append, reset="2026-11-08")
        self.assertEqual((len(b2.positions), len(b2.trades), b2.flip_ts), (0, 0, {}))
        self.assertTrue(any("очищена" in m for m in logs))
        b2.on_setup("BUSDT", "x", 1, 8.0, 100.0, T0 + 5 * HOUR, atr=1.0)
        b3 = PaperSetups(db, SetupParams(stop_mode="atr"), Costs(), log=QUIET, reset="2026-11-08")   # та же метка — ничего не трогаем
        self.assertEqual(list(b3.positions), ["BUSDT"])
