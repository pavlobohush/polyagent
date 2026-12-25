"""Стороны по источникам мульти-бота (07.12.2026). 
У каждого источника (ренж, сетапы, скальп, ренж-скальп) свои кнопки «лонги» и «шорты», отдельная пара — у реального счёта
скальпа. По умолчанию всё включено. Ни одна заявка никуда не уходит: биржи в тестах подставные."""
import json
import sqlite3
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.direction import LIVE_SCALP, SRC_KEY, DirectionSwitch, SourceSides  # noqa: E402
from polyagent.market.multibot import SIDE_OFF, SOURCES, MultiBot  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_scalp import ScalpParams  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

try:
    from test_live_scalp import armed_scalp, scalp, sjob
    from test_multibot import FLAT, NONE, T0
except ImportError:
    from tests.test_live_scalp import armed_scalp, scalp, sjob
    from tests.test_multibot import FLAT, NONE, T0

ALL = tuple(SOURCES) + (LIVE_SCALP,)
ON = {"long": True, "short": True, "since": None}
HIGH, LOW = "снят хай у верха коридора", "снят лой у низа коридора"


class Switch(unittest.TestCase):
    def test_everything_is_on_until_a_button_is_pressed(self):
        sw = SourceSides(sqlite3.connect(":memory:"), ALL)
        self.assertEqual(sw.state(), {s: ON for s in ALL})
        self.assertFalse(any(sw.blocked(s, side) for s in ALL for side in (1, -1)))
        self.assertEqual((sw.any_off(), sw.text(), sw.unread), (False, "все стороны включены", False))

    def test_one_side_of_one_source_and_restart(self):
        db = sqlite3.connect(":memory:")
        sw = SourceSides(db, ALL)
        self.assertEqual(sw.set("rscalp", short=False, now=T0), {"long": True, "short": False, "since": T0})
        self.assertEqual([sw.blocked("rscalp", -1), sw.blocked("rscalp", 1), sw.blocked("scalp", -1), sw.blocked(LIVE_SCALP, -1)], [True, False, False, False])
        again = SourceSides(db, ALL)                                              # «после перезапуска»
        self.assertEqual(again.state()["rscalp"], {"long": True, "short": False, "since": T0})
        self.assertEqual(again.state()["range"], ON)
        again.set(LIVE_SCALP, short=False, now=T0 + 60)                           # None для лонгов — не менять
        again.set("rscalp", long=False, now=T0 + 90)
        self.assertEqual(again.text({**SOURCES, LIVE_SCALP: "реальный счёт скальпа"}),
                         "ренж-скальп — лонги и шорты выключены; реальный счёт скальпа — шорты выключены")
        last = SourceSides(db, ALL)
        self.assertEqual(last.set("rscalp", long=True, short=True, now=T0 + 120), {"long": True, "short": True, "since": T0 + 120})
        self.assertEqual(SourceSides(db, ALL).state()[LIVE_SCALP], {"long": True, "short": False, "since": T0 + 60})   # чужую строку не тронули

    def test_same_value_does_not_touch_the_time(self):
        sw = SourceSides(sqlite3.connect(":memory:"), ALL)
        sw.set("scalp", short=False, now=T0)
        self.assertEqual(sw.set("scalp", short=False, now=T0 + 500)["since"], T0)

    def test_unknown_source(self):
        sw = SourceSides(sqlite3.connect(":memory:"), ALL)
        with self.assertRaises(KeyError):
            sw.set("pump", short=False)
        self.assertFalse(sw.blocked("pump", -1))                                  # книги разгона этот переключатель не касается

    def test_saved_row_for_a_removed_source_is_ignored(self):
        db = sqlite3.connect(":memory:")
        SourceSides(db, ALL + ("old",)).set("old", short=False, now=T0)
        sw = SourceSides(db, ALL)
        self.assertEqual((sw.state(), sw.unread), ({s: ON for s in ALL}, False))

    def test_unreadable_state_opens_paper_and_closes_the_real_account(self):
        for bad in ("не json", "[]", '{"off": 5}', '{"x": 1}', '{"off": {"scalp": 7}}'):
            db, logs = sqlite3.connect(":memory:"), []
            db.execute("CREATE TABLE paper_meta (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO paper_meta VALUES (?, ?)", (SRC_KEY, bad))
            sw = SourceSides(db, ALL, log=logs.append)
            self.assertTrue(sw.unread, bad)
            self.assertFalse(any(sw.blocked(s, side) for s in SOURCES for side in (1, -1)), bad)       # бумага — как у общей кнопки
            self.assertEqual((sw.blocked(LIVE_SCALP, 1), sw.blocked(LIVE_SCALP, -1)), (True, True), bad)   # настоящих сделок не будет
            self.assertEqual(len(logs), 1)
            self.assertIn("ВЫКЛЮЧЕНЫ", logs[0])
            sw.set(LIVE_SCALP, long=True, short=True, now=T0)                        # автор нажал кнопки — состояние снова читается
            self.assertEqual((sw.unread, SourceSides(db, ALL).state()[LIVE_SCALP]), (False, {"long": True, "short": True, "since": T0}))

    def test_without_a_database_it_still_works(self):
        sw = SourceSides(None, ALL)
        sw.set("range", long=False, now=T0)
        self.assertTrue(sw.blocked("range", 1))


