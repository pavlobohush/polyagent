"""Ренж-бот: учёт издержек, порядок стоп/цель, фандинг, симуляция на синтетике."""
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.paper import (Costs, Params, Position, apply_funding, close_position, exit_signal,  # noqa: E402
                                    simulate_symbol, summarize)

HOUR = 3600
T0 = 1_780_000_000 - 1_780_000_000 % (8 * HOUR)   # ровно на границе фандинга


def bars_from_closes(closes, wick=0.003):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        hi, lo = max(prev, c) * (1 + wick), min(prev, c) * (1 - wick)
        out.append(Bar(T0 + i * HOUR, prev, hi, lo, c, 1.0, 1.0))
        prev = c
    return out


def sideways(n, base=100.0, amp=0.06, period=48, noise=0.003, seed=3):
    rnd = random.Random(seed)
    return [base * (1 + amp * math.sin(2 * math.pi * i / period) + rnd.gauss(0, noise)) for i in range(n)]


class Accounting(unittest.TestCase):
    def test_round_trip_costs_fees_and_slippage(self):
        c = Costs()
        pos = Position("X", 1, 100 * (1 + c.slip), T0, 100.0, 90, 110, T0 + 48 * HOUR, 90, 110, fees=100 * c.taker)
        t = close_position(pos, 100.0, T0 + HOUR, "time", c)
        self.assertAlmostEqual(t.pnl, -100 * (2 * c.slip + 2 * c.taker), places=4)

    def test_tp_is_maker_without_slippage(self):
        c = Costs()
        pos = Position("X", 1, 100.0, T0, 100.0, 90, 110, T0 + 48 * HOUR, 90, 110, fees=0.0)
        t = close_position(pos, 110.0, T0 + HOUR, "tp", c, maker=True)
        self.assertAlmostEqual(t.pnl, 10.0 - 100 * c.maker, places=6)

    def test_short_pnl_sign(self):
        c = Costs(taker=0, maker=0, slip=0)
        pos = Position("X", -1, 100.0, T0, 100.0, 110, 90, T0 + 48 * HOUR, 90, 110)
        self.assertAlmostEqual(close_position(pos, 95.0, T0, "tp", c, maker=True).pnl, 5.0)
        self.assertAlmostEqual(close_position(pos, 105.0, T0, "stop", c).pnl, -5.0)

    def test_stop_before_tp_in_same_bar(self):
        pos = Position("X", 1, 100.0, T0, 100.0, 90, 110, T0 + 48 * HOUR, 90, 110)
        self.assertEqual(exit_signal(pos, 85, 115, T0 + HOUR)[0], "stop")
        self.assertEqual(exit_signal(pos, 95, 115, T0 + HOUR)[0], "tp")
        self.assertIsNone(exit_signal(pos, 95, 105, T0 + HOUR))
        self.assertEqual(exit_signal(pos, 95, 105, T0 + 48 * HOUR)[0], "time")

    def test_funding_long_pays_short_receives(self):
        for side, sign in ((1, 1), (-1, -1)):
            pos = Position("X", side, 100.0, T0, 100.0, 90, 110, T0 + 48 * HOUR, 90, 110)
            apply_funding(pos, T0, T0 + 24 * HOUR, lambda t: 0.0001)   # три выплаты по 0.01%
            self.assertAlmostEqual(pos.funding, sign * 3 * 0.0001 * 100, places=9)


class Simulation(unittest.TestCase):
    def test_sine_range_is_profitable(self):
        bars = bars_from_closes(sideways(700))
        trades = simulate_symbol("SINE", bars, None, Params(), Costs())
        s = summarize(trades)
        self.assertGreaterEqual(s["n"], 4)
        self.assertGreater(s["win_rate"], 0.6)
        self.assertGreater(s["total"], 0)
        for t in trades:
            self.assertLessEqual(t.entry_ts, t.exit_ts)
            self.assertIn(t.reason, ("tp", "stop", "time", "range_gone", "end"))

    def test_breakdown_after_range_hits_stop(self):
        closes = sideways(500) + [100 * (1 - 0.006 * i) for i in range(1, 80)]
        trades = simulate_symbol("DUMP", bars_from_closes(closes), None, Params(tp_pos=0.5), Costs())   # сценарий писался под цель в середине
        self.assertTrue(any(t.reason in ("stop", "range_gone") for t in trades))
        self.assertTrue(all(t.pnl > -100 * 0.6 for t in trades))   # стоп ограничивает убыток

    def test_trend_has_no_trades(self):
        closes = [100 * 1.002 ** i for i in range(500)]
        self.assertEqual(simulate_symbol("TREND", bars_from_closes(closes), None, Params(), Costs()), [])

    def test_summary_halves_and_dd(self):
        bars = bars_from_closes(sideways(700))
        s = summarize(simulate_symbol("SINE", bars, None, Params(), Costs()))
        self.assertEqual(s["halves"][0]["n"] + s["halves"][1]["n"], s["n"])
        self.assertGreaterEqual(s["max_dd"], 0)
        self.assertGreaterEqual(s["max_conc"], 1)


