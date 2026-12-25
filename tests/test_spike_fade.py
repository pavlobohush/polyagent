"""Шестая бумажная книга (12.11, случай TAIKO): «всплеск часа» — ранний вход в разгон по обороту последних 60 минут."""
import json
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_archive import BOOKS  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.journal import pump_wild, shape_stats  # noqa: E402
from polyagent.market.pump_fade import PumpFade, atr_reading  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.spike_fade import SpikeFade, SpikeParams  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
NORM_H = 40_000.0                                                    # норма часа; суток — $960 тыс
P80 = lambda **kw: SpikeParams(hour_mult=80.0, **kw)                 # механика проверяется на пороге ×80; в книге с 13.11 — ×120  # noqa: E731


def quiet_bars(n=260, price=1.0, hourly_turnover=NORM_H, now=T0, forming=0.0):
    """n закрытых часов тихой монеты (оборот около $1 млн в сутки) + текущая свеча с оборотом `forming`."""
    out = [Bar(now - (n - i) * H, price, price * 1.002, price * 0.998, price, 1.0, hourly_turnover) for i in range(n)]
    return out + [Bar(now, price, price, price, price, 1.0, forming)]


class HourTurnover(unittest.TestCase):
    def test_ticker_delta_over_the_last_hour(self):
        d = SpikeFade(P80())
        d.note("AUSDT", 1.0e6, T0)
        d.note("AUSDT", 1.2e6, T0 + 600)
        self.assertAlmostEqual(d.hour_turnover("AUSDT", [], 4.3e6, T0 + 900), 3.3e6)      # прирост суточного оборота за 15 минут
        for k in range(0, 70 * 60 + 1, 60):                                                 # ещё 70 минут тиков, оборот дорастает до 4.4 млн
            d.note("AUSDT", 4.3e6 + 0.1e6 * k / (70 * 60), T0 + 900 + k)
        # всплеск ушёл из окна: остался прирост за последние 60 минут из этих 70
        self.assertAlmostEqual(d.hour_turnover("AUSDT", [], 4.4e6, T0 + 900 + 70 * 60), 0.1e6 * 60 / 70)
        self.assertLessEqual(len(d.hist["AUSDT"]), 62)

    def test_gap_in_ticks_does_not_stretch_the_hour(self):
        d = SpikeFade(P80())
        d.note("AUSDT", 1.0e6, T0)
        d.note("AUSDT", 5.0e6, T0 + 5 * H)                                                  # пять часов тикера не было (монета пропадала, сканер стоял)
        self.assertAlmostEqual(d.hour_turnover("AUSDT", [], 5.2e6, T0 + 5 * H + 600), 0.2e6)   # считаем от первой точки внутри часа, не от старой

    def test_points_are_kept_once_per_sample_and_not_older_than_the_window(self):
        d = SpikeFade(P80(sample_sec=30))
        for k in range(0, 2 * 3600, 5):                                                     # два часа тиков раз в 5 секунд
            d.note("AUSDT", 1e6 + k, T0 + k)
        h = d.hist["AUSDT"]
        self.assertLessEqual(len(h), 122)
        self.assertLessEqual(T0 + 2 * 3600 - 5 - h[0][0], 60 * 60 + 30)                     # слева — точка у края окна

    def test_falling_daily_turnover_is_not_negative(self):
        d = SpikeFade(P80())
        d.note("AUSDT", 5e6, T0)
        self.assertEqual(d.hour_turnover("AUSDT", [], 4e6, T0 + 600), 0.0)                  # из суточного окна выпал большой час

    def test_forming_bar_is_another_lower_bound(self):
        d = SpikeFade(P80())
        bars = quiet_bars(forming=2.5e6)
        self.assertAlmostEqual(d.hour_turnover("AUSDT", bars, 3e6, T0 + 600), 2.5e6)        # истории тикера ещё нет — берём текущую свечу
        d.note("AUSDT", 1e6, T0)
        self.assertAlmostEqual(d.hour_turnover("AUSDT", bars, 4.5e6, T0 + 600), 3.5e6)      # прирост тикера больше — берём его
        self.assertEqual(d.hour_turnover("AUSDT", quiet_bars(forming=9e9, now=T0 - 2 * H), 0.0, T0 + 600), 0.0)   # свеча не текущая