class Bot(unittest.TestCase):
    def setUp(self):
        self.skips, self.logs = [], []
        self.journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: json.dumps(kw.get("extra") or {}),
                                       cards=lambda sym, exclude="": [])
        self.db = sqlite3.connect(":memory:")
        self.sw = SourceSides(self.db, ALL)

    def bot(self, sides=True, filters=None):
        b = MultiBot(self.db, NONE if filters is None else {**NONE, **filters}, {"source": "тест"},
                     scalp_p=ScalpParams(setups={"Ложный пробой вниз": 1, "Ложный пробой вверх": -1}), c=Costs(), log=self.logs.append, journal=self.journal)
        if sides:
            b.sides = self.sw
        return b

    def edge(self, b, sym, side, now=T0):
        return b.on_edge(sym, HIGH if side < 0 else LOW, side, 118.5 if side < 0 else 101.5, now, atr=2.0, turnover=5e6, bars=FLAT)

    def test_only_that_side_of_that_source_is_skipped(self):
        b = self.bot()
        self.sw.set("rscalp", short=False, now=T0)
        self.assertIsNone(self.edge(b, "AUSDT", -1))                                 # шорт ренж-скальпа — сторона выключена
        (a, kw), = self.skips
        self.assertEqual((a[0], a[1], a[2], a[5], a[6], kw["extra"]["src"]), ("multi", "AUSDT", -1, SIDE_OFF, f"ренж-скальп: {HIGH}", "rscalp"))
        self.assertEqual((b.positions, b.fstats["rscalp"][SIDE_OFF]), ({}, 1))
        self.assertTrue(any("пропуск: сторона источника выключена кнопкой" in x for x in self.logs))
        self.assertEqual(self.edge(b, "BUSDT", 1).side, 1)                           # лонг того же источника берётся
        self.assertEqual(b.on_card("CUSDT", "Ложный пробой вверх", -1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT).side, -1)   # шорт другого источника
        self.assertEqual(b.on_setup("DUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT).side, -1)
        self.assertEqual(b.summary({})["filter_names"][SIDE_OFF], "сторона источника выключена кнопкой")

    def test_repeat_is_journaled_once_per_half_hour(self):
        b = self.bot()
        self.sw.set("rscalp", short=False, now=T0)
        for dt in (0, 300, 1700):
            self.assertIsNone(self.edge(b, "AUSDT", -1, T0 + dt))
        self.assertEqual((len(self.skips), b.fstats["rscalp"][SIDE_OFF]), (1, 3))
        self.edge(b, "AUSDT", -1, T0 + 1900)
        self.assertEqual(len(self.skips), 2)

    def test_open_position_is_kept_and_the_side_comes_back(self):
        b = self.bot()
        held = self.edge(b, "HUSDT", -1)                                             # шорт открыт до выключения
        self.sw.set("rscalp", short=False, now=T0 + 60)
        self.assertIsNone(self.edge(b, "AUSDT", -1, T0 + 100))
        b.on_tick("HUSDT", held.tp * 0.999, 0.0, T0 + 900)                           # открытый шорт сопровождается: цель взята
        self.assertEqual((b.trades[-1].symbol, b.trades[-1].reason), ("HUSDT", "tp"))
        self.sw.set("rscalp", short=True, now=T0 + 1000)                             # включили обратно
        self.assertEqual(self.edge(b, "AUSDT", -1, T0 + 1100).side, -1)

    def test_every_source_has_its_own_switch(self):
        for src, call in (("range", None), ("setups", lambda b: b.on_setup("AUSDT", "Снят хай", -1, 8.0, 110.0, T0, atr=2.0, bars=FLAT)),
                          ("scalp", lambda b: b.on_card("AUSDT", "Ложный пробой вверх", -1, 6.0, 100.0, T0, atr=2.0, turnover=5e6, bars=FLAT)),
                          ("rscalp", lambda b: self.edge(b, "AUSDT", -1))):
            self.db, self.skips = sqlite3.connect(":memory:"), []
            self.sw = SourceSides(self.db, ALL)
            b = self.bot()
            if call is None:                                                         # ренж: вход цены из середины в зону у верха
                from polyagent.market.ranges import Range
                r = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
                st = lambda px: SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=px, funding=0.0, turnover24h=5e6), range=r, range_ts=T0, bars=FLAT)   # noqa: E731
                call = lambda b: (b.on_range(st(110.0), T0), b.prev_zone.update(AUSDT="middle"), b.on_range(st(118.5), T0 + 5))[-1]   # noqa: E731
            self.sw.set(src, short=False, now=T0)
            self.assertIsNone(call(b), src)
            self.assertEqual((self.skips[0][0][5], b.fstats[src][SIDE_OFF]), (SIDE_OFF, 1), src)
            self.sw.set(src, short=True, now=T0 + 1)
            self.assertEqual(call(b).side, -1, src)

    def test_common_button_comes_first_and_filters_still_work(self):
        b = self.bot()
        d = DirectionSwitch(self.db)
        b.direction = d
        d.set(short=False, now=T0)
        self.sw.set("rscalp", short=False, now=T0)
        self.assertIsNone(self.edge(b, "AUSDT", -1))
        self.assertEqual(self.skips[-1][0][5], "manual")                             # общая кнопка — прежняя причина
        d.set(short=True, now=T0 + 1)
        self.sw.set("rscalp", short=True, now=T0 + 1)
        thin = self.bot(filters={"rscalp": ["thin"]})
        self.assertIsNone(thin.on_edge("BUSDT", HIGH, -1, 118.5, T0 + 10, atr=2.0, turnover=1e6, bars=FLAT))
        self.assertEqual(self.skips[-1][0][5], "thin")                               # фильтры источника работают как раньше

    def test_without_a_switch_nothing_changes(self):
        b = self.bot(sides=False)
        self.assertIsNone(b.sides)
        self.assertEqual(self.edge(b, "AUSDT", -1).side, -1)
        self.assertEqual(self.skips, [])


