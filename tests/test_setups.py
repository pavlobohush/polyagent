"""Факторы и сетапы на синтетических данных."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.setups import Inputs, compute_factors, find_setups  # noqa: E402

HOUR = 3600


def flat(n, price=100.0, wick=0.004, turnover=1_000_000.0):
    return [Bar(i * HOUR, price, price * (1 + wick), price * (1 - wick), price, 1.0, turnover) for i in range(n)]


def keys(factors):
    return {f.key for f in factors}


class Levels(unittest.TestCase):
    def test_sweep_high_then_return(self):
        bars = flat(360)
        bars[200] = Bar(200 * HOUR, 100, 110, 100, 101, 1, 1e6)          # старый хай 110
        bars[-3] = Bar(357 * HOUR, 100, 112, 100, 108, 1, 1e6)           # прокол выше 110
        bars[-1] = Bar(359 * HOUR, 108, 108, 107, 107, 1, 1e6)           # вернулись под хай
        f = compute_factors(Inputs(bars))
        self.assertIn("sweep_high", keys(f))
        self.assertIn("14д", next(x.text for x in f if x.key == "sweep_high"))

    def test_breakout_and_at_high(self):
        bars = flat(360)
        bars[300] = Bar(300 * HOUR, 100, 105, 100, 101, 1, 1e6)
        bars[-1] = Bar(359 * HOUR, 104, 104.5, 104, 104.5, 1, 1e6)
        self.assertIn("at_high", keys(compute_factors(Inputs(bars))))
        bars[-1] = Bar(359 * HOUR, 106, 106, 106, 106, 1, 1e6)
        self.assertIn("breakout_up", keys(compute_factors(Inputs(bars))))

    def test_flat_has_no_level_factors(self):
        f = compute_factors(Inputs(flat(360)))
        self.assertFalse({"sweep_high", "sweep_low", "breakout_up", "breakout_down"} & keys(f))


class Squeeze(unittest.TestCase):
    def test_compression_with_volume(self):
        bars = []
        for i in range(360):
            wide = i < 330                                      # 6 дней широкий ход, последние сутки узкий
            amp = 0.05 if wide else 0.008
            p = 100 * (1 + amp * (1 if (i // 6) % 2 else -1))
            bars.append(Bar(i * HOUR, p, p * (1 + amp / 2), p * (1 - amp / 2), p, 1, 1e6))
        f = compute_factors(Inputs(bars))
        self.assertIn("compression", keys(f))
        self.assertIn("traded", keys(f))


class Positioning(unittest.TestCase):
    def test_shorts_building(self):
        bars = flat(360)
        for i in range(356, 360):                              # цена падает 2% за последние 4 часа
            bars[i] = Bar(i * HOUR, 100, 100, 98, 98, 1, 1e6)
        oi = [(i * HOUR, 1000.0 + (50 if i >= 356 else 0)) for i in range(312, 360)]
        f = compute_factors(Inputs(bars, oi_hist=oi, funding=0.0005, buy_ratio=0.75))
        self.assertTrue({"shorts_building", "funding_high", "ls_long_crowded", "oi_high"} <= keys(f))

    def test_delta_factor(self):
        f = compute_factors(Inputs(flat(360), delta=(200_000.0, 50_000.0, 120.0)))
        d = next(x for x in f if x.key == "delta")
        self.assertEqual(d.bias, 1)
        self.assertIn("покупки", d.text)

    def test_delta_thin_tape_ignored(self):
        # обычный оборот $1M/час → за 10 минут $167k; лента наторговала $80k — мелочь, дельта не считается
        f = compute_factors(Inputs(flat(360), delta=(60_000.0, 20_000.0, 600.0)))
        self.assertNotIn("delta", keys(f))


class Setups(unittest.TestCase):
    def test_sweep_with_shorts_is_named_setup(self):
        bars = flat(360)
        bars[200] = Bar(200 * HOUR, 100, 110, 100, 101, 1, 1e6)
        bars[-3] = Bar(357 * HOUR, 100, 112, 100, 108, 1, 1e6)
        bars[-1] = Bar(359 * HOUR, 108, 108, 107, 107, 1, 1e6)
        oi = [(i * HOUR, 1000.0 + (60 if i >= 356 else 0)) for i in range(312, 360)]
        bars[355] = Bar(355 * HOUR, 110, 110, 109, 109, 1, 1e6)   # цена за 4ч −1.8% при росте OI → набирают шорт
        f = compute_factors(Inputs(bars, oi_hist=oi))
        self.assertIn("shorts_building", keys(f))
        s = find_setups("X", f, 107.0, 0.0)
        self.assertTrue(s)
        self.assertEqual(s[0].name, "Снят хай")
        self.assertEqual(s[0].bias, -1)                             # после снятия хая — вниз (разворот), набор шортов согласен
        self.assertGreaterEqual(s[0].score, 4)
        self.assertEqual(s[0].factors[0].key, "sweep_high")

    def test_fake_break_of_range(self):
        bars = flat(360)
        bars[-5] = Bar(355 * HOUR, 100, 103, 100, 101, 1, 1e6)   # выше верха коридора 102
        r = Range(90, 102, 200, 4, 4, 0.98, 0.0)
        f = compute_factors(Inputs(bars, rng=r, delta=(50_000.0, 200_000.0, 60.0)))
        s = find_setups("X", f, 100.0, 0.0)
        names = {x.name for x in s}
        self.assertIn("Ложный пробой вверх", names)          # прокол выше 102 — ещё и снятие 2-дневного хая
        fake = next(x for x in s if x.name == "Ложный пробой вверх")
        self.assertEqual((fake.bias, fake.factors[0].key), (-1, "fake_break_up"))

    def test_fake_break_only_in_its_half_of_the_range(self):
        """Ложный пробой низа «в игре», пока цена в нижней половине коридора; ушла за середину — сигнал отыгран (11.11, INJ)."""
        r = Range(90, 110, 200, 4, 4, 0.98, 0.0)
        bars = flat(360, price=100.0)
        bars[-6] = Bar(354 * HOUR, 92, 92, 89, 91, 1, 1e6)                 # прокол ниже 90 и возврат
        bars[-1] = Bar(359 * HOUR, 96, 97, 95, 96, 1, 1e6)                 # нижняя половина (место 0.3)
        self.assertIn("fake_break_down", keys(compute_factors(Inputs(bars, rng=r))))
        bars[-1] = Bar(359 * HOUR, 104, 106, 103, 105, 1, 1e6)             # уже выше середины (место 0.75)
        self.assertNotIn("fake_break_down", keys(compute_factors(Inputs(bars, rng=r))))
        up = flat(360, price=100.0)
        up[-6] = Bar(354 * HOUR, 108, 111, 108, 109, 1, 1e6)               # прокол выше 110 и возврат
        up[-1] = Bar(359 * HOUR, 104, 105, 103, 104, 1, 1e6)               # верхняя половина (место 0.7)
        self.assertIn("fake_break_up", keys(compute_factors(Inputs(up, rng=r))))
        up[-1] = Bar(359 * HOUR, 96, 97, 95, 96, 1, 1e6)                   # провалилась ниже середины
        self.assertNotIn("fake_break_up", keys(compute_factors(Inputs(up, rng=r))))

    def test_inj_case_no_false_breakdown_card_at_the_high(self):
        """INJ 11.11 02:43: прокол низа коридора 8 часов назад, цена у верха снимает 2-дневный хай. Раньше было две карточки —
        «Снят хай ↓» и «Ложный пробой вниз ↑»; теперь только «Снят хай»."""
        r = Range(7.708, 8.497, 156, 4, 5, 0.97, -0.12)
        bars = flat(360, price=8.0, wick=0.003)
        bars[-10] = Bar(350 * HOUR, 7.75, 7.76, 7.66, 7.72, 1, 1e6)        # прокол ниже 7.708 (на 0.6%)
        bars[-30] = Bar(330 * HOUR, 8.2, 8.29, 8.2, 8.25, 1, 1e6)          # 2-дневный хай 8.29
        bars[-1] = Bar(359 * HOUR, 8.25, 8.31, 8.22, 8.27, 1, 1e6)         # прокол хая и возврат под него, место в коридоре 0.71
        f = compute_factors(Inputs(bars, rng=r, delta=(562_000.0, 50_000.0, 600.0)))
        names = {s.name for s in find_setups("INJUSDT", f, 8.27, 0.0, rng=r)}
        self.assertIn("Снят хай", names)
        self.assertNotIn("Ложный пробой вниз", names)

    def test_shorts_after_pump_is_bearish(self):
        bars = flat(360)
        for i in range(200, 360):                                 # разгон +40% за неделю
            bars[i] = Bar(i * HOUR, 140, 140.5, 139.5, 140, 1, 1e6)
        for i in range(356, 360):                                 # и откат на 2% за 4 часа при росте OI
            bars[i] = Bar(i * HOUR, 140, 140, 137, 137, 1, 1e6)
        oi = [(i * HOUR, 1000.0 + (60 if i >= 356 else 0)) for i in range(312, 360)]
        f = compute_factors(Inputs(bars, oi_hist=oi, funding=-0.0015))
        self.assertTrue({"pumped", "shorts_building", "funding_low", "oi_high"} <= keys(f))
        s = find_setups("X", f, 137.0, 0.0)
        names = {x.name: x for x in s}
        self.assertIn("Набор шортов после разгона", names)
        self.assertEqual(names["Набор шортов после разгона"].bias, -1)
        self.assertEqual(next(x for x in f if x.key == "funding_low").bias, -1)

    def test_nothing_on_quiet_coin(self):
        self.assertEqual(find_setups("X", compute_factors(Inputs(flat(360))), 100.0, 0.0), [])

    def test_min_score_filters(self):
        bars = flat(360)
        bars[300] = Bar(300 * HOUR, 100, 105, 100, 101, 1, 1e6)
        bars[-1] = Bar(359 * HOUR, 104, 104.5, 104, 104.5, 1, 1e6)   # только at_high (вес 1)
        self.assertEqual(find_setups("X", compute_factors(Inputs(bars)), 104.5, 0.0), [])


if __name__ == "__main__":
    unittest.main()


class LeanThreshold(unittest.TestCase):
    def test_weak_lean_gives_no_direction(self):
        from polyagent.market.setups import Factor, find_setups
        f = [Factor("sweep_high", "level", "снят хай", 0, 3.0), Factor("funding_low", "position", "фандинг", -1, 1.0),
             Factor("oi_high", "position", "OI", 0, 1.0)]
        s = find_setups("X", f, 100.0, 0.0, min_score=4.0)[0]
        self.assertEqual((s.name, s.bias, s.lean), ("Снят хай", -1, -1.0))      # перевес −1.0 ≥ порога 1.0
        s = find_setups("X", f, 100.0, 0.0, min_score=4.0, lean_min=1.5)[0]
        self.assertEqual((s.bias, s.lean, s.fixed), (-1, -1.5, True))          # структурная карточка: стрелка от уровня (разворот), не от перевеса
        f2 = [Factor("at_low", "level", "у лоя", 0, 1.0), Factor("oi_building", "position", "OI", 0, 1.0),
              Factor("funding_low", "position", "фандинг", -1, 1.0), Factor("volume_spike", "flow", "объём", -1, 1.5),
              Factor("spike", "flow", "всплеск", 0, 1.0)]                       # «Сходятся факторы»: направление — от перевеса
        self.assertEqual(find_setups("X", f2, 100.0, 0.0, min_score=4.0)[0].bias, -1)             # перевес −2.5 ≥ 1.0
        self.assertEqual(find_setups("X", f2, 100.0, 0.0, min_score=4.0, lean_min=3.0)[0].bias, 0)   # при пороге 3.0 — без направления

    def test_level_refs_match_factors(self):
        from polyagent.market.setups import level_refs
        bars = flat(400)
        refs = level_refs(bars)
        self.assertEqual([d for d, _, _ in refs], [14, 7, 2])
        self.assertTrue(all(hi >= lo for _, hi, lo in refs))


class SweepDirection(unittest.TestCase):
    """Правило 08.11: в боковике снятие края и ложный пробой — только разворот; продолжение — только при тренде туда же."""

    def setUp(self):
        from polyagent.market.setups import Factor
        self.F = Factor
        self.rng = Range(90, 110, 200, 4, 4, 0.98, 0.0)

    def test_low_sweep_in_range_is_long_even_with_bearish_factors(self):
        f = [self.F("sweep_low", "level", "снят лой", 0, 3.0), self.F("funding_low", "position", "фандинг", -1, 1.5),
             self.F("ls_long_crowded", "position", "70% в лонге", -1, 1.0), self.F("range_bottom", "range", "низ", 0, 1.0)]
        s = find_setups("X", f, 100.0, 0.0, rng=self.rng)[0]
        self.assertEqual((s.name, s.bias, s.fixed), ("Снят лой", 1, True))
        self.assertAlmostEqual(s.lean, 1.0)                        # факторы против: уверенность минимальная, стрелка всё равно вверх

    def test_low_sweep_without_range_and_trend_is_long(self):
        f = [self.F("sweep_low", "level", "снят лой", 0, 3.0), self.F("funding_low", "position", "фандинг", -1, 1.5)]
        self.assertEqual(find_setups("X", f, 100.0, 0.0)[0].bias, 1)

    def test_low_sweep_in_downtrend_with_bearish_factors_is_short(self):
        f = [self.F("sweep_low", "level", "снят лой", 0, 3.0), self.F("dumped", "level", "слив −30%", 0, 1.0),
             self.F("funding_low", "position", "фандинг", -1, 1.5)]
        s = find_setups("X", f, 100.0, 0.0)[0]
        self.assertEqual((s.bias, s.lean), (-1, -1.5))              # продолжение вниз: тренд вниз и факторы вниз
        self.assertEqual(find_setups("X", f, 100.0, 0.0, rng=self.rng)[0].bias, 1)   # но внутри коридора — всё равно разворот

    def test_high_sweep_after_pump_with_bullish_factors_is_long(self):
        f = [self.F("sweep_high", "level", "снят хай", 0, 3.0), self.F("pumped", "level", "разгон", 0, 1.0),
             self.F("long_liquidation", "position", "вынос лонгов", 1, 1.5)]
        self.assertEqual(find_setups("X", f, 100.0, 0.0)[0].bias, 1)

    def test_high_sweep_in_range_is_short(self):
        f = [self.F("sweep_high", "level", "снят хай", 0, 3.0), self.F("long_liquidation", "position", "вынос лонгов", 1, 1.5),
             self.F("range_top", "range", "верх", 0, 1.0)]
        s = find_setups("X", f, 100.0, 0.0, rng=self.rng)[0]
        self.assertEqual((s.bias, s.lean), (-1, -1.0))

    def test_fake_break_down_in_range_is_long(self):
        f = [self.F("fake_break_down", "range", "ложный пробой низа", 0, 2.0), self.F("funding_low", "position", "фандинг", -1, 1.5),
             self.F("oi_high", "position", "OI", 0, 1.0)]
        s = find_setups("X", f, 100.0, 0.0, rng=self.rng)[0]
        self.assertEqual((s.name, s.bias), ("Ложный пробой вниз", 1))

    def test_dumped_factor_does_not_hide_level_factors(self):
        bars = flat(360)
        for i in range(200, 360):                                  # слив −30% за неделю и стоим у лоя
            bars[i] = Bar(i * HOUR, 70, 70.5, 69.5, 70, 1, 1e6)
        k = keys(compute_factors(Inputs(bars)))
        self.assertIn("dumped", k)
        self.assertIn("at_low", k)