class Signal(unittest.TestCase):
    def tick(self, d, price, turn, at, bars=None, **kw):
        return d.on_tick("AUSDT", bars or quiet_bars(), price, turn, T0 + at, **kw)

    def test_taiko_like_spike(self):
        """Час в 82 раза выше нормы часа, рост за сутки +12%, а суточный оборот только ×4.5 — книга разгона молчит, эта входит."""
        d = SpikeFade(P80())
        self.assertIsNone(self.tick(d, 1.0, 1.0e6, 0))
        sig = self.tick(d, 1.12, 4.3e6, 360)
        self.assertAlmostEqual(sig["hour"], 3.3e6)
        self.assertAlmostEqual(sig["k"], 3.3e6 / NORM_H)
        self.assertAlmostEqual(sig["r24"], 0.12)
        self.assertAlmostEqual(sig["mult"], 4.3e6 / (NORM_H * 24))
        self.assertEqual((sig["shape"], d.stats["spikes"]), ("", 1))
        self.assertIsNone(self.tick(d, 1.13, 4.4e6, 365))                                  # условие держится — второго сигнала нет
        self.assertFalse(PumpFade().on_tick("AUSDT", quiet_bars(), 1.12, 4.3e6, T0 + 360))  # по правилу суток это не разгон

    def test_not_enough(self):
        d = SpikeFade(P80())
        self.tick(d, 1.0, 1.0e6, 0)
        self.assertIsNone(self.tick(d, 1.08, 4.3e6, 300))                                  # рост меньше 10%
        self.assertEqual(d.watch.get("AUSDT"), T0 + 300)                                   # но монета уже кандидат: +8% и час ×82
        self.assertAlmostEqual(d.watch_info["AUSDT"]["k"], 82.5)
        d2 = SpikeFade(P80())
        self.tick(d2, 1.0, 1.0e6, 0)
        self.assertIsNone(self.tick(d2, 1.12, 3.0e6, 300))                                 # час всего ×50
        self.assertIn("AUSDT", d2.watch)
        d3 = SpikeFade(P80())
        self.tick(d3, 1.0, 1.0e6, 0)
        self.assertIsNone(self.tick(d3, 1.12, 2.0e6, 300))                                 # час ×25 — и не кандидат
        self.assertNotIn("AUSDT", d3.watch)

    def test_day_turnover_already_10x_belongs_to_the_pump_book(self):
        d = SpikeFade(P80())
        self.tick(d, 1.0, 5.0e6, 0)
        self.assertIsNone(self.tick(d, 1.12, 10.0e6, 300))                                 # час ×125, но сутки ×10.4 — вход книги разгона
        self.assertEqual(d.stats, {"spikes": 0, "late": 0, "cooldown": 0})

    def test_only_normally_quiet_coins(self):
        d = SpikeFade(P80())
        liquid = quiet_bars(hourly_turnover=200_000.0)                                     # норма $4.8 млн в сутки
        self.tick(d, 1.0, 5e6, 0, bars=liquid)
        self.assertIsNone(self.tick(d, 1.2, 30e6, 300, bars=liquid))

    def test_pause_after_own_signal_and_after_the_pump_book(self):
        d = SpikeFade(P80())
        self.tick(d, 1.0, 1.0e6, 0)
        self.assertTrue(self.tick(d, 1.12, 4.3e6, 360))
        self.tick(d, 1.0, 4.4e6, 3 * H)                                                    # всплеск кончился
        b = quiet_bars(now=T0 + 20 * H)
        d.note("AUSDT", 1.0e6, T0 + 20 * H)
        self.assertIsNone(d.on_tick("AUSDT", b, 1.12, 4.4e6, T0 + 20 * H + 300))           # новый всплеск через 20 часов — пауза 48 ч
        self.assertEqual(d.stats["cooldown"], 1)
        d2 = SpikeFade(P80())
        self.tick(d2, 1.0, 1.0e6, 0)
        self.assertIsNone(self.tick(d2, 1.12, 4.3e6, 360, also_last=T0 - 5 * H))           # 5 часов назад здесь вошла книга разгона
        self.assertEqual(d2.stats["cooldown"], 1)
        d3 = SpikeFade(P80(), last_signal={"AUSDT": T0 - 50 * H})                                 # пауза из книги пережила перезапуск и уже прошла
        self.tick(d3, 1.0, 1.0e6, 0)
        self.assertTrue(self.tick(d3, 1.12, 4.3e6, 360))

    def test_spike_that_was_running_at_start_is_not_taken(self):
        d = SpikeFade(P80())
        hot = quiet_bars(forming=3.5e6)                                                    # сканер стартовал посреди всплеска
        self.assertIsNone(self.tick(d, 1.12, 4.3e6, 600, bars=hot))
        self.assertEqual(d.stats["late"], 1)
        self.assertIsNone(self.tick(d, 1.13, 4.4e6, 660, bars=hot))
        self.tick(d, 1.02, 4.5e6, 900, bars=hot)                                           # условие снялось
        self.assertTrue(self.tick(d, 1.12, 4.6e6, 1200, bars=hot))                         # и выполнилось снова — это уже при нас

    def test_default_threshold_is_120_since_13_11(self):
        """13.11. На минутках ранний вход при ×80 убыточен (−0.72%), при ×120 в плюсе (+1.97%)."""
        self.assertEqual((SpikeParams().hour_mult, config.PAPER_SPIKE_HOUR_MULT), (120.0, 120.0))
        d = SpikeFade()
        self.tick(d, 1.0, 1.0e6, 0)
        self.assertIsNone(self.tick(d, 1.12, 4.3e6, 360))                                  # час ×82 — раньше входили, теперь нет
        self.assertIn("AUSDT", d.watch)                                                    # но стакан уже пишется (кандидат от ×40)
        sig = self.tick(d, 1.13, 5.9e6, 600)                                               # час ×122
        self.assertAlmostEqual(sig["k"], 4.9e6 / NORM_H)

    def test_measure_is_shared_with_the_pump_detector(self):
        d = SpikeFade(P80())
        self.assertIsNone(d.on_tick("AUSDT", quiet_bars(), 1.12, 4.3e6, T0 + 300, m=None))   # свечи устарели: оценить нельзя
        self.assertNotIn("AUSDT", d.seen)


