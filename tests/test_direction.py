"""Ручной переключатель сторон (15.11): кнопки «лонги» и «шорты» на дашборде выключают новые входы во всех книгах."""
import json
import sqlite3
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.direction import DirectionSwitch  # noqa: E402
from polyagent.market.journal import Journal  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader, Params  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

T0 = 1_800_000_000.0 // 3600 * 3600
H = 3600
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
BARS = [Bar(T0 - (40 - i) * H, 100.0, 100.4, 99.6, 100.0, 1.0, 1e6) for i in range(41)]


def journal():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, kind TEXT, detail TEXT, data TEXT)")
    db.execute("CREATE TABLE setups (id INTEGER PRIMARY KEY, symbol TEXT, name TEXT, bias INTEGER, score REAL, active INTEGER)")
    st = SimpleNamespace(bars=BARS, oi_hist=[(b.ts, 1000.0) for b in BARS], buy_ratio=None, last=SimpleNamespace(funding=0.0))
    return db, Journal(db, lambda s: st, log=QUIET)


def skips(db):
    return [tuple(r) for r in db.execute("SELECT book, symbol, side, reason, setup FROM paper_skips ORDER BY id")]


class Switch(unittest.TestCase):
    def test_both_sides_are_on_until_the_button_is_pressed(self):
        db = sqlite3.connect(":memory:")
        d = DirectionSwitch(db)
        self.assertEqual((d.state(), d.blocked(1), d.blocked(-1)), ({"long": True, "short": True, "since": None}, False, False))
        self.assertEqual(d.text(), "обе стороны включены")

    def test_state_survives_a_restart(self):
        db = sqlite3.connect(":memory:")
        d = DirectionSwitch(db)
        self.assertEqual(d.set(long=False, now=T0), {"long": False, "short": True, "since": T0})
        self.assertEqual((d.blocked(1), d.blocked(-1), d.text()), (True, False, "лонги выключены вручную"))
        again = DirectionSwitch(db)                                              # «после перезапуска»
        self.assertEqual(again.state(), {"long": False, "short": True, "since": T0})
        again.set(short=False, now=T0 + 60)                                      # None для лонгов — не менять
        self.assertEqual((again.state()["long"], again.state()["short"], again.text()), (False, False, "лонги и шорты выключены вручную"))
        self.assertEqual(DirectionSwitch(db).set(long=True, short=True, now=T0 + 120), {"long": True, "short": True, "since": T0 + 120})

    def test_same_value_does_not_touch_the_time(self):
        d = DirectionSwitch(sqlite3.connect(":memory:"))
        d.set(long=False, now=T0)
        self.assertEqual(d.set(long=False, now=T0 + 500)["since"], T0)