if __name__ == "__main__":
    unittest.main()


class OppositeZoneTarget(unittest.TestCase):
    def test_tp_at_opposite_zone_and_stats(self):
        import sqlite3
        import time
        from types import SimpleNamespace
        from polyagent.market.paper import PaperTrader, Params
        from polyagent.market.ranges import Range
        pt = PaperTrader(sqlite3.connect(":memory:"), p=Params(tp_pos=0.85), notional=100, max_positions=1, log=lambda *a: None)
        r = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
        st = SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=110.0, funding=0.0), range=r, range_ts=time.time())
        now = time.time()
        pt.on_tick(st, now)                                   # середина
        st.last.last = 101.0
        pt.on_tick(st, now + 5)                               # нижняя зона → лонг
        pos = pt.positions["AUSDT"]
        self.assertAlmostEqual(pos.tp, 100.0 + 0.85 * 20.0)   # цель — начало верхней зоны, а не середина
        self.assertAlmostEqual(pos.stop, 100.0 - 0.10 * 20.0)
        st2 = SimpleNamespace(symbol="BUSDT", last=SimpleNamespace(last=110.0, funding=0.0), range=r, range_ts=time.time())
        pt.on_tick(st2, now + 10)
        st2.last.last = 119.0
        pt.on_tick(st2, now + 15)                             # вторая монета — лимит 1 позиция
        s = pt.summary({"AUSDT": 101.0, "BUSDT": 119.0})
        self.assertEqual((s["transitions"], s["opened"], s["skipped_limit"], s["candidates"], s["tp_pos"]), (2, 1, 1, 2, 0.85))


class TurnoverAndRetarget(unittest.TestCase):
    def test_turnover_stored_and_targets_follow_param(self):
        import sqlite3
        import time
        from types import SimpleNamespace
        from polyagent.market.paper import PaperTrader, Params
        from polyagent.market.ranges import Range
        db = sqlite3.connect(":memory:")
        db.executescript("""CREATE TABLE paper_positions (symbol TEXT PRIMARY KEY, side INTEGER, entry REAL, entry_ts REAL,
          notional REAL, stop REAL, tp REAL, deadline REAL, lo REAL, hi REAL, fees REAL, funding REAL, last_check REAL);""")   # старая схема без turnover
        pt = PaperTrader(db, p=Params(tp_pos=0.5), notional=100, max_positions=3, log=lambda *a: None)
        r = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
        st = SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=110.0, funding=0.0, turnover24h=3.5e6), range=r, range_ts=time.time())
        now = time.time()
        pt.on_tick(st, now)
        st.last.last = 101.0
        pt.on_tick(st, now + 5)
        pos = pt.positions["AUSDT"]
        self.assertEqual((pos.tp, pos.turnover), (110.0, 3.5e6))                 # цель в середине, оборот записан
        self.assertEqual(db.execute("SELECT turnover FROM paper_positions").fetchone()[0], 3.5e6)
        logs = []
        pt2 = PaperTrader(db, p=Params(tp_pos=0.85), notional=100, max_positions=3, log=logs.append)   # «рестарт» с новой целью
        self.assertAlmostEqual(pt2.positions["AUSDT"].tp, 117.0)                 # открытая позиция подтянулась к 0.85
        self.assertTrue(any("цель 110" in m for m in logs))
        self.assertEqual(db.execute("SELECT tp FROM paper_positions").fetchone()[0], 117.0)
        pt2.on_tick(SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=118.0, funding=0.0, turnover24h=3.5e6), range=r, range_ts=time.time()), now + 10)
        self.assertEqual(pt2.trades[-1].reason, "tp")
        self.assertEqual(pt2.trades[-1].turnover, 3.5e6)                          # и в сделке оборот есть