def post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def scanner(db=None):
    sc = Scanner.__new__(Scanner)
    sc.logs = []
    sc.log, sc.lock = sc.logs.append, threading.Lock()
    if db is not None:
        sc.multi_sides = SourceSides(db, ALL)
    return sc


class Buttons(unittest.TestCase):
    def test_scanner_logs_only_real_changes(self):
        db = sqlite3.connect(":memory:")
        sc = scanner(db)
        r = sc.set_multi_sides("rscalp", short=False)
        self.assertEqual((r["ok"], r["source"], r["long"], r["short"]), (True, "rscalp", True, False))
        sc.set_multi_sides("rscalp", short=False)                                    # то же самое ещё раз — в логе одна строка
        self.assertEqual(len(sc.logs), 1)
        self.assertIn("стороны мульти-бота: ренж-скальп — шорты выключены", sc.logs[0])
        sc.set_multi_sides(LIVE_SCALP, short=False)
        self.assertIn("реальный счёт скальпа — шорты выключены", sc.logs[-1])
        self.assertEqual(scanner(db).multi_sides.state()["rscalp"]["short"], False)  # новый процесс читает то же состояние
        bad = sc.set_multi_sides("pump", short=False)
        self.assertEqual((bad["ok"], "нет такого источника" in bad["error"]), (False, True))
        self.assertEqual(scanner().set_multi_sides("rscalp", short=False)["ok"], False)   # мульти-бот не запущен — выключать нечего

    def test_dashboard_request(self):
        sc = scanner(sqlite3.connect(":memory:", check_same_thread=False))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sc, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, r = post(base, "/api/sides", {"source": "rscalp", "short": False})
            self.assertEqual((code, r["ok"], r["long"], r["short"]), (200, True, True, False))
            code, r = post(base, "/api/sides", {"source": "rscalp", "long": "выкл", "short": 0})   # не true/false — ничего не меняем
            self.assertEqual((r["long"], r["short"]), (True, False))
            code, r = post(base, "/api/sides", {"short": False})                     # без источника
            self.assertEqual((code, r["ok"]), (400, False))
            code, r = post(base, "/api/sides", {"source": "pump", "short": False})
            self.assertEqual((code, r["ok"]), (200, False))
            code, r = post(base, "/api/sides", {"source": LIVE_SCALP, "long": False})
            self.assertEqual((r["ok"], r["long"], r["short"]), (True, False, True))
            self.assertEqual(sc.multi_sides.state()["scalp"], ON)                    # соседние строки не задеты
        finally:
            srv.shutdown()


