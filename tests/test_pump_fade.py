"""Пятая бумажная книга (11.11): шорт после разгона обычно тихой монеты на аномальном объёме."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.journal import Journal, pump_shape, shape_stats  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_archive import archive_and_reset  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams, geometry  # noqa: E402
from polyagent.market.pump_fade import PumpFade, PumpParams, is_pump, measure, shape_of  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731


def quiet_bars(n=260, price=1.0, hourly_turnover=40_000.0, now=T0):
    """n закрытых часов тихой монеты (оборот около $1 млн в сутки) + текущая свеча."""
    out = [Bar(now - (n - i) * H, price, price * 1.002, price * 0.998, price, 1.0, hourly_turnover) for i in range(n)]
    return out + [Bar(now, price, price, price, price, 1.0, 0.0)]


def book(**kw):
    p = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.15, notional=100.0, risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0,
                    min_turnover=0.0, hold_h=72.0, cooldown_min=0.0, pressed_long=0.0, pressed_short=0.0, **kw)
    return PaperScalp(sqlite3.connect(":memory:"), p, Costs(), log=QUIET, prefix="paper_pump", title="разгон")


class Measure(unittest.TestCase):
    def test_norm_growth_and_multiple(self):
        b = quiet_bars()
        m = measure(b, 1.12, 9_600_000.0, T0 + 600, PumpParams())
        self.assertAlmostEqual(m["base"], 40_000.0 * 24)                # $960 тыс в сутки
        self.assertAlmostEqual(m["r24"], 0.12)
        self.assertAlmostEqual(m["mult"], 10.0)
        self.assertTrue(is_pump(m, PumpParams()))
        self.assertFalse(is_pump(measure(b, 1.09, 9_600_000.0, T0 + 600, PumpParams()), PumpParams()))    # рост меньше 10%
        self.assertFalse(is_pump(measure(b, 1.12, 5_000_000.0, T0 + 600, PumpParams()), PumpParams()))    # оборот всего ×5

    def test_only_normally_quiet_coins(self):
        liquid = quiet_bars(hourly_turnover=200_000.0)                  # норма $4.8 млн в сутки
        self.assertFalse(is_pump(measure(liquid, 1.30, 100e6, T0 + 600, PumpParams()), PumpParams()))
        dead = quiet_bars(hourly_turnover=2_000.0)                      # норма $48 тыс
        self.assertFalse(is_pump(measure(dead, 1.30, 5e6, T0 + 600, PumpParams()), PumpParams()))

    def test_the_last_day_is_not_part_of_the_norm(self):
        b = quiet_bars()
        for k in range(-25, -1):                                        # последние сутки — оборот уже раздут
            b[k] = Bar(b[k].ts, 1.0, 1.002, 0.998, 1.0, 1.0, 400_000.0)
        self.assertAlmostEqual(measure(b, 1.12, 9_600_000.0, T0 + 600, PumpParams())["base"], 40_000.0 * 24)

    def test_cannot_be_judged(self):
        self.assertIsNone(measure(quiet_bars(n=150), 1.2, 1e7, T0 + 600, PumpParams()))             # меньше 8 суток истории
        self.assertIsNone(measure(quiet_bars(), 1.2, 1e7, T0 + 5 * H, PumpParams()))                # свечи не обновлялись 5 часов
        self.assertIsNone(measure([SimpleNamespace(h=1, l=1, c=1)] * 300, 1.2, 1e7, T0, PumpParams()))
        self.assertIsNone(measure([], 1.2, 1e7, T0, PumpParams()))


class Detector(unittest.TestCase):
    def test_signal_once_at_the_start_of_a_pump(self):
        d, b = PumpFade(), quiet_bars()
        self.assertIsNone(d.on_tick("AUSDT", b, 1.00, 1e6, T0 + 10))                 # тихо
        self.assertIsNone(d.on_tick("AUSDT", b, 1.12, 5e6, T0 + 20))                 # растёт, но оборот ещё ×5
        sig = d.on_tick("AUSDT", b, 1.13, 9.7e6, T0 + 30)                            # условие выполнилось
        self.assertAlmostEqual(sig["r24"], 0.13)
        self.assertGreater(sig["mult"], 10)
        self.assertIsNone(d.on_tick("AUSDT", b, 1.20, 2e7, T0 + 40))                 # разгон идёт — второй раз не входим
        self.assertEqual((d.stats["pumps"], d.active), (1, {"AUSDT"}))

    def test_pump_already_running_at_start_is_not_an_entry(self):
        d, b = PumpFade(), quiet_bars()
        self.assertIsNone(d.on_tick("AUSDT", b, 1.30, 3e7, T0 + 10))                 # впервые видим монету — она уже разогнана
        self.assertIsNone(d.on_tick("AUSDT", b, 1.35, 3e7, T0 + 20))
        self.assertEqual((d.stats["late"], d.stats["pumps"]), (1, 0))
        self.assertIsNone(d.on_tick("AUSDT", b, 1.05, 3e7, T0 + 30))                 # условие снялось
        self.assertIsNone(d.on_tick("BUSDT", [], 1.30, 3e7, T0 + 10))                # свечей ещё нет — монету не «видели»
        self.assertIsNotNone(d.on_tick("BUSDT", b, 1.00, 1e6, T0 + 20) or d.on_tick("BUSDT", b, 1.30, 3e7, T0 + 30))

    def test_cooldown_between_signals_survives_restart(self):
        d, b = PumpFade(), quiet_bars()
        d.on_tick("AUSDT", b, 1.0, 1e6, T0 + 10)
        self.assertIsNotNone(d.on_tick("AUSDT", b, 1.15, 1e7, T0 + 20))
        d.on_tick("AUSDT", b, 1.05, 1e7, T0 + 30)                                    # откатила
        self.assertIsNone(d.on_tick("AUSDT", b, 1.15, 1e7, T0 + 40))                 # снова разогнали через минуту — пауза 48 ч
        self.assertEqual(d.stats["cooldown"], 1)
        later = quiet_bars(now=T0 + 49 * H)
        d.on_tick("AUSDT", later, 1.0, 1e6, T0 + 49 * H + 10)
        self.assertIsNotNone(d.on_tick("AUSDT", later, 1.15, 1e7, T0 + 49 * H + 20))
        d2 = PumpFade(last_signal={"AUSDT": T0})                                     # после перезапуска пауза считается от входа из книги
        d2.on_tick("AUSDT", b, 1.0, 1e6, T0 + 10)
        self.assertIsNone(d2.on_tick("AUSDT", b, 1.15, 1e7, T0 + 20))


def pumped_bars(spikes, price=1.0, now=T0):
    """Тихая монета, у которой в последние сутки были объёмные часы. spikes: {часов назад: (хай часа, оборот часа)};
    1 — последний закрытый час. Норма часа — $40 тыс, «горячий» час — от $800 тыс."""
    b = quiet_bars(price=price, now=now)
    for ago, (high, turn) in spikes.items():
        k = -1 - ago
        b[k] = Bar(b[k].ts, price, high, price * 0.998, price, 1.0, turn)
    return b


class Shape(unittest.TestCase):
    """12.11, замечание автора по BLUAI и KGEN: берём резкий всплеск на кульминации, а не поздний и не ползучий разгон."""

    def test_measure_counts_hot_hours_and_age_of_the_high(self):
        b = pumped_bars({1: (1.14, 4_000_000.0), 2: (1.10, 900_000.0), 5: (1.05, 700_000.0)})
        m = measure(b, 1.12, 9.7e6, T0 + 600, PumpParams())
        self.assertEqual(m["hot"], 2)                                   # $700 тыс — меньше 20 норм часа, не горячий
        self.assertAlmostEqual(m["high_age"], 1 + 600 / H)              # хай в последнем закрытом часе: от его начала час и 10 минут
        self.assertEqual(shape_of(m, PumpParams()), "")
        now_high = measure(b, 1.15, 9.7e6, T0 + 600, PumpParams())      # цена сейчас выше всех свечей — хай ставится в эту минуту
        self.assertEqual(now_high["high_age"], 0.0)

    def test_old_high_is_skipped_as_stale(self):
        b = pumped_bars({14: (1.22, 3_000_000.0), 13: (1.15, 4_000_000.0)})     # как BLUAI: всплеск был 14 часов назад
        m = measure(b, 1.12, 9.7e6, T0 + 600, PumpParams())
        self.assertGreater(m["high_age"], 13)
        self.assertEqual(shape_of(m, PumpParams()), "stale")
        self.assertEqual(shape_of(m, PumpParams(max_high_age_h=0)), "")       # 0 — правило выключено
        edge = pumped_bars({3: (1.20, 3_000_000.0)})                            # хай в часе, который начался 3 ч 10 мин назад
        self.assertEqual(shape_of(measure(edge, 1.12, 9.7e6, T0 + 600, PumpParams()), PumpParams()), "stale")
        self.assertEqual(shape_of(measure(edge, 1.12, 9.7e6, T0, PumpParams()), PumpParams()), "")   # ровно 3 часа — ещё берём

    def test_many_hot_hours_is_skipped_as_creep(self):
        steps = {k: (1.0 + 0.02 * (8 - k), 1_500_000.0) for k in range(1, 7)}   # как KGEN: шесть объёмных часов подряд, хай свежий
        m = measure(pumped_bars(steps), 1.13, 9.7e6, T0 + 600, PumpParams())
        self.assertEqual(m["hot"], 6)
        self.assertLess(m["high_age"], 3)
        self.assertEqual(shape_of(m, PumpParams()), "creep")
        self.assertEqual(shape_of(m, PumpParams(max_hot_hours=0)), "")
        self.assertEqual(shape_of(m, PumpParams(max_hot_hours=6)), "")
        three = measure(pumped_bars({k: (1.1, 1_500_000.0) for k in (1, 2, 3)}), 1.13, 9.7e6, T0 + 600, PumpParams())
        self.assertEqual((three["hot"], shape_of(three, PumpParams())), (3, ""))           # три горячих часа — ещё берём

    def test_forming_hour_counts_as_hot(self):
        b = pumped_bars({k: (1.1, 1_500_000.0) for k in (1, 2, 3)})
        b[-1] = Bar(T0, 1.1, 1.12, 1.09, 1.11, 1.0, 900_000.0)                  # текущий час уже наторговал больше 20 норм
        self.assertEqual(measure(b, 1.11, 9.7e6, T0 + 1200, PumpParams())["hot"], 4)

    def test_by_default_everything_is_taken_and_marked(self):
        """Форма разгона по умолчанию только помечается."""
        seen = []
        d = PumpFade(on_skip=lambda *a: seen.append(a))
        late = pumped_bars({14: (1.22, 3_000_000.0)})
        d.on_tick("AUSDT", late, 1.00, 1e6, T0 + 10)
        sig = d.on_tick("AUSDT", late, 1.12, 9.7e6, T0 + 20)                    # поздний разгон: входим, но с пометкой
        self.assertEqual((sig["shape"], d.stats["pumps"], d.stats["stale"], seen), ("stale", 1, 1, []))
        creep = pumped_bars({k: (1.1, 1_500_000.0) for k in range(1, 6)})
        d.on_tick("BUSDT", creep, 1.00, 1e6, T0 + 10)
        self.assertEqual(d.on_tick("BUSDT", creep, 1.13, 9.7e6, T0 + 20)["shape"], "creep")
        sharp = pumped_bars({1: (1.12, 4_000_000.0)})
        d.on_tick("CUSDT", sharp, 1.00, 1e6, T0 + 10)
        self.assertEqual(d.on_tick("CUSDT", sharp, 1.13, 9.7e6, T0 + 20)["shape"], "")
        self.assertEqual((d.stats["pumps"], d.stats["stale"], d.stats["creep"]), (3, 1, 1))

    def test_detector_skips_reports_and_starts_the_pause(self):
        seen = []
        d = PumpFade(PumpParams(skip_shape=True), on_skip=lambda *a: seen.append(a))
        b = pumped_bars({14: (1.22, 3_000_000.0)})
        self.assertIsNone(d.on_tick("AUSDT", b, 1.00, 1e6, T0 + 10))
        self.assertIsNone(d.on_tick("AUSDT", b, 1.12, 9.7e6, T0 + 20))          # начало разгона по условию, но хай старый
        self.assertEqual((d.stats["pumps"], d.stats["stale"], d.stats["creep"]), (1, 1, 0))
        sym, reason, m, price, now = seen[0]
        self.assertEqual((sym, reason, price, now), ("AUSDT", "stale", 1.12, T0 + 20))
        self.assertGreater(m["high_age"], 13)
        d.on_tick("AUSDT", b, 1.05, 9.7e6, T0 + 30)                             # условие снялось...
        self.assertIsNone(d.on_tick("AUSDT", b, 1.30, 9.7e6, T0 + 40))          # ...и вернулось на новом хае: тот же разгон, пауза
        self.assertEqual((d.stats["cooldown"], len(seen)), (1, 1))
        creep = pumped_bars({k: (1.1, 1_500_000.0) for k in range(1, 6)})
        d.on_tick("BUSDT", creep, 1.00, 1e6, T0 + 10)
        self.assertIsNone(d.on_tick("BUSDT", creep, 1.13, 9.7e6, T0 + 20))
        self.assertEqual((d.stats["creep"], seen[-1][1], seen[-1][2]["hot"]), (1, "creep", 5))
        sharp = pumped_bars({1: (1.12, 4_000_000.0)})                           # один объёмный час, цена на хае — берём
        d.on_tick("CUSDT", sharp, 1.00, 1e6, T0 + 10)
        sig = d.on_tick("CUSDT", sharp, 1.13, 9.7e6, T0 + 20)
        self.assertEqual((sig["hot"], sig["high_age"], sig["shape"]), (1, 0.0, ""))


class Book(unittest.TestCase):
    def test_fixed_geometry_and_size(self):
        self.assertEqual(geometry(1.0, None, ScalpParams(fixed_stop=0.25, fixed_tp=0.15)), (0.25, 0.15))   # ATR не нужен
        b = book()
        pos = b.on_signal("AUSDT", "разгон тихой монеты", -1, 1.0, T0, atr=None, turnover=1e7)
        self.assertEqual(pos.side, -1)
        self.assertAlmostEqual(pos.stop, pos.entry * 1.25)
        self.assertAlmostEqual(pos.tp, pos.entry * 0.85)
        self.assertAlmostEqual(pos.notional, 100.0)
        self.assertAlmostEqual(pos.risk, 25.0)
        self.assertAlmostEqual(pos.deadline, T0 + 72 * H)
        self.assertIsNone(b.on_signal("AUSDT", "разгон тихой монеты", -1, 1.1, T0 + 60, turnover=1e7))     # уже в позиции

    def test_exits_target_stop_time_and_funding(self):
        b = book()
        p1 = b.on_signal("AUSDT", "разгон тихой монеты", -1, 1.0, T0, turnover=1e7)
        b.on_tick("AUSDT", 0.84, 0.0, T0 + 5 * H)
        t = b.trades[-1]
        self.assertEqual(t.reason, "tp")
        self.assertAlmostEqual(t.exit, p1.tp)
        self.assertAlmostEqual(t.pnl, 15.0 - 100 * (0.00055 + 0.0002), places=6)                           # лимит на цели: без проскальзывания
        b.on_signal("BUSDT", "разгон тихой монеты", -1, 1.0, T0, turnover=1e7)
        b.on_tick("BUSDT", 1.26, 0.0, T0 + 2 * H)
        self.assertEqual(b.trades[-1].reason, "stop")
        self.assertLess(b.trades[-1].pnl, -25.0)                                                           # стоп по рынку: уровень проскочен
        b.on_signal("CUSDT", "разгон тихой монеты", -1, 1.0, T0, turnover=1e7)
        b.on_tick("CUSDT", 1.0, -0.004, T0 + 3 * H, next_funding=T0 + 4 * H)                               # шорт заплатит 0.4%
        b.on_tick("CUSDT", 1.0, -0.004, T0 + 4 * H + 5, next_funding=T0 + 4 * H)
        b.on_tick("CUSDT", 0.95, 0.0, T0 + 72 * H + 1)
        t = b.trades[-1]
        self.assertEqual(t.reason, "time")
        self.assertAlmostEqual(t.funding, 0.4, places=3)
        self.assertEqual(b.summary({})["stats"]["n"], 3)

    def test_snapshot_keeps_the_size_of_the_pump(self):
        db = sqlite3.connect(":memory:")
        st = SimpleNamespace(bars=quiet_bars(), oi_hist=[], buy_ratio=None, last=SimpleNamespace(funding=-0.0003))
        p = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.15, notional=100.0, risk_usd=0.0, min_atr=0.0, max_atr=0.0, min_turnover=0.0, hold_h=72.0,
                        cooldown_min=0.0, pressed_long=0.0, pressed_short=0.0)
        b = PaperScalp(db, p, Costs(), log=QUIET, prefix="paper_pump", title="разгон", journal=Journal(db, lambda s: st, log=QUIET))
        pos = b.on_signal("AUSDT", "разгон тихой монеты", -1, 1.13, T0 + 600, turnover=1e7, bars=st.bars, extra={"pump": {"r24": 0.13, "mult": 10.4, "base": 960000}})
        ctx = json.loads(pos.ctx)
        self.assertEqual(ctx["pump"], {"r24": 0.13, "mult": 10.4, "base": 960000})
        self.assertEqual(ctx["side"], -1)

    def test_archive_takes_the_fifth_book(self):
        b = book()
        b.on_signal("AUSDT", "разгон тихой монеты", -1, 1.0, T0, turnover=1e7)
        b.on_tick("AUSDT", 0.84, 0.0, T0 + H)
        b.on_signal("BUSDT", "разгон тихой монеты", -1, 2.0, T0 + H, turnover=1e7)
        with tempfile.TemporaryDirectory() as tmp:
            res = archive_and_reset(b.db, Path(tmp), prices={"BUSDT": 2.0}, now=T0 + 2 * H)
            self.assertTrue((Path(res["dir"]) / "pump_trades.csv").exists())
            arc = sqlite3.connect(str(Path(res["dir"]) / "paper.db"))
            self.assertEqual((arc.execute("SELECT COUNT(*) FROM paper_pump_trades").fetchone()[0],
                              arc.execute("SELECT COUNT(*) FROM paper_pump_positions").fetchone()[0]), (1, 1))
            arc.close()
        self.assertEqual(b.db.execute("SELECT COUNT(*) FROM paper_pump_trades").fetchone()[0], 0)


class ScannerWiring(unittest.TestCase):
    def scanner(self, tradfi=("SOXLUSDT",)):
        sc = Scanner.__new__(Scanner)
        sc.log = QUIET
        sc.paper_pump, sc.pump, sc.tradfi = book(), PumpFade(), set(tradfi)
        return sc

    def feed(self, sc, sym, ticks):
        b = quiet_bars()
        st = SimpleNamespace(symbol=sym, bars=b)
        for i, (p, turn) in enumerate(ticks):
            sc._pump_fade(st, SimpleNamespace(last=p, turnover24h=turn), T0 + 10 * (i + 1))

    def test_pump_of_a_quiet_coin_opens_a_short(self):
        sc = self.scanner()
        self.feed(sc, "AUSDT", [(1.0, 1e6), (1.13, 1.0e7)])
        pos = sc.paper_pump.positions["AUSDT"]
        self.assertEqual((pos.side, pos.setup), (-1, "разгон тихой монеты"))
        self.assertAlmostEqual(pos.tp, pos.entry * 0.85)

    def test_stock_tokens_and_missing_type_list_are_skipped(self):
        sc = self.scanner()
        self.feed(sc, "SOXLUSDT", [(1.0, 1e6), (1.13, 1.0e7)])
        self.assertEqual(sc.paper_pump.positions, {})
        blind = self.scanner(tradfi=())                                 # разметка Bybit ещё не загружена — не торгуем вслепую
        self.feed(blind, "AUSDT", [(1.0, 1e6), (1.13, 1.0e7)])
        self.assertEqual((blind.paper_pump.positions, blind.pump.seen), ({}, set()))

    def test_creeping_pump_goes_to_the_journal_not_to_the_book(self):
        db = sqlite3.connect(":memory:")
        sc = self.scanner()
        bars = pumped_bars({k: (1.1, 1_500_000.0) for k in range(1, 7)})        # шесть горячих часов подряд
        st = SimpleNamespace(symbol="AUSDT", bars=bars, oi_hist=[], buy_ratio=None, last=SimpleNamespace(funding=0.0, turnover24h=1.0e7))
        sc.symbols = {"AUSDT": st}
        sc.journal = Journal(db, lambda s: sc.symbols.get(s), log=QUIET)
        sc.pump = PumpFade(PumpParams(skip_shape=True), on_skip=sc._pump_skipped)
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.13, turnover24h=1.0e7), T0 + 20)
        self.assertEqual(sc.paper_pump.positions, {})
        book_, sym, side, reason, setup, ctx = db.execute("SELECT book, symbol, side, reason, setup, ctx FROM paper_skips").fetchone()
        self.assertEqual((book_, sym, side, reason, setup), ("pump", "AUSDT", -1, "creep", "разгон тихой монеты"))
        snap = json.loads(ctx)
        self.assertEqual((snap["pump"]["hot"], snap["turnover"]), (6, 1.0e7))
        self.assertAlmostEqual(snap["pump"]["r24"], 0.13)

    def test_entry_snapshot_keeps_the_shape(self):
        sc = self.scanner()
        st = SimpleNamespace(symbol="AUSDT", bars=pumped_bars({1: (1.12, 4_000_000.0)}))
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.13, turnover24h=1.0e7), T0 + 20)
        self.assertIn("AUSDT", sc.paper_pump.positions)
        self.assertEqual(Scanner._pump_extra({"r24": 0.1304, "mult": 10.42, "base": 960000.4, "high_age": 0.0, "hot": 1, "shape": ""}),
                         {"r24": 0.1304, "mult": 10.4, "base": 960000, "high_age": 0.0, "hot": 1, "shape": ""})

    def test_both_theories_are_counted_on_the_same_trades(self):
        """Книга берёт все разгоны, форма стоит в снимке; итоги «все входы» и «только резкие» считаются рядом."""
        db = sqlite3.connect(":memory:")
        sc = self.scanner()
        p = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.15, notional=100.0, risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0,
                        min_turnover=0.0, hold_h=72.0, cooldown_min=0.0, pressed_long=0.0, pressed_short=0.0)
        shapes = {"AUSDT": pumped_bars({1: (1.12, 4_000_000.0)}),                              # резкий
                  "BUSDT": pumped_bars({k: (1.1, 1_500_000.0) for k in range(1, 7)}),          # ползучий
                  "CUSDT": pumped_bars({14: (1.22, 3_000_000.0)}),                             # поздний
                  "DUSDT": pumped_bars({1: (1.12, 4_000_000.0)})}                              # резкий, останется открытым
        sc.symbols = {s: SimpleNamespace(symbol=s, bars=b, oi_hist=[], buy_ratio=None, last=SimpleNamespace(funding=0.0, turnover24h=1.0e7))
                      for s, b in shapes.items()}
        sc.journal = Journal(db, lambda s: sc.symbols.get(s), log=QUIET)
        sc.paper_pump = PaperScalp(db, p, Costs(), log=QUIET, prefix="paper_pump", title="разгон", journal=sc.journal)
        sc.pump = PumpFade(on_skip=sc._pump_skipped)
        for s, st in sc.symbols.items():
            sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1e6), T0 + 10)
            sc._pump_fade(st, SimpleNamespace(last=1.13, turnover24h=1.0e7), T0 + 20)
        book_ = sc.paper_pump
        self.assertEqual(sorted(book_.positions), ["AUSDT", "BUSDT", "CUSDT", "DUSDT"])        # взяты все четыре
        self.assertEqual([pump_shape(book_.positions[s].ctx) for s in sorted(book_.positions)], ["sharp", "creep", "stale", "sharp"])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_skips").fetchone()[0], 0)      # в пропуски ничего не ушло
        book_.on_tick("AUSDT", 0.95, 0.0, T0 + H)                                              # резкий дошёл до цели
        book_.on_tick("BUSDT", 1.45, 0.0, T0 + H)                                              # ползучий выбил стоп
        book_.on_tick("CUSDT", 1.14, 0.0, T0 + 73 * H)                                         # поздний закрыт по времени около нуля
        summary = book_.summary({"DUSDT": 1.0})
        self.assertEqual([r["shape"] for r in summary["open"]], ["sharp"])
        self.assertEqual(sorted(r["shape"] for r in summary["closed"]), ["creep", "sharp", "stale"])
        st = shape_stats(book_.trades, summary["open"])
        self.assertEqual((st["all"]["n"], st["sharp"]["n"], st["creep"]["n"], st["stale"]["n"], st["unknown"]["n"]), (3, 1, 1, 1, 0))
        self.assertEqual((st["all"]["open"], st["sharp"]["open"]), (1, 1))
        self.assertGreater(st["sharp"]["pnl"], 14.0)
        self.assertLess(st["creep"]["pnl"], -25.0)
        self.assertAlmostEqual(st["all"]["pnl"], st["sharp"]["pnl"] + st["creep"]["pnl"] + st["stale"]["pnl"])
        self.assertGreater(st["sharp"]["open_pnl"], 10.0)                                       # шорт с 1.13, цена 1.0
        self.assertEqual((st["sharp"]["wins"], st["creep"]["wins"]), (1, 0))

    def test_trades_before_the_marking_are_counted_as_unknown(self):
        old = SimpleNamespace(pnl=14.93, ctx='{"v":1,"pump":{"r24":0.26,"mult":10.0,"base":1810000}}')
        self.assertIsNone(pump_shape(old.ctx))
        self.assertIsNone(pump_shape(""))
        self.assertIsNone(pump_shape('{"v":1,"for":[]}'))                       # сделка другой книги
        st = shape_stats([old], [{"shape": None, "pnl": -3.0}])
        self.assertEqual((st["unknown"]["n"], st["unknown"]["open"], st["sharp"]["n"], st["all"]["n"]), (1, 1, 0, 1))
        self.assertAlmostEqual(st["all"]["open_pnl"], -3.0)


if __name__ == "__main__":
    unittest.main()