class Books(unittest.TestCase):
    def test_range_bot(self):
        db, j = journal()
        sw = DirectionSwitch(db)
        sw.set(long=False, now=T0)
        pt = PaperTrader(db, Params(max_run=0.0), Costs(), log=QUIET, journal=j)
        pt.direction = sw
        tick = lambda sym, p: SimpleNamespace(symbol=sym, last=SimpleNamespace(last=p, funding=0.0, turnover24h=5e6), range=R, range_ts=T0, bars=BARS)   # noqa: E731
        pt.on_tick(tick("AUSDT", 110.0), T0)
        pt.on_tick(tick("AUSDT", 101.5), T0 + 5)                                 # лонг от низа коридора — сторона выключена
        self.assertNotIn("AUSDT", pt.positions)
        self.assertEqual(skips(db), [("range", "AUSDT", 1, "manual", "")])
        ctx = json.loads(db.execute("SELECT ctx FROM paper_skips").fetchone()[0])
        self.assertEqual((ctx["lo"], ctx["hi"]), (100.0, 120.0))                 # по краям коридора потом восстановим стоп и цель
        pt.on_tick(tick("AUSDT", 110.0), T0 + 10)
        pt.on_tick(tick("AUSDT", 101.5), T0 + 15)                                # цена дрожит на границе — второй записи нет
        self.assertEqual((len(skips(db)), pt.stats["skipped_manual"]), (1, 1))
        pt.on_tick(tick("AUSDT", 110.0), T0 + 20)
        pt.on_tick(tick("AUSDT", 118.5), T0 + 25)                                # шорт от верха берётся как обычно
        self.assertEqual(pt.positions["AUSDT"].side, -1)
        sw.set(long=True, now=T0 + 30)                                           # включили обратно
        pt.on_tick(tick("BUSDT", 110.0), T0 + 40)
        pt.on_tick(tick("BUSDT", 101.5), T0 + 45)
        self.assertEqual(pt.positions["BUSDT"].side, 1)

    def test_scalp_books_and_open_positions(self):
        db, j = journal()
        sw = DirectionSwitch(db)
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)
        s.direction = sw
        held = s.on_card("HUSDT", "Ложный пробой вниз", 1, 8.0, 100.0, T0, atr=2.0, turnover=5e6)   # лонг открыт до выключения
        self.assertIsNotNone(held)
        sw.set(long=False, now=T0 + 60)
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 8.0, 100.0, T0 + 100, atr=2.0, turnover=5e6))
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 8.0, 100.2, T0 + 400, atr=2.0, turnover=5e6))   # та же карточка через пять минут
        self.assertEqual(skips(db), [("scalp", "AUSDT", 1, "manual", "Ложный пробой вниз")])
        self.assertEqual(s.stats["manual"], 2)
        self.assertIsNotNone(s.on_card("BUSDT", "Ложный пробой вверх", -1, 8.0, 100.0, T0 + 100, atr=2.0, turnover=5e6))   # шорты работают
        s.on_tick("HUSDT", held.tp * 1.001, 0.0, T0 + 900)                       # открытый лонг сопровождается: цель взята
        self.assertEqual((s.trades[-1].symbol, s.trades[-1].reason), ("HUSDT", "tp"))

    def test_pump_signal_keeps_its_snapshot_in_the_skip(self):
        db, j = journal()
        sw = DirectionSwitch(db)
        sw.set(short=False, now=T0)
        p = ScalpParams(setups={}, fixed_stop=0.25, fixed_tp=0.15, notional=100.0, risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0,
                        min_turnover=0.0, hold_h=72.0, cooldown_min=0.0, pressed_long=0.0, pressed_short=0.0)
        b = PaperScalp(db, p, Costs(), log=QUIET, journal=j, prefix="paper_pump", title="разгон")
        b.direction = sw
        self.assertIsNone(b.on_signal("CUSDT", "разгон тихой монеты", -1, 1.2, T0 + 5, turnover=9e6, extra={"pump": {"shape": "", "r24": 0.2, "mult": 10.0}}))
        self.assertEqual(skips(db), [("pump", "CUSDT", -1, "manual", "разгон тихой монеты")])
        self.assertEqual(json.loads(db.execute("SELECT ctx FROM paper_skips").fetchone()[0])["pump"]["r24"], 0.2)

    def test_setups_book_closes_on_the_opposite_card_but_does_not_flip(self):
        db, j = journal()
        sw = DirectionSwitch(db)
        sw.set(long=False, now=T0)
        b = PaperSetups(db, SetupParams(), Costs(), log=QUIET, journal=j)
        b.direction = sw
        self.assertIsNone(b.on_setup("AUSDT", "Снят лой", 1, 8.0, 100.0, T0, atr=2.0, bars=BARS))   # лонг по карточке — сторона выключена
        self.assertEqual(skips(db), [("setups", "AUSDT", 1, "manual", "Снят лой")])
        short = b.on_setup("AUSDT", "Снят хай", -1, 8.0, 100.0, T0 + 10, atr=2.0, bars=BARS)
        self.assertEqual(short.side, -1)
        self.assertIsNone(b.on_setup("AUSDT", "Сходятся факторы", 1, 8.5, 99.5, T0 + 2 * H, atr=2.0, bars=BARS))   # встречная карточка
        self.assertNotIn("AUSDT", b.positions)                                   # шорт закрыт, как и раньше...
        self.assertEqual(b.trades[-1].reason, "reverse")
        self.assertEqual(skips(db)[-1], ("setups", "AUSDT", 1, "manual", "Сходятся факторы"))   # ...а лонг не открыт и записан пропуском

    def test_without_a_switch_nothing_changes(self):
        db, j = journal()
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET, journal=j)
        self.assertIsNone(s.direction)
        self.assertIsNotNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 8.0, 100.0, T0, atr=2.0, turnover=5e6))


def post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


class Buttons(unittest.TestCase):
    def scanner(self, db=None):
        sc = Scanner.__new__(Scanner)
        sc.logs = []
        sc.log, sc.lock = sc.logs.append, threading.Lock()
        if db is not None:
            sc.direction = DirectionSwitch(db)
        return sc

    def test_scanner_switch_logs_only_real_changes(self):
        db = sqlite3.connect(":memory:")
        sc = self.scanner(db)
        r = sc.set_direction(long=False)
        self.assertEqual((r["ok"], r["long"], r["short"]), (True, False, True))
        sc.set_direction(long=False)                                             # то же самое ещё раз — в логе одна строка
        self.assertEqual(len(sc.logs), 1)
        self.assertIn("лонги выключены вручную", sc.logs[0])
        self.assertEqual(self.scanner(db).direction.state()["long"], False)      # новый процесс читает то же состояние
        self.assertEqual(self.scanner().set_direction(long=False)["ok"], False)  # бумажные книги не запущены — выключать нечего

    def test_dashboard_request(self):
        sc = self.scanner(sqlite3.connect(":memory:", check_same_thread=False))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sc, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, r = post(base, "/api/direction", {"short": False})
            self.assertEqual((code, r["ok"], r["long"], r["short"]), (200, True, True, False))
            code, r = post(base, "/api/direction", {"long": "выкл", "short": 0})   # не true/false — ничего не меняем
            self.assertEqual((r["long"], r["short"]), (True, False))
            code, r = post(base, "/api/direction", {"short": True})
            self.assertEqual((r["long"], r["short"]), (True, True))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