class RealAccount(unittest.TestCase):
    NOW = 1_800_000_000.0

    def wired(self):
        sc = scanner(sqlite3.connect(":memory:"))
        sc.api = SimpleNamespace(venue=lambda s: "bybit")
        sc.live_scalp = SimpleNamespace(got=[], submit=lambda *a, **k: sc.live_scalp.got.append((a, k)))
        return sc

    def pos(self, side):
        e = 0.1234
        return SimpleNamespace(symbol="AUSDT", side=side, entry=e, stop=e * (1 - 0.025 * side), tp=e * (1 + 0.02 * side), deadline=self.NOW + 24 * 3600,
                               setup="скальп: Ложный пробой вверх" if side < 0 else "скальп: Ложный пробой вниз")

    def test_scanner_marks_the_side_that_is_off_on_the_real_account(self):
        sc = self.wired()
        st = SimpleNamespace(last=SimpleNamespace(last=0.1234, funding=0.0, next_funding=0.0))
        sc._live_scalp_submit(self.pos(-1), st, self.NOW)
        self.assertNotIn("blocked", sc.live_scalp.got[-1][1])                        # кнопки не нажаты — как раньше
        sc.set_multi_sides(LIVE_SCALP, short=False)
        sc._live_scalp_submit(self.pos(-1), st, self.NOW)
        sc._live_scalp_submit(self.pos(1), st, self.NOW)
        (_, short), (_, long) = sc.live_scalp.got[-2:]
        self.assertEqual((short["side"], short["blocked"]), (-1, "шорты на реальном счёте выключены кнопкой"))
        self.assertEqual((long["side"], "blocked" in long), (1, False))
        sc.set_multi_sides("rscalp", long=False)                                     # чужой источник реальный счёт не трогает
        sc._live_scalp_submit(self.pos(1), st, self.NOW)
        self.assertNotIn("blocked", sc.live_scalp.got[-1][1])

    def test_block_does_not_send_a_blocked_signal(self):
        b = armed_scalp()
        v = b.real["binance"]
        b.submit("scalp", "AUSDT", "binance", 0.1234, time.time(), shape="Ложный пробой вверх", side=-1, sd=0.025, td=0.02, hold_h=24.0,
                 blocked="шорты на реальном счёте выключены кнопкой")
        job = b.q.get_nowait()
        self.assertEqual(job["blocked"], "шорты на реальном счёте выключены кнопкой")
        b._open(job)
        self.assertEqual((b.positions, v.calls, v.sides), ({}, [], []))              # ни подготовки монеты, ни заявки
        self.assertEqual((b.events[-1]["kind"], b.events[-1]["text"]), ("skip", "не вхожу: шорты на реальном счёте выключены кнопкой"))
        b.submit("scalp", "AUSDT", "binance", 0.1234, time.time(), shape="Ложный пробой вниз", side=1, sd=0.025, td=0.02, hold_h=24.0)
        job = b.q.get_nowait()
        self.assertEqual(job["blocked"], "")
        b._open(job)
        self.assertEqual(b.positions["AUSDT"].side, 1)                               # обычный сигнал проходит как раньше
        c = armed_scalp()
        c._open(sjob(side=-1))                                                       # задание без поля blocked (старого вида) тоже проходит
        self.assertEqual(c.positions["AUSDT"].side, -1)

    def test_whole_chain_through_the_block_thread(self):
        """Сканер → очередь блока → поток блока (пробный режим): выключенная сторона даёт пропуск в журнале блока, включённая — сделку."""
        def wait(cond):
            end = time.time() + 5
            while not cond() and time.time() < end:
                time.sleep(0.02)
            return cond()

        sc = self.wired()
        b = sc.live_scalp = scalp(mode="dry")
        stop = threading.Event()
        th = threading.Thread(target=b.run, args=(stop,), daemon=True)
        th.start()
        try:
            sc.set_multi_sides(LIVE_SCALP, short=False)
            st = SimpleNamespace(last=SimpleNamespace(last=0.1234, funding=0.0, next_funding=0.0))
            now = time.time()
            short, long = self.pos(-1), self.pos(1)
            short.deadline = long.deadline = now + 24 * 3600
            sc._live_scalp_submit(short, st, now)
            self.assertTrue(wait(lambda: any(e["kind"] == "skip" for e in b.events)))
            self.assertEqual((b.events[-1]["text"], b.positions), ("не вхожу: шорты на реальном счёте выключены кнопкой", {}))
            self.assertEqual([tuple(r) for r in b.db.execute("SELECT symbol, kind, text FROM live_scalp_events WHERE kind='skip'")],
                             [("AUSDT", "skip", "не вхожу: шорты на реальном счёте выключены кнопкой")])
            sc._live_scalp_submit(long, st, now)                                     # лонги включены — пробная сделка открывается
            self.assertTrue(wait(lambda: "AUSDT" in b.positions))
            self.assertEqual((b.positions["AUSDT"].side, b.positions["AUSDT"].mode), (1, "dry"))
        finally:
            stop.set()
            th.join(3)

    def test_start_line_says_which_sides_reach_the_account(self):
        sc = self.wired()
        self.assertEqual(sc._live_scalp_sides(), "лонги и шорты")
        sc.set_multi_sides(LIVE_SCALP, short=False)
        self.assertEqual(sc._live_scalp_sides(), "только лонги (вторая сторона выключена кнопкой)")
        sc.set_multi_sides(LIVE_SCALP, short=True)
        sc.set_multi_sides("scalp", long=False)                                      # источник «скальп» без лонгов — на счёт придут только шорты
        self.assertEqual(sc._live_scalp_sides(), "только шорты (вторая сторона выключена кнопкой)")
        sc.direction = DirectionSwitch(sqlite3.connect(":memory:"))
        sc.direction.set(short=False)                                                # общая кнопка
        self.assertEqual(sc._live_scalp_sides(), "обе стороны выключены кнопками")
        self.assertEqual(scanner()._live_scalp_sides(), "лонги и шорты")             # переключателей в процессе нет


if __name__ == "__main__":
    unittest.main()
