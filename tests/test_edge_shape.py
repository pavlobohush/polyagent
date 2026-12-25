"""Метки формы входа у ренж-скальпа (23.11.2026, автор): монета, подход к уровню, глубина снятия. Книга берёт всё, метки пишутся в снимок сделки, итог — по ним;
прошлым сделкам метки дописываются файлом при старте."""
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
from polyagent.market.ctx_patch import REQUEST, apply_patch  # noqa: E402
from polyagent.market.journal import edge_of, edge_stats  # noqa: E402
from polyagent.market.paper import Costs, trade_row  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.range_scalp import EdgeParams, EdgeSweeps, ShapeParams, edge_shape, shape_text  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=200, top_touches=4, bot_touches=4, inside=0.97, drift=0.0)


def hours(closes):
    return [Bar(T0 - (len(closes) - i) * H, c, c, c, c, 1, 1e6) for i, c in enumerate(closes)]


class Shape(unittest.TestCase):
    def test_coin_class_by_hourly_atr(self):
        b = hours([100.0] * 8)
        self.assertEqual(edge_shape(100.0, 100.2, 100.0, b, 1.3)["coin"], "quiet")       # ATR 1.3% цены
        self.assertEqual(edge_shape(100.0, 100.2, 100.0, b, 1.5)["coin"], "mid")
        self.assertEqual(edge_shape(100.0, 100.2, 100.0, b, 1.9)["coin"], "wild")
        self.assertEqual(edge_shape(100.0, 100.2, 100.0, b, 1.3, p=ShapeParams(atr_quiet=0.01))["coin"], "mid")

    def test_approach_by_distance_of_six_hourly_closes(self):
        atr = 2.0                                                                        # 2% цены 100
        near = hours([90.0] * 4 + [99.0, 99.2, 99.5, 99.0, 98.8, 99.4])                  # шесть закрытий в среднем 0.85% от уровня 100 — 0.43 ATR
        mid = hours([98.0] * 10)                                                         # 2% — 1.0 ATR
        far = hours([97.0] * 10)                                                         # 3% — 1.5 ATR
        self.assertEqual(edge_shape(100.0, 100.3, 99.9, near, atr)["appr"], "creep")
        self.assertEqual(edge_shape(100.0, 100.3, 99.9, mid, atr)["appr"], "normal")
        self.assertEqual(edge_shape(100.0, 100.3, 99.9, far, atr)["appr"], "afar")
        low = edge_shape(100.0, 99.7, 100.1, hours([101.0] * 10), atr)                    # снят лой: то же по модулю
        self.assertEqual((low["appr"], round(low["dist"], 2)), ("creep", 0.5))

    def test_sweep_depth_and_numbers(self):
        b = hours([99.0] * 8)
        e = edge_shape(100.0, 100.5, 99.9, b, 2.0, dur=95.4)                              # вынос 0.5% при ATR 2% — 0.25 ATR
        self.assertEqual((e["sweep"], e["depth"], e["dur"], e["atr"]), ("shallow", 0.25, 95, 0.02002))
        self.assertEqual(edge_shape(100.0, 100.8, 99.9, b, 2.0)["sweep"], "deep")        # 0.8% — 0.4 ATR
        self.assertEqual(shape_text(e), "бурная монета, ползучий подход, мелкое снятие")
        self.assertEqual(shape_text(None), "")

    def test_no_labels_without_data(self):
        b = hours([99.0] * 8)
        self.assertIsNone(edge_shape(100.0, 100.5, 99.9, b[:5], 2.0))                     # меньше шести закрытых часов
        self.assertIsNone(edge_shape(100.0, 100.5, 99.9, b, None))                        # ATR неизвестен
        self.assertIsNone(edge_shape(0.0, 100.5, 99.9, b, 2.0))

    def test_detector_reports_how_long_the_price_stayed_beyond_the_level(self):
        det = EdgeSweeps(EdgeParams())
        b = [Bar(T0 - (8 - i) * H, 110, 118.0, 102.0, 110, 1, 1e6) for i in range(8)] + [Bar(T0, 110, 110, 110, 110, 1, 1e6)]
        sig = None
        for i, p in enumerate((117.0, 118.4, 118.6, 118.3, 117.8)):                       # за уровнем с 10-й по 40-ю секунду
            sig = det.on_tick("AUSDT", p, T0 + i * 10, R, True, b) or sig
        self.assertEqual((sig["side"], sig["level"], sig["ext"], sig["dur"]), (-1, 118.0, 118.6, 30.0))