def scanner():
    sc = Scanner.__new__(Scanner)
    sc.log, sc.lock, sc.symbols, sc.flow_pins, sc.pump_pins, sc._pump_todo, sc._flow_dirty = QUIET, threading.Lock(), {}, {}, {}, [], False
    sc.flows, sc.tradfi = {}, {"SOXLUSDT"}
    sc.pump = PumpFade()
    sc.spike = SpikeFade(P80(), pump=sc.pump.p)
    return sc


class Recorder:
    def __init__(self):
        self.calls, self.positions, self.trades = [], {}, []

    def on_signal(self, symbol, name, side, price, now, **kw):
        self.calls.append((symbol, name, side, price, now, kw))


class InScanner(unittest.TestCase):
    def test_spike_goes_to_its_own_book_and_the_pump_book_enters_later_by_its_rule(self):
        sc = scanner()
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        st = SimpleNamespace(symbol="AUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        now = T0 + 400
        sc._pump_fade(st, SimpleNamespace(last=1.12, turnover24h=4.3e6), now)
        self.assertEqual(sc.paper_pump.calls, [])
        (sym, name, side, price, ts, kw), = sc.paper_spike.calls
        self.assertEqual((sym, name, side, price, ts), ("AUSDT", "всплеск часа", -1, 1.12, now))
        snap = kw["extra"]["pump"]
        self.assertEqual((snap["entry"], snap["hour"], snap["hour_mult"], snap["shape"]), ("spike", 3_300_000, 82.5, ""))
        self.assertIn("в 82 раз выше нормы часа", kw["note"])
        self.assertEqual(snap["atr_in"], round((13 * 0.004 + 0.12) / 14 / 1.12, 4))
        until = now + (config.PAPER_PUMP_HOLD_H + config.PAPER_PUMP_KEEP_AFTER_H) * H
        self.assertEqual(sc.pump_pins["AUSDT"], (until, "сделка книги всплеска"))           # стакан пишем до конца сделки, записи храним
        self.assertEqual(sc._pump_todo[-1][0], "AUSDT")
        later = now + 2 * H                                                                 # разгон пошёл дальше: суточный оборот добрал ×10
        st2 = SimpleNamespace(symbol="AUSDT", bars=quiet_bars(now=T0 + 2 * H))
        sc._pump_fade(st2, SimpleNamespace(last=1.15, turnover24h=10.5e6), later)
        self.assertEqual(len(sc.paper_pump.calls), 1)                                       # книга разгона вошла сама, по своему правилу
        self.assertEqual(len(sc.paper_spike.calls), 1)
        self.assertEqual(sc.pump_pins["AUSDT"][1], "сделка книги разгона")                  # её сделка кончится позже

    def test_no_spike_entry_within_the_pause_of_the_pump_book(self):
        sc = scanner()
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        st = SimpleNamespace(symbol="BUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.12, turnover24h=10.5e6), T0 + 400)         # разгон по правилу суток
        self.assertEqual((len(sc.paper_pump.calls), len(sc.paper_spike.calls)), (1, 0))
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=9.0e6), T0 + 1000)          # откатилась
        hot = SimpleNamespace(symbol="BUSDT", bars=quiet_bars(now=T0 + 5 * H, forming=3.5e6))
        sc._pump_fade(hot, SimpleNamespace(last=1.12, turnover24h=9.0e6), T0 + 5 * H + 600)  # новый всплеск часа через 5 часов
        self.assertEqual(len(sc.paper_spike.calls), 0)
        self.assertEqual(sc.spike.stats["cooldown"], 1)

    def test_failure_in_the_new_book_does_not_stop_the_pump_book(self):
        sc = scanner()
        logged = []
        sc.log = logged.append
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        sc._spike_fade = lambda *a: 1 / 0
        st = SimpleNamespace(symbol="AUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.12, turnover24h=10.5e6), T0 + 40)
        self.assertEqual(len(sc.paper_pump.calls), 1)                                       # книга разгона вошла, тик не упал
        self.assertEqual(len(logged), 1)                                                    # ошибка в логе — раз в минуту, не на каждом тике
        self.assertIn("ZeroDivisionError", logged[0])

    def test_coin_in_a_spike_trade_stays_a_candidate_for_the_pump_book(self):
        """12.11, DODOX: книга всплеска вошла в 17:17, и монета пропала из таблицы кандидатов, хотя суточный оборот шёл к ×10."""
        sc = scanner()
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        st = SimpleNamespace(symbol="DODOXUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        now = T0 + 400
        sc._pump_fade(st, SimpleNamespace(last=1.12, turnover24h=5.0e6), now)               # час ×104, сутки ×5.2: вход книги всплеска
        self.assertEqual(sc.pump_pins["DODOXUSDT"][1], "сделка книги всплеска")
        sc.paper_spike.positions["DODOXUSDT"] = object()
        row, = sc.pump_candidates(now + 60)
        self.assertEqual((row["symbol"], row["status"], row["spike_status"]), ("DODOXUSDT", "ждём условие", "уже в сделке"))
        self.assertAlmostEqual(row["mult"], 5.0e6 / 960_000)
        self.assertEqual(sc.pump_candidates(now + (config.PAPER_PUMP_WATCH_H + 1) * H), [])  # давно не близка к условию — из таблицы ушла
        sc._pump_fade(st, SimpleNamespace(last=1.15, turnover24h=10.5e6), now + 900)         # суточный добрал ×10: вошла и книга разгона
        self.assertEqual(sc.pump_pins["DODOXUSDT"][1], "сделка книги разгона")
        self.assertEqual(sc.pump_candidates(now + 960), [])                                  # теперь она в таблице открытых книги разгона

    def test_stock_tokens_are_skipped_but_their_turnover_is_still_tracked(self):
        sc = scanner()
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        st = SimpleNamespace(symbol="SOXLUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.12, turnover24h=4.3e6), T0 + 400)
        self.assertEqual(sc.paper_spike.calls, [])
        self.assertIn("SOXLUSDT", sc.spike.hist)

    def test_hour_spike_makes_the_coin_a_candidate_before_the_daily_turnover_does(self):
        sc = scanner()
        sc.paper_pump, sc.paper_spike = Recorder(), Recorder()
        st = SimpleNamespace(symbol="CUSDT", bars=quiet_bars())
        sc._pump_fade(st, SimpleNamespace(last=1.0, turnover24h=1.0e6), T0 + 10)
        sc._pump_fade(st, SimpleNamespace(last=1.08, turnover24h=3.0e6), T0 + 400)          # +8%, час ×50; суточный всего ×3.1
        self.assertEqual(sc.pump_pins["CUSDT"][1], "кандидат в разгон")
        self.assertNotIn("CUSDT", sc.pump.watch)                                            # по суточному правилу она ещё не кандидат
        row, = sc.pump_candidates(T0 + 460)
        self.assertEqual((row["symbol"], round(row["k"]), row["spike_status"], row["status"]), ("CUSDT", 50, "ждём всплеск часа", "ждём условие"))
        sc.paper_spike.positions["CUSDT"] = object()
        self.assertEqual(sc.pump_candidates(T0 + 460)[0]["spike_status"], "уже в сделке")
        sc.paper_spike.positions.clear()
        sc.pump.last["CUSDT"] = T0 - 10 * H
        self.assertEqual(sc.pump_candidates(T0 + 460)[0]["spike_status"], "пауза, ещё 38 ч")


class Fate(unittest.TestCase):
    """Ради чего книга отдельная: по каждой монете — что дал ранний вход и что сделала книга разгона за сутки после него."""

    def setUp(self):
        self.sc = scanner()
        self.e = 2_000_000.0
        self.sc.paper_pump = SimpleNamespace(
            positions={"OPENUSDT": SimpleNamespace(entry_ts=self.e + 2 * H, entry=1.2, unrealized=lambda price: 3.0)},
            trades=[SimpleNamespace(symbol="DONEUSDT", entry_ts=self.e + H, entry=1.1, pnl=-5.0, reason="stop"),
                    SimpleNamespace(symbol="OLDUSDT", entry_ts=self.e - 30 * H, entry=1.0, pnl=9.0, reason="tp"),      # до всплеска — не в счёт
                    SimpleNamespace(symbol="FARUSDT", entry_ts=self.e + 30 * H, entry=1.0, pnl=9.0, reason="tp")])     # позже суток — уже другой разгон

    def test_what_the_pump_book_did_with_the_same_coin(self):
        sc, e = self.sc, self.e
        f = sc._spike_fate("OPENUSDT", e, e + 3 * H)
        self.assertEqual((f["state"], f["after_h"], f["pnl"], f["entry"]), ("open", 2.0, 3.0, 1.2))
        f = sc._spike_fate("DONEUSDT", e, e + 40 * H)
        self.assertEqual((f["state"], f["after_h"], f["pnl"], f["reason"]), ("closed", 1.0, -5.0, "stop"))
        self.assertEqual(sc._spike_fate("QUIETUSDT", e, e + 5 * H), {"state": "wait"})       # сутки ещё не прошли
        self.assertEqual(sc._spike_fate("QUIETUSDT", e, e + 25 * H), {"state": "none"})      # всплеск погас
        self.assertEqual(sc._spike_fate("OLDUSDT", e, e + 25 * H), {"state": "none"})
        self.assertEqual(sc._spike_fate("FARUSDT", e, e + 40 * H), {"state": "none"})

    def test_totals_by_fate(self):
        sc, e = self.sc, self.e
        tr = lambda sym, pnl: SimpleNamespace(symbol=sym, entry_ts=e, pnl=pnl)
        sc.paper_spike = SimpleNamespace(trades=[tr("QUIETUSDT", 12.0), tr("FARUSDT", -2.0), tr("DONEUSDT", -20.0)])
        rows = [{"symbol": "OPENUSDT", "entry_ts": e, "pnl": 1.5}, {"symbol": "NEWUSDT", "entry_ts": e + 20 * H, "pnl": 0.5}]
        got = sc._spike_fates(rows, e + 30 * H)
        self.assertEqual((got["faded"]["n"], got["faded"]["pnl"], got["faded"]["wins"]), (2, 10.0, 1))
        self.assertEqual((got["early"]["n"], got["early"]["pnl"], got["early"]["pump_n"], got["early"]["pump_pnl"]), (1, -20.0, 1, -5.0))
        self.assertEqual((got["early"]["open"], got["early"]["open_pnl"], got["early"]["pump_open"], got["early"]["pump_open_pnl"]), (1, 1.5, 1, 3.0))
        self.assertEqual((got["wait"]["open"], got["wait"]["open_pnl"]), (1, 0.5))
        self.assertEqual(rows[0]["pump"]["state"], "open")                                   # в строку открытой позиции — для таблицы
        self.assertEqual(rows[1]["pump"], {"state": "wait"})


class CandidatesSurviveRestart(unittest.TestCase):
    """12.11: лестница стакана TAIKO оборвалась на перезапуске — кандидатом монета была, а после старта рост уже ниже порога."""

    def scanner(self, db):
        sc = scanner()
        sc.db, sc._watch_saved, sc._watch_restored = db, {}, {}
        return sc

    def test_pins_and_last_reading_come_back(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE pump_watch (symbol TEXT PRIMARY KEY, until REAL, info TEXT)")
        now = time.time()
        a = self.scanner(db)
        a.spike.watch_info["TAIKOUSDT"] = {"r24": 0.098, "mult": 5.1, "base": 560_000.0, "hot": 1, "high_age": 0.1, "shape": "", "price": 0.0725, "ts": now - 30, "k": 102.0}
        a._pump_candidate("TAIKOUSDT", now)
        a._pump_candidate("TAIKOUSDT", now + 60)                                            # продление через минуту в базу не пишем
        self.assertEqual(db.execute("SELECT until FROM pump_watch").fetchall(), [(now + config.PAPER_PUMP_WATCH_H * H,)])
        a._pump_candidate("TAIKOUSDT", now + 400)                                           # а через семь минут — пишем
        self.assertEqual(db.execute("SELECT until FROM pump_watch").fetchall(), [(now + 400 + config.PAPER_PUMP_WATCH_H * H,)])
        db.execute("INSERT INTO pump_watch VALUES ('OLDUSDT', ?, '{}')", (now - 10,))       # истёк до перезапуска
        db.execute("INSERT INTO pump_watch VALUES ('TRADEUSDT', ?, '{}')", (now + 500,))    # за это время стала сделкой
        b = self.scanner(db)                                                                # «после перезапуска»
        b.pump_pins["TRADEUSDT"] = (now + 9000, "сделка книги разгона")
        b._pump_watch_load()
        self.assertEqual(b.pump_pins["TAIKOUSDT"], (now + 400 + config.PAPER_PUMP_WATCH_H * H, "кандидат в разгон"))
        self.assertEqual(b.pump_pins["TRADEUSDT"][1], "сделка книги разгона")
        self.assertNotIn("OLDUSDT", b.pump_pins)
        self.assertTrue(b._flow_dirty)                                                      # подписки на стакан пересмотреть сразу
        row, = b.pump_candidates(now + 600)                                                 # детекторы её ещё не видели — показываем прежний замер
        self.assertEqual((row["symbol"], row["mult"], row["k"], round(row["seen"])), ("TAIKOUSDT", 5.1, 102.0, 630))
        self.assertEqual([r[0] for r in db.execute("SELECT symbol FROM pump_watch ORDER BY symbol")], ["TAIKOUSDT", "TRADEUSDT"])

    def test_expired_pin_leaves_the_database(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE pump_watch (symbol TEXT PRIMARY KEY, until REAL, info TEXT)")
        sc = self.scanner(db)
        sc.flows = {"bybit": SimpleNamespace(keep_range=lambda *a: True)}
        sc._refresh_flow = lambda: None
        sc._pump_candidate("AUSDT", time.time() - 7 * H)                                    # закреплена семь часов назад, шесть прошли
        self.assertEqual(len(db.execute("SELECT * FROM pump_watch").fetchall()), 1)
        sc._pump_book_sync()
        self.assertEqual((sc.pump_pins, db.execute("SELECT * FROM pump_watch").fetchall()), ({}, []))


class Atr(unittest.TestCase):
    """12.11, автор. Стоп и цель в ATR на истории хуже
    фиксированных, но ATR часа на входе делит поздние и ползучие разгоны — пишем его в снимок и считаем третий итог."""

    def test_reading_at_the_signal_like_in_the_backtest(self):
        got = atr_reading(quiet_bars(), T0 + 600, 1.12)                                     # 13 тихих часов по 0.4% и час всплеска 12%
        self.assertEqual(got, {"atr_in": round((13 * 0.004 + 0.12) / 14 / 1.12, 4), "atr_x": round((13 * 0.004 + 0.12) / 14 / 1.12 / 0.004, 2)})
        calm = atr_reading(quiet_bars(), T0 + 600, 1.001)
        self.assertAlmostEqual(calm["atr_x"], 1.0, delta=0.1)                               # ничего не происходит — ATR обычный
        self.assertEqual(atr_reading(quiet_bars(n=100), T0 + 600, 1.12), {})                # истории меньше восьми суток
        self.assertEqual(atr_reading([], T0, 1.0), {})

    def test_wild_means_late_or_creeping_with_a_high_atr(self):
        ctx = lambda shape, **kw: json.dumps({"atr": kw.pop("old", None), "pump": {"shape": shape, **kw}})
        self.assertIs(pump_wild(ctx("", atr_in=0.09)), False)                               # резкий — не бурный при любом ATR
        self.assertIs(pump_wild(ctx("creep", atr_in=0.048)), True)
        self.assertIs(pump_wild(ctx("stale", atr_in=0.021)), False)                         # поздний, но спокойный — третья теория берёт
        self.assertIs(pump_wild(ctx("stale", atr_in=0.035)), True)
        self.assertIs(pump_wild(ctx("creep", old=0.048)), True)                             # сделка до 12.11: ATR только в общем снимке
        self.assertIsNone(pump_wild(ctx("creep")))                                          # ATR нет вовсе
        self.assertIsNone(pump_wild(json.dumps({"atr": 0.05})))                             # не книга разгона
        self.assertIsNone(pump_wild(""))
        self.assertIs(pump_wild(ctx("creep", atr_in=0.048), limit=0.06), False)

    def test_third_total_next_to_the_two_theories(self):
        tr = lambda pnl, shape, atr: SimpleNamespace(pnl=pnl, ctx=json.dumps({"pump": {"shape": shape, "atr_in": atr}}))
        st = shape_stats([tr(15.0, "", 0.028), tr(-26.0, "creep", 0.048), tr(5.0, "stale", 0.02)],
                         [{"shape": "stale", "wild": True, "pnl": -3.0}, {"shape": "sharp", "wild": False, "pnl": 2.0}])
        self.assertEqual((st["all"]["n"], st["all"]["pnl"]), (3, -6.0))
        self.assertEqual((st["sharp"]["n"], st["sharp"]["pnl"]), (1, 15.0))
        self.assertEqual((st["calm"]["n"], st["calm"]["pnl"], st["calm"]["wins"], st["calm"]["open"], st["calm"]["open_pnl"]), (2, 20.0, 2, 1, 2.0))
        self.assertEqual((st["wild"]["n"], st["wild"]["pnl"], st["wild"]["open"], st["wild"]["open_pnl"]), (1, -26.0, 1, -3.0))


class Book(unittest.TestCase):
    def test_own_tables_journal_name_and_archive(self):
        db = sqlite3.connect(":memory:")
        p = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.15, notional=100.0, risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0,
                        min_turnover=0.0, hold_h=72.0, cooldown_min=0.0, pressed_long=0.0, pressed_short=0.0)
        b = PaperScalp(db, p, Costs(), log=QUIET, prefix="paper_spike", title="всплеск часа")
        pos = b.on_signal("TAIKOUSDT", "всплеск часа", -1, 0.0746, T0, turnover=2.4e6, extra={"pump": {"entry": "spike"}})
        self.assertEqual((b.book, pos.side, round(pos.notional)), ("spike", -1, 100))
        self.assertAlmostEqual(pos.stop / pos.entry, 1.25)
        self.assertAlmostEqual(pos.tp / pos.entry, 0.85)
        self.assertEqual(db.execute("SELECT symbol FROM paper_spike_positions").fetchall()[0][0], "TAIKOUSDT")
        self.assertIn(("spike", "Всплеск часа", "paper_spike_trades", "paper_spike_positions"), BOOKS)   # сброс учёта архивирует и её


if __name__ == "__main__":
    unittest.main()
