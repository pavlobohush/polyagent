"""Журнал входов и пропусков (11.11): снимок признаков в каждой сделке, таблица пропусков, счёт подтверждений."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.journal import Journal, conf_of, conf_stats, entry_context, verdict  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.paper_archive import archive_and_reset  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)


def sweep_bars():
    """42 закрытых часа у 100 с двумя равными хаями на 105, затем час с хаем 102 и текущий час с хаем 106 (снятие)."""
    out = []
    for i in range(42):
        h = 105.0 if i in (10, 20) else 100.4
        out.append(Bar(T0 - (43 - i) * H, 100.0, h, 99.6, 100.0, 1.0, 1e6))
    out.append(Bar(T0 - H, 100.0, 102.0, 99.8, 101.5, 1.0, 1e6))          # последний закрытый час
    out.append(Bar(T0, 101.5, 106.0, 101.0, 104.0, 1.0, 1e6))             # текущий: вынос над 105
    return out


def oi_jump(bars, at=30, grow=1.5):
    """OI по часам: ровный, со скачком в свечу `at` (новые позиции открыты по 100 — их ликвидации лежат выше)."""
    return [(b.ts, 1000.0 * (grow if i > at else 1.0)) for i, b in enumerate(bars)]


class Context(unittest.TestCase):
    def test_levels_stops_and_cards_for_a_short_after_a_sweep(self):
        bars = sweep_bars()
        ctx = entry_context(bars, oi_jump(bars), 0.0, None, 104.0, -1, T0 + 600,
                            cards=[("Ложный пробой вверх", -1, 8.0), ("Снят хай", -1, 7.0)], flow=[], exclude="Ложный пробой вверх")
        self.assertEqual(ctx["liq"]["taken"], 3)                      # плечи 100, 50 и 25 от входа по 100: 100.6, 101.6, 103.6
        self.assertGreater(ctx["liq"]["ahead"], 0)                    # плечо 10 (109.6) ещё впереди
        self.assertEqual(ctx["stops"], 2)                             # сняты равные хаи на 105
        self.assertEqual(ctx["cards"], [["Снят хай", -1, 7.0]])       # карточка-вход не считается
        self.assertEqual(ctx["tape"], {"to": 0, "back": 0, "cascade": 0})
        self.assertEqual((ctx["for"], ctx["against"]), (["карточка", "ликвидации", "стопы"], []))
        long = entry_context(bars, oi_jump(bars), 0.0, None, 104.0, 1, T0 + 600, cards=[("Снят хай", -1, 7.0)])
        self.assertEqual((long["liq"]["taken"], long["stops"], long["for"], long["against"]), (0, 0, [], ["встречная карточка"]))
        self.assertNotIn("tape", long)                                # ленты нет — «выносов не было» не утверждаем

    def test_positioning_and_tape(self):
        bars = [Bar(T0 - (40 - i) * H, 100 + i * 0.5, 100.8 + i * 0.5, 99.7 + i * 0.5, 100.5 + i * 0.5, 1.0, 1e6) for i in range(41)]   # ровный рост, +1.7% за 4 ч
        oi = [(b.ts, 1000.0 + 20.0 * i) for i, b in enumerate(bars)]                                                                     # и OI растёт
        flow = [(T0 - 200, "flow:burst", "buy"), (T0 - 100, "flow:burst", "sell"), (T0 - 2000, "flow:burst", "buy"),
                (T0 - 1800, "flow:liq_cascade", "short")]
        ctx = entry_context(bars, oi, 0.0005, None, bars[-1].c, -1, T0, flow=flow)
        self.assertIn("longs_building", ctx["pos"])
        self.assertIn("funding_high", ctx["pos"])
        self.assertEqual(ctx["tape"], {"to": 1, "back": 1, "cascade": 1})
        self.assertEqual((ctx["for"], ctx["against"]), (["позиции", "лента"], ["позиции"]))    # лонги платят — за, рост на растущем OI — против
        self.assertAlmostEqual(ctx["oi4"], oi[-1][1] / oi[-5][1] - 1, places=4)
        self.assertGreater(ctx["run"], 0)

    def test_short_history_and_garbage_do_not_break_the_snapshot(self):
        ctx = entry_context([SimpleNamespace(h=1, l=1, c=1)] * 5, None, None, None, 1.0, 1, T0)
        self.assertEqual((ctx["for"], ctx["against"], ctx["pos"], ctx["cards"]), ([], [], [], []))
        self.assertNotIn("liq", ctx)
        self.assertEqual(verdict({}), ([], []))
        self.assertIsNone(conf_of(""))
        self.assertIsNone(conf_of("не json"))
        self.assertIsNone(conf_of('{"run":0.1}'))                     # снимок без счёта подтверждений


def journal(bars=None, oi=None, cards=(), bursts=()):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, kind TEXT, detail TEXT, data TEXT)")
    db.execute("CREATE TABLE setups (id INTEGER PRIMARY KEY, symbol TEXT, name TEXT, bias INTEGER, score REAL, active INTEGER)")
    db.executemany("INSERT INTO setups(symbol, name, bias, score, active) VALUES (?,?,?,?,1)", cards)
    db.executemany("INSERT INTO alerts(ts, symbol, kind, data) VALUES (?,?,?,?)", bursts)
    bars = bars or sweep_bars()
    st = SimpleNamespace(bars=bars, oi_hist=oi or oi_jump(bars), buy_ratio=None, last=SimpleNamespace(funding=0.0))
    return db, Journal(db, lambda s: st, log=QUIET)


class Books(unittest.TestCase):
    def test_scalp_trade_carries_the_snapshot_through_close_and_restart(self):
        db, j = journal(cards=[("AUSDT", "Ложный пробой вверх", -1, 8.0), ("AUSDT", "Снят хай", -1, 7.0)],
                        bursts=[(T0 + 300, "AUSDT", "flow:burst", json.dumps({"side": "Buy"})), (T0 - 9000, "BUSDT", "flow:burst", "{}")])
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)
        pos = s.on_card("AUSDT", "Ложный пробой вверх", -1, 8.0, 104.0, T0 + 600, atr=2.0, turnover=5e6)
        ctx = json.loads(pos.ctx)
        self.assertEqual(ctx["for"], ["карточка", "ликвидации", "стопы", "лента"])
        self.assertEqual(s.summary({})["open"][0]["conf"], {"for": ["карточка", "ликвидации", "стопы", "лента"], "against": []})
        s2 = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)                 # рестарт: снимок в базе
        self.assertEqual(s2.positions["AUSDT"].ctx, pos.ctx)
        s2.on_tick("AUSDT", s2.positions["AUSDT"].tp * 0.999, 0.0, T0 + 900)
        t = s2.trades[-1]
        self.assertEqual((t.reason, t.ctx), ("tp", pos.ctx))
        st = s2.summary({})
        self.assertEqual(st["closed"][0]["conf"]["for"], ctx["for"])
        self.assertEqual(st["by_conf"]["2+"]["n"], 1)
        self.assertGreater(st["by_conf"]["2+"]["pnl"], 0)
        self.assertEqual(db.execute("SELECT ctx FROM paper_scalp_trades").fetchone()[0], pos.ctx)

    def test_skips_are_logged_with_reason_and_snapshot(self):
        db, j = journal()
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j, prefix="paper_rscalp", title="ренж-скальп")
        self.assertIsNone(s.on_signal("AUSDT", "снят хай у верха коридора", -1, 104.0, T0 + 600, atr=18.0, turnover=5e6))      # бурная
        self.assertIsNone(s.on_signal("BUSDT", "снят хай у верха коридора", -1, 104.0, T0 + 600, atr=2.0, turnover=1e3))       # тонкая — пишем (с 12.11)
        self.assertIsNone(s.on_signal("BUSDT", "снят хай у верха коридора", -1, 104.5, T0 + 900, atr=2.0, turnover=1e3))       # тот же сигнал через 5 минут — не повторяем
        c = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)
        self.assertIsNone(c.on_card("CUSDT", "Ложный пробой вверх", -1, 8.0, 104.0, T0 + 600, atr=2.0, turnover=5e6, conflict="Снят лой ↑"))
        rows = [tuple(r) for r in db.execute("SELECT book, symbol, side, price, reason, setup FROM paper_skips ORDER BY id")]
        self.assertEqual(rows, [("rscalp", "AUSDT", -1, 104.0, "wild", "снят хай у верха коридора"),
                                ("rscalp", "BUSDT", -1, 104.0, "thin", "снят хай у верха коридора"),
                                ("scalp", "CUSDT", -1, 104.0, "conflict", "Ложный пробой вверх")])
        thin = json.loads(db.execute("SELECT ctx FROM paper_skips WHERE symbol='BUSDT'").fetchone()[0])
        self.assertEqual((thin["turnover"], thin["atr"]), (1e3, 2.0))                    # по обороту и ATR потом восстановим стоп и цель
        self.assertEqual(s.stats["thin"], 2)                                              # счётчик на дашборде считает оба раза
        self.assertIsNone(s.on_signal("BUSDT", "снят хай у верха коридора", -1, 104.0, T0 + 600 + 1800, atr=2.0, turnover=1e3))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_skips WHERE symbol='BUSDT'").fetchone()[0], 2)   # через полчаса — снова
        ctx = json.loads(db.execute("SELECT ctx FROM paper_skips WHERE symbol='AUSDT'").fetchone()[0])
        self.assertEqual(ctx["stops"], 2)

    def test_range_bot_and_setups_book(self):
        rally = [Bar(T0 - (31 - i) * H, 103 + 15.5 * max(0, i - 6) / 23, 103.2 + 15.5 * max(0, i - 6) / 23, 102.8 + 15.5 * max(0, i - 6) / 23,
                     103 + 15.5 * max(0, i - 5) / 23, 1.0, 1e6) for i in range(31)]
        db, j = journal(bars=rally, oi=[(b.ts, 1000.0) for b in rally])
        tick = lambda p: SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=p, funding=0.0, turnover24h=5e6), range=R, range_ts=T0, bars=rally)   # noqa: E731
        pt = PaperTrader(db, Params(), Costs(), log=QUIET, journal=j)
        pt.on_tick(tick(110.0), T0)
        pt.on_tick(tick(118.5), T0 + 5)                                                       # шорт против +15% за сутки — пропуск
        self.assertEqual([tuple(r) for r in db.execute("SELECT book, symbol, side, reason FROM paper_skips")], [("range", "AUSDT", -1, "run")])
        free = PaperTrader(sqlite3.connect(":memory:"), Params(max_run=0.0), Costs(), log=QUIET, journal=j)
        free.on_tick(tick(110.0), T0)
        free.on_tick(tick(118.5), T0 + 5)
        ctx = json.loads(free.positions["AUSDT"].ctx)
        self.assertGreater(ctx["run"], 0.10)
        self.assertEqual(free.summary({"AUSDT": 118.5})["open"][0]["conf"], {"for": ctx["for"], "against": ctx["against"]})
        b = PaperSetups(db, SetupParams(), Costs(), log=QUIET, journal=j)
        self.assertIsNone(b.on_setup("AUSDT", "Снят хай", -1, 8.0, 118.5, T0 + 10, atr=2.0, bars=rally))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_skips WHERE book='setups' AND reason='run' AND setup='Снят хай'").fetchone()[0], 1)
        long = b.on_setup("AUSDT", "Сходятся факторы", 1, 8.5, 118.5, T0 + 20, atr=2.0, bars=rally)
        self.assertLess(json.loads(long.ctx)["run"], 0)
        b.on_tick("AUSDT", long.tp * 1.001, 0.0, T0 + 600)
        self.assertEqual(b.trades[-1].ctx, long.ctx)
        self.assertIn("by_conf", b.summary({}))

    def test_books_work_without_a_journal_and_with_old_rows(self):
        db = sqlite3.connect(":memory:")
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET)
        pos = s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=2.0, turnover=5e6)
        self.assertEqual(pos.ctx, "")
        s.on_tick("AUSDT", pos.tp * 1.001, 0.0, T0 + 600)
        st = s.summary({})
        self.assertIsNone(st["closed"][0]["conf"])
        self.assertEqual(st["by_conf"], {})

    def test_conf_stats_buckets(self):
        mk = lambda f, a, pnl: SimpleNamespace(ctx=json.dumps({"for": f, "against": a}), pnl=pnl, risk=2.0)   # noqa: E731
        st = conf_stats([mk([], [], -1.0), mk([], ["позиции"], -2.0), mk(["стопы"], [], 1.0), mk(["стопы", "лента"], ["позиции"], 3.0),
                         SimpleNamespace(ctx="", pnl=9.0, risk=1.0)])
        self.assertEqual({k: (v["n"], v["pnl"], v["wins"]) for k, v in st.items()},
                         {"0": (2, -3.0, 0), "against": (1, -2.0, 0), "1": (1, 1.0, 1), "2+": (1, 3.0, 1)})
        self.assertAlmostEqual(st["2+"]["r"], 1.5)

    def test_skips_go_to_the_archive_and_start_from_zero(self):
        db, j = journal()
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)
        s.on_card("AUSDT", "Ложный пробой вверх", -1, 8.0, 104.0, T0 + 600, atr=18.0, turnover=5e6)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_skips").fetchone()[0], 1)
        with tempfile.TemporaryDirectory() as tmp:
            res = archive_and_reset(db, Path(tmp), now=T0 + 700)
            arc = sqlite3.connect(str(Path(res["dir"]) / "paper.db"))
            self.assertEqual(arc.execute("SELECT COUNT(*) FROM paper_skips").fetchone()[0], 1)
            arc.close()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_skips").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
