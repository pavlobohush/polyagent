"""Ренж-скальп (11.11): вход прямо на снятии локального хая/лоя у края коридора, только в своей половине, без ожидания слома;
сопровождение, размер и выходы — как у скальп-бота, отдельная книга paper_rscalp_*."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_archive import archive_and_reset  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.range_scalp import EdgeParams, EdgeSweeps  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402

T0 = 1_800_000_000.0
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=200, top_touches=4, bot_touches=4, inside=0.97, drift=0.0)


def bars(local_hi, local_lo, n=8):
    """n закрытых часов с заданными экстремумами + текущая незакрытая свеча."""
    out = [Bar(T0 - (n - i) * H, 110, local_hi, local_lo, 110, 1, 1e6) for i in range(n)]
    return out + [Bar(T0, 110, 110, 110, 110, 1, 1e6)]


def feed(det, prices, start=T0, step=10, sym="AUSDT", b=None, rng=R, good=True):
    """Цены по тикам; возвращает первый сигнал (или None) и время, когда он пришёл."""
    b = b or bars(118.0, 102.0)
    for i, p in enumerate(prices):
        now = start + i * step
        sig = det.on_tick(sym, p, now, rng, good, b)
        if sig:
            return sig, now
    return None, None


class Detector(unittest.TestCase):
    def test_short_on_sweep_of_local_high_near_the_top(self):
        sig, _ = feed(EdgeSweeps(), [117.0, 118.2, 118.5, 118.3, 117.8])          # вынос над 118 (место 0.9) и возврат
        self.assertEqual((sig["side"], sig["level"], sig["ext"]), (-1, 118.0, 118.5))
        self.assertAlmostEqual(sig["place"], (117.8 - 100) / 20)

    def test_long_on_sweep_of_local_low_near_the_bottom(self):
        sig, _ = feed(EdgeSweeps(), [103.0, 101.8, 101.5, 102.4])
        self.assertEqual((sig["side"], sig["level"]), (1, 102.0))

    def test_sweep_in_the_middle_is_ignored(self):
        b = bars(112.0, 108.0)                                                    # локальные уровни посередине коридора
        self.assertEqual(feed(EdgeSweeps(), [111.0, 112.3, 111.5], b=b), (None, None))
        self.assertEqual(feed(EdgeSweeps(), [109.0, 107.8, 108.5], b=b, sym="B"), (None, None))

    def test_sweep_beyond_the_corridor_edge_counts_but_not_too_far(self):
        b = bars(121.0, 102.0)                                                    # локальный хай уже над коридором
        sig, _ = feed(EdgeSweeps(), [120.5, 121.5, 120.8], b=b)
        self.assertEqual(sig["side"], -1)
        self.assertGreater(sig["place"], 1.0)
        self.assertEqual(feed(EdgeSweeps(), [120.5, 124.0, 120.8], b=b, sym="B"), (None, None))   # вынос на 3.3% над краем — не ренж

    def test_no_return_within_30_minutes_is_a_breakout(self):
        det = EdgeSweeps()
        prices = [117.0] + [118.6] * 200 + [117.5]                                 # 33 минуты над уровнем, потом вернулись
        self.assertEqual(feed(det, prices), (None, None))
        sig, _ = feed(det, [118.5, 117.9], start=T0 + 3000)                       # новый вынос после возврата — снова ловим
        self.assertEqual(sig["side"], -1)

    def test_tiny_poke_below_delta_is_not_a_sweep(self):
        self.assertEqual(feed(EdgeSweeps(), [117.9, 118.05, 117.9]), (None, None))   # +0.04% — меньше 0.1%

    def test_lost_corridor_is_remembered_for_a_day(self):
        det = EdgeSweeps()
        feed(det, [110.0])                                                          # коридор запомнили
        sig, _ = feed(det, [118.4, 117.9], start=T0 + 3 * H, rng=None, good=False)  # детектор его потерял — снятие всё равно ловим
        self.assertEqual(sig["side"], -1)
        self.assertEqual(feed(det, [118.4, 117.9], start=T0 + 30 * H, rng=None, good=False), (None, None))   # прошли сутки
        self.assertEqual(feed(EdgeSweeps(), [118.4, 117.9], rng=R, good=False), (None, None))   # негодный коридор не берём


class Book(unittest.TestCase):
    def test_signal_opens_scalp_geometry_position_in_its_own_tables(self):
        db = sqlite3.connect(":memory:")
        scalp = PaperScalp(db, ScalpParams(), Costs(), log=QUIET)
        logs = []
        rs = PaperScalp(db, ScalpParams(setups={}, min_turnover=0), Costs(), log=logs.append, prefix="paper_rscalp", title="ренж-скальп")
        pos = rs.on_signal("AUSDT", "снят хай у верха коридора", -1, 117.8, T0, atr=1.8, turnover=1e5, note="уровень 118")
        self.assertEqual(pos.side, -1)
        self.assertAlmostEqual(pos.stop, pos.entry * (1 + 2 * 1.8 / 117.8))      # стоп 2 ATR (3.1%)
        self.assertAlmostEqual(pos.tp, pos.entry * (1 - 1.5 * 1.8 / 117.8))       # цель 1.5 ATR (2.3%)
        self.assertAlmostEqual(pos.risk, 3.0)
        self.assertIn("ренж-скальп", logs[-1])
        self.assertEqual(scalp.positions, {})                                     # скальп-книга не тронута
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_rscalp_positions").fetchone()[0], 1)
        rs.on_tick("AUSDT", pos.tp * 0.999, 0.0, T0 + 600)
        self.assertEqual(rs.trades[-1].reason, "tp")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_rscalp_trades").fetchone()[0], 1)
        rs2 = PaperScalp(db, ScalpParams(setups={}), Costs(), log=QUIET, prefix="paper_rscalp", title="ренж-скальп")   # рестарт
        self.assertEqual(len(rs2.trades), 1)
        self.assertIsNone(rs.on_card("BUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=2.0, turnover=5e6))   # карточки ему не нужны

    def test_archive_includes_the_fourth_book(self):
        import tempfile
        db = sqlite3.connect(":memory:")
        rs = PaperScalp(db, ScalpParams(setups={}, min_turnover=0), Costs(), log=QUIET, prefix="paper_rscalp", title="ренж-скальп")
        rs.on_signal("AUSDT", "снят лой у низа коридора", 1, 101.0, T0, atr=1.5)
        with tempfile.TemporaryDirectory() as d:
            res = archive_and_reset(db, Path(d), {"AUSDT": 101.5}, now=T0 + 60)
            self.assertEqual(res["books"]["rscalp"]["open"], 1)
            self.assertTrue((Path(res["dir"]) / "rscalp_open.csv").exists())
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_rscalp_positions").fetchone()[0], 0)


class ScannerWiring(unittest.TestCase):
    def test_edge_sweep_goes_to_the_range_scalp_book(self):
        from polyagent.market.scanner import Scanner
        sc = Scanner.__new__(Scanner)
        sc.log, sc.paper = QUIET, None
        sc.paper_rscalp = PaperScalp(sqlite3.connect(":memory:"), ScalpParams(setups={}, min_turnover=0), Costs(), log=QUIET,
                                     prefix="paper_rscalp", title="ренж-скальп")
        sc.edge_sweeps = EdgeSweeps(EdgeParams())
        b = [Bar(T0 - (30 - i) * H, 110, 111, 109, 110, 1, 1e6) for i in range(30)] + [Bar(T0, 110, 110, 110, 110, 1, 1e6)]
        b[-3] = Bar(b[-3].ts, 110, 118, 109, 110, 1, 1e6)                    # локальный хай 118 за 6 часов
        b[-5] = Bar(b[-5].ts, 110, 111, 102, 110, 1, 1e6)                    # и лой 102; ATR часа ≈ 3 (2.5% цены)
        st = SimpleNamespace(symbol="AUSDT", range=R, bars=b)
        for i, p in enumerate((117.0, 118.4, 117.8)):
            sc._edge_sweep(st, SimpleNamespace(last=p, turnover24h=1e6), T0 + i * 10)
        pos = sc.paper_rscalp.positions["AUSDT"]
        self.assertEqual((pos.side, pos.setup), (-1, "снят хай у верха коридора"))


if __name__ == "__main__":
    unittest.main()