class Stats(unittest.TestCase):
    def trade(self, side, pnl, edge, risk=3.0):
        return SimpleNamespace(side=side, pnl=pnl, risk=risk, ctx=json.dumps({"for": [], "edge": edge}) if edge else "")

    def test_edge_of_reads_only_labelled_snapshots(self):
        self.assertEqual(edge_of('{"edge":{"coin":"quiet","appr":"creep","sweep":"deep"}}')["appr"], "creep")
        for bad in ("", "не json", '{"edge":{"coin":"unknown"}}', '{"pump":{"shape":"creep"}}', "[]"):
            self.assertIsNone(edge_of(bad))

    def test_totals_by_label_side_and_groups(self):
        q = {"coin": "quiet", "appr": "creep", "sweep": "shallow"}
        w = {"coin": "wild", "appr": "afar", "sweep": "deep"}
        trades = [self.trade(-1, 3.0, q), self.trade(-1, -1.5, q), self.trade(-1, -3.0, w), self.trade(1, 1.5, w), self.trade(1, -3.0, q), self.trade(1, 9.0, None)]
        s = edge_stats(trades, [{"side": "short", "pnl": 0.5, "edge": q}, {"side": "long", "pnl": -0.2, "edge": None}])
        self.assertEqual((s["total"], s["labelled"]), (6, 5))
        c = s["rows"]["coin"]["quiet"]["S"]
        self.assertEqual((c["n"], c["pnl"], c["wins"], c["r"], c["open"], c["open_pnl"]), (2, 1.5, 1, 0.5, 1, 0.5))
        self.assertEqual(s["rows"]["appr"]["afar"]["L"]["n"], 1)
        self.assertEqual(s["rows"]["sweep"]["deep"]["S"]["pnl"], -3.0)
        g = s["groups"]
        self.assertEqual((g["short_good"]["n"], g["short_rest"]["n"], g["long_good"]["n"], g["long_rest"]["n"]), (2, 1, 1, 1))
        self.assertEqual((g["short_good"]["open"], g["long_good"]["pnl"]), (1, 1.5))


class Book(unittest.TestCase):
    def scanner(self, db):
        skips = []
        journal = SimpleNamespace(skip=lambda *a, **k: skips.append((a, k)), cards=lambda sym, exclude="": [],
                                  snapshot=lambda sym, side, price, now, exclude="", extra=None: json.dumps({"for": [], "against": [], **(extra or {})}))
        self.skips = skips
        sc = Scanner.__new__(Scanner)
        sc.log, sc.paper, sc.paper_multi = QUIET, None, None
        sc.paper_rscalp = PaperScalp(db, ScalpParams(setups={}, min_turnover=0), Costs(), log=QUIET, prefix="paper_rscalp", title="ренж-скальп", journal=journal)
        sc.edge_sweeps = EdgeSweeps(EdgeParams())
        return sc

    def test_entry_gets_labels_in_the_snapshot_and_in_rows(self):
        db = sqlite3.connect(":memory:")
        sc = self.scanner(db)
        b = [Bar(T0 - (30 - i) * H, 110, 111, 109, 110, 1, 1e6) for i in range(30)] + [Bar(T0, 110, 110, 110, 110, 1, 1e6)]
        b[-3] = Bar(b[-3].ts, 110, 118, 109, 110, 1, 1e6)                                 # локальный хай 118; ATR часа около 2.5% цены
        st = SimpleNamespace(symbol="AUSDT", range=R, bars=b)
        for i, p in enumerate((117.0, 118.4, 117.8)):
            sc._edge_sweep(st, SimpleNamespace(last=p, turnover24h=1e6), T0 + i * 10)
        pos = sc.paper_rscalp.positions["AUSDT"]
        e = edge_of(pos.ctx)
        self.assertEqual((e["coin"], e["appr"], e["sweep"], e["dur"]), ("wild", "afar", "shallow", 10))   # закрытия 110 при уровне 118 — далеко
        row = sc.paper_rscalp.summary({"AUSDT": 117.0})["open"][0]
        self.assertEqual(row["edge"]["coin"], "wild")
        sc.paper_rscalp.on_tick("AUSDT", 90.0, 0.0, T0 + 600)                             # цель
        t = sc.paper_rscalp.trades[-1]
        self.assertEqual(trade_row(t)["edge"]["appr"], "afar")
        s = edge_stats(sc.paper_rscalp.trades, [])
        self.assertEqual((s["labelled"], s["rows"]["coin"]["wild"]["S"]["n"], s["groups"]["short_rest"]["n"]), (1, 1, 1))
        again = PaperScalp(db, ScalpParams(setups={}, min_turnover=0), Costs(), log=QUIET, prefix="paper_rscalp", title="ренж-скальп")
        self.assertEqual(edge_of(again.trades[-1].ctx)["sweep"], "shallow")               # метки переживают перезапуск

    def test_skipped_signal_keeps_the_labels_too(self):
        sc = self.scanner(sqlite3.connect(":memory:"))
        sc.paper_rscalp.p.min_turnover = 5e6                                              # монета тоньше порога — сигнал уходит в журнал пропусков
        b = [Bar(T0 - (30 - i) * H, 110, 111, 109, 110, 1, 1e6) for i in range(30)] + [Bar(T0, 110, 110, 110, 110, 1, 1e6)]
        b[-3] = Bar(b[-3].ts, 110, 118, 109, 110, 1, 1e6)
        st = SimpleNamespace(symbol="AUSDT", range=R, bars=b)
        for i, p in enumerate((117.0, 118.4, 117.8)):
            sc._edge_sweep(st, SimpleNamespace(last=p, turnover24h=1e6), T0 + i * 10)
        self.assertEqual(sc.paper_rscalp.positions, {})
        a, kw = self.skips[0]
        self.assertEqual((a[5], kw["extra"]["edge"]["coin"], kw["extra"]["turnover"]), ("thin", "wild", 1e6))


