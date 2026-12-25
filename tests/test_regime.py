"""Режим рынка в снимке сделки (17.11.2026): скрытая марковская модель по 4-часовым свечам BTC, только метка."""
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.journal import Journal  # noqa: E402
from polyagent.market.regime import Regime  # noqa: E402

H = 3600
T0 = 1_800_000_000 // (4 * H) * (4 * H)


def hourly(drift, wiggle, n=240, start=100.0, now=T0):
    """n закрытых часов: ход drift за час (доля), ширина свечи wiggle; последняя свеча — текущая, незакрытая."""
    out, p = [], start
    for i in range(n):
        c = p * (1 + drift)
        out.append(Bar(now - (n - i) * H, p, max(p, c) * (1 + wiggle), min(p, c) * (1 - wiggle), c, 1.0, 1e6))
        p = c
    out.append(Bar(now, p, p, p, p, 1.0, 0.0))
    return out


class Model(unittest.TestCase):
    def test_crash_quiet_and_chop_are_told_apart(self):
        r = Regime()
        crash = r.current(hourly(-0.004, 0.006), T0 + 60)
        quiet = r.current(hourly(0.0002, 0.0008), T0 + 60)
        self.assertEqual((crash["code"], quiet["code"]), ("down", "calm"))
        self.assertGreater(crash["p"], 0.8)
        self.assertEqual(crash["bar_ts"], T0)                        # режим — на закрытии последнего полного 4-часового бара

    def test_same_times_different_prices_are_not_mixed_up(self):
        """Кэш по времени бара не должен отдавать режим другого ряда с теми же временами (нашёл тест 17.11)."""
        r = Regime()
        self.assertEqual(r.current(hourly(-0.004, 0.006), T0 + 60)["code"], "down")
        self.assertEqual(r.current(hourly(0.0002, 0.0008), T0 + 60)["code"], "calm")

    def test_unclosed_hours_and_short_history(self):
        r = Regime()
        self.assertIsNone(r.current(hourly(0.0, 0.002, n=30), T0 + 60))   # меньше 12 полных 4-часовых баров
        bars = hourly(-0.004, 0.006)
        a = r.current(bars, T0 + 60)
        bars[-1] = Bar(T0, bars[-1].o, bars[-1].o * 1.5, bars[-1].l, bars[-1].o * 1.5, 1.0, 1e9)   # дикий незакрытый час
        self.assertEqual(r.current(bars, T0 + 60), a)                    # его не видно: бар ещё не закрыт

    def test_stationary_start(self):
        r = Regime()
        self.assertAlmostEqual(float(r.start.sum()), 1.0)
        self.assertTrue((r.start @ r.A - r.start < 1e-9).all())


class Snapshot(unittest.TestCase):
    def test_trade_snapshot_carries_the_regime(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, kind TEXT, detail TEXT, data TEXT)")
        db.execute("CREATE TABLE setups (id INTEGER PRIMARY KEY, symbol TEXT, name TEXT, bias INTEGER, score REAL, active INTEGER)")
        btc = SimpleNamespace(bars=hourly(-0.004, 0.006), oi_hist=[], buy_ratio=None, last=SimpleNamespace(funding=0.0))
        coin = SimpleNamespace(bars=hourly(0.0, 0.003), oi_hist=[], buy_ratio=None, last=SimpleNamespace(funding=0.0))
        j = Journal(db, lambda s: btc if s == "BTCUSDT" else coin, log=lambda *a: None)
        ctx = json.loads(j.snapshot("AUSDT", 1, 100.0, T0 + 60))
        self.assertEqual((ctx["regime"]["code"], ctx["regime"]["name"]), ("down", "падение"))
        j.skip("range", "AUSDT", 1, 100.0, T0 + 60, "run")                    # и в пропусках
        self.assertEqual(json.loads(db.execute("SELECT ctx FROM paper_skips").fetchone()[0])["regime"]["code"], "down")
        none = Journal(db, lambda s: coin if s != "BTCUSDT" else None, log=lambda *a: None)
        self.assertNotIn("regime", json.loads(none.snapshot("AUSDT", 1, 100.0, T0 + 60)))   # свечей BTC нет — снимок без режима


if __name__ == "__main__":
    unittest.main()