class Backfill(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        b = PaperScalp(self.db, ScalpParams(setups={}, min_turnover=0), Costs(), log=QUIET, prefix="paper_rscalp", title="ренж-скальп")
        b.on_signal("AUSDT", "снят хай у верха коридора", -1, 100.0, T0, atr=2.0, turnover=5e6)
        b.on_tick("AUSDT", 96.9, 0.0, T0 + 600)
        b.on_signal("BUSDT", "снят лой у низа коридора", 1, 50.0, T0 + 700, atr=1.0, turnover=5e6)
        self.db.execute("UPDATE paper_rscalp_trades SET ctx = ?", (json.dumps({"for": ["лента"], "against": []}),))
        self.db.commit()
        self.tid, self.tts = self.db.execute("SELECT id, entry_ts FROM paper_rscalp_trades").fetchone()
        self.pts = self.db.execute("SELECT entry_ts FROM paper_rscalp_positions").fetchone()[0]
        self.dir = Path(tempfile.mkdtemp())
        self.edge = {"coin": "quiet", "appr": "creep", "sweep": "shallow", "bf": 1}

    def request(self, **over):
        d = {"key": "edge", "trades": [{"table": "paper_rscalp_trades", "id": self.tid, "symbol": "AUSDT", "entry_ts": self.tts, "value": self.edge}],
             "positions": [{"table": "paper_rscalp_positions", "symbol": "BUSDT", "entry_ts": self.pts, "value": {**self.edge, "coin": "wild"}}]}
        d.update(over)
        f = self.dir / REQUEST
        f.write_text(json.dumps(d), encoding="utf-8")
        return f

    def test_labels_are_added_once_and_the_rest_of_the_snapshot_stays(self):
        res = apply_patch(self.db, self.request())
        self.assertEqual((res["trades"], res["positions"], res["skipped"]), (1, 1, 0))
        ctx = json.loads(self.db.execute("SELECT ctx FROM paper_rscalp_trades").fetchone()[0])
        self.assertEqual((ctx["for"], ctx["edge"]["appr"], ctx["edge"]["bf"]), (["лента"], "creep", 1))
        self.assertEqual(edge_of(self.db.execute("SELECT ctx FROM paper_rscalp_positions").fetchone()[0])["coin"], "wild")   # пустой снимок — создаётся
        pnl = self.db.execute("SELECT pnl, funding FROM paper_rscalp_trades").fetchone()
        res = apply_patch(self.db, self.request(trades=[{"table": "paper_rscalp_trades", "id": self.tid, "symbol": "AUSDT", "entry_ts": self.tts,
                                                         "value": {"coin": "wild"}}], positions=[]))
        self.assertEqual((res["trades"], res["skipped"]), (0, 1))                         # метка уже есть — не затираем
        self.assertEqual(edge_of(self.db.execute("SELECT ctx FROM paper_rscalp_trades").fetchone()[0])["coin"], "quiet")
        self.assertEqual(self.db.execute("SELECT pnl, funding FROM paper_rscalp_trades").fetchone(), pnl)   # деньги не тронуты

    def test_foreign_rows_and_tables_are_skipped_and_errors_roll_back(self):
        bad = self.request(trades=[{"table": "paper_rscalp_trades", "id": self.tid, "symbol": "OTHERUSDT", "entry_ts": self.tts, "value": self.edge},
                                   {"table": "sqlite_master", "id": 1, "symbol": "X", "entry_ts": 0, "value": 1}], positions=[])
        self.assertEqual(apply_patch(self.db, bad)["skipped"], 2)
        broken = self.request(trades=[{"table": "paper_rscalp_trades", "id": self.tid, "symbol": "AUSDT", "entry_ts": self.tts, "value": self.edge},
                                      {"table": "paper_rscalp_trades", "id": self.tid}])
        with self.assertRaises(KeyError):
            apply_patch(self.db, broken)
        self.assertIsNone(edge_of(self.db.execute("SELECT ctx FROM paper_rscalp_trades").fetchone()[0]))

    def test_scanner_applies_the_request_before_loading_books(self):
        logs = []
        s = Scanner.__new__(Scanner)
        s.db, s.log = self.db, logs.append
        old = config.DATA_DIR
        config.DATA_DIR = self.dir
        try:
            self.request()
            s._ctx_patch_if_requested()
            self.assertTrue((self.dir / REQUEST).with_suffix(".done").exists())
            self.assertTrue(any("дописано поле «edge»" in x for x in logs))
            (self.dir / REQUEST).write_text("не json", encoding="utf-8")
            s._ctx_patch_if_requested()
            self.assertTrue((self.dir / REQUEST).with_suffix(".failed").exists())
        finally:
            config.DATA_DIR = old


if __name__ == "__main__":
    unittest.main()
