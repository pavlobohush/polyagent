"""Реальный счёт для ренж-скальпа мульти-бота (07.12.2026, автор): третий блок
рядом с разгоном и скальпом. Повторяет сделки мульти-бота от источника «ренж-скальп» (снятие хая или лоя у края коридора),
свои таблицы live_rscalp_*, своя кнопка «Торговля» и свои кнопки сторон; по умолчанию пробный режим."""
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market import live_pump as lp  # noqa: E402
from polyagent.market.direction import LIVE_KEYS, LIVE_RSCALP, LIVE_SCALP, SRC_KEY, DirectionSwitch, SourceSides  # noqa: E402
from polyagent.market.live_pump import LiveBook, LiveParams  # noqa: E402
from polyagent.market.multibot import SOURCES, MultiBot  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_scalp import ScalpParams  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

try:
    from test_live_pump import QUIET, FakeFilters, book, job
    from test_live_scalp import SCALP, scalp, sjob
    from test_multibot import FLAT, NONE, R, T0
except ImportError:
    from tests.test_live_pump import QUIET, FakeFilters, book, job
    from tests.test_live_scalp import SCALP, scalp, sjob
    from tests.test_multibot import FLAT, NONE, R, T0

ALL = tuple(SOURCES) + LIVE_KEYS
RSCALP = {**SCALP, "books": ("rscalp",), "prefix": "live_rscalp", "title": "ренж-скальп", "env": "LIVE_RSCALP"}
HIGH, LOW = "снят хай у верха коридора", "снят лой у низа коридора"
NOW = 1_800_000_000.0


def rscalp(mode="live", db=None, prices=None, notify=None, **params):
    return book(mode=mode, db=db, prices=prices, notify=notify, **{**RSCALP, **params})


def rjob(symbol="AUSDT", side=1, sd=0.025, td=0.02, price=0.1234, **kw):
    return job(symbol, book="rscalp", price=price, shape=LOW if side > 0 else HIGH, side=side, sd=sd, td=td, hold_h=24.0, **kw)


def scanner(db=None):
    sc = Scanner.__new__(Scanner)
    sc.logs = []
    sc.log, sc.lock = sc.logs.append, threading.Lock()
    if db is not None:
        sc.multi_sides = SourceSides(db, ALL)
    return sc


def recorder():
    r = SimpleNamespace(got=[])
    r.submit = lambda *a, **k: r.got.append((a, k))
    return r


def pos(side, symbol="AUSDT", now=NOW):
    e = 0.1234
    return SimpleNamespace(symbol=symbol, side=side, entry=e, stop=e * (1 - 0.025 * side), tp=e * (1 + 0.02 * side), deadline=now + 24 * 3600,
                           setup="ренж-скальп: " + (LOW if side > 0 else HIGH))


def post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class Wiring(unittest.TestCase):
    def wired(self):
        sc = scanner(sqlite3.connect(":memory:"))
        sc.api = SimpleNamespace(venue=lambda s: "binance_fut" if s == "AUSDT" else "bybit")
        sc.live_scalp, sc.live_rscalp = recorder(), recorder()
        return sc

    def test_multibot_rscalp_trade_goes_to_the_rscalp_block_only(self):
        sc = self.wired()
        st = SimpleNamespace(last=SimpleNamespace(last=0.5, funding=0.0, next_funding=0.0))        # прошлый тикер монеты — не он нужен
        t = SimpleNamespace(last=0.1234, funding=0.0001, next_funding=NOW + 900)                   # тикер, на котором пришло снятие
        sc._live_rscalp_submit(pos(1), st, NOW, t)
        (a, k), = sc.live_rscalp.got
        self.assertEqual(a, ("rscalp", "AUSDT", "binance", 0.1234, NOW))
        self.assertEqual((k["side"], k["shape"], k["hold_h"], k["funding"], k["next_funding"]), (1, LOW, 24.0, 0.0001, NOW + 900))
        self.assertAlmostEqual(k["sd"], 0.025, places=6)
        self.assertAlmostEqual(k["td"], 0.02, places=6)
        self.assertNotIn("blocked", k)
        self.assertEqual(sc.live_scalp.got, [])                                      # блок скальпа сделку ренж-скальпа не получает
        sc._live_rscalp_submit(None, st, NOW, t)                                     # мульти-бот сделку не взял — сигнала нет
        self.assertEqual(len(sc.live_rscalp.got), 1)
        sc._live_rscalp_submit(pos(-1, "BUSDT"), st, NOW)                            # без тикера — берётся последний тикер монеты
        (a, k) = sc.live_rscalp.got[-1]
        self.assertEqual((a, k["side"], k["shape"]), (("rscalp", "BUSDT", "bybit", 0.5, NOW), -1, HIGH))
        sc._live_scalp_submit(pos(1), st, NOW)                                       # и наоборот: скальп идёт только в свой блок
        self.assertEqual((len(sc.live_scalp.got), len(sc.live_rscalp.got), sc.live_scalp.got[0][0][0]), (1, 2, "scalp"))

    def test_without_the_block_nothing_happens(self):
        sc = scanner()
        sc._live_rscalp_submit(pos(1), SimpleNamespace(last=None), NOW)             # блока в процессе нет — тихо
        self.assertEqual(sc.logs, [])

    def test_broken_block_does_not_break_the_tick(self):
        sc = self.wired()
        sc.live_rscalp.submit = lambda *a, **k: 1 / 0
        sc._live_rscalp_submit(pos(1), SimpleNamespace(last=None), NOW, SimpleNamespace(last=0.1234))
        self.assertEqual(len(sc.logs), 1)
        self.assertIn("реальный счёт · ренж-скальп AUSDT: ZeroDivisionError", sc.logs[0])

    def test_each_block_has_its_own_side_buttons(self):
        sc = self.wired()
        t = SimpleNamespace(last=0.1234, funding=0.0, next_funding=0.0)
        st = SimpleNamespace(last=t)
        sc.set_multi_sides(LIVE_SCALP, short=False)                                  # кнопка блока скальпа ренж-скальп не трогает
        sc._live_rscalp_submit(pos(-1), st, NOW, t)
        self.assertNotIn("blocked", sc.live_rscalp.got[-1][1])
        r = sc.set_multi_sides(LIVE_RSCALP, long=False)
        self.assertEqual((r["ok"], r["source"], r["long"], r["short"]), (True, LIVE_RSCALP, False, True))
        self.assertIn("реальный счёт ренж-скальпа — лонги выключены", sc.logs[-1])
        sc._live_rscalp_submit(pos(1), st, NOW, t)
        sc._live_rscalp_submit(pos(-1), st, NOW, t)
        (_, long), (_, short) = sc.live_rscalp.got[-2:]
        self.assertEqual((long["side"], long["blocked"]), (1, "лонги на реальном счёте выключены кнопкой"))
        self.assertEqual((short["side"], "blocked" in short), (-1, False))
        sc._live_scalp_submit(pos(1), st, NOW)                                       # а лонг скальпа кнопка ренж-скальпа не задевает
        self.assertNotIn("blocked", sc.live_scalp.got[-1][1])

    def test_start_line_and_sides_text(self):
        sc = self.wired()
        sc.live_rscalp = rscalp(mode="dry")
        line = sc._live_follow_banner("live_rscalp")
        for part in ("реальный счёт · ренж-скальп: пробный режим — заявки на биржу НЕ отправляются", "от источника «ренж-скальп», лонги и шорты",
                     "риск $10 на сделку", "открыто 0"):
            self.assertIn(part, line)
        sc.set_multi_sides("scalp", long=False)                                      # чужой источник и чужой блок на текст не влияют
        sc.set_multi_sides(LIVE_SCALP, short=False)
        self.assertEqual(sc._live_follow_sides("live_rscalp"), "лонги и шорты")
        sc.set_multi_sides("rscalp", long=False)                                     # источник без лонгов — на счёт придут только шорты
        self.assertEqual(sc._live_follow_sides("live_rscalp"), "только шорты (вторая сторона выключена кнопкой)")
        sc.set_multi_sides(LIVE_RSCALP, short=False)
        self.assertEqual(sc._live_follow_sides("live_rscalp"), "обе стороны выключены кнопками")
        sc.set_multi_sides("rscalp", long=True)
        self.assertEqual(sc._live_follow_sides("live_rscalp"), "только лонги (вторая сторона выключена кнопкой)")
        sc.direction = DirectionSwitch(sqlite3.connect(":memory:"))
        sc.direction.set(long=False)                                                 # общая кнопка в шапке
        self.assertEqual(sc._live_follow_sides("live_rscalp"), "обе стороны выключены кнопками")
        self.assertEqual(sc._live_scalp_sides(), "обе стороны выключены кнопками")   # у скальпа: лонги сняты у источника, шорты — кнопкой блока
        live = rscalp(mode="live")
        sc.live_rscalp = live
        self.assertIn("БОЕВОЙ режим, торговля выключена кнопкой", sc._live_follow_banner("live_rscalp"))


class FromTheSweep(unittest.TestCase):
    """Снятие у края коридора → настоящий мульти-бот → блок ренж-скальпа в пробном режиме."""

    def setUp(self):
        self.skips = []
        journal = SimpleNamespace(skip=lambda *a, **kw: self.skips.append((a, kw)), snapshot=lambda *a, **kw: json.dumps(kw.get("extra") or {}),
                                  cards=lambda sym, exclude="": [])
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        sc = self.sc = scanner(self.db)
        sc.paper, sc.paper_rscalp = None, None
        sc.api = SimpleNamespace(venue=lambda s: "bybit")
        sc._atr = lambda st: 2.0
        self.side = 1
        sc.edge_sweeps = SimpleNamespace(on_tick=lambda *a: {"side": self.side})
        sc.paper_multi = MultiBot(self.db, NONE, {"source": "тест"}, scalp_p=ScalpParams(setups={}), c=Costs(), log=QUIET, journal=journal)
        sc.paper_multi.sides = sc.multi_sides
        self.prices = {}
        b = sc.live_rscalp = rscalp(mode="dry", db=self.db, prices=self.prices)
        b.filters.px = {"binance": 101.5, "bybit": 101.5}

    def sweep(self, sym, side, now=T0):
        px = 101.5 if side > 0 else 118.5
        self.side = side
        self.prices[sym] = px
        self.sc.live_rscalp.filters.px = {"binance": px, "bybit": px}
        t = SimpleNamespace(last=px, funding=0.0, next_funding=0.0, turnover24h=5e6)
        self.sc._edge_sweep(SimpleNamespace(symbol=sym, range=R, bars=FLAT, last=t), t, now)

    def jobs(self):
        out, q = [], self.sc.live_rscalp.q
        while not q.empty():
            out.append(q.get_nowait())
        return out

    def test_paper_trade_of_the_source_becomes_a_job_with_its_levels(self):
        self.sweep("AUSDT", 1)
        mp = self.sc.paper_multi.positions["AUSDT"]
        self.assertEqual((mp.side, mp.setup), (1, "ренж-скальп: " + LOW))
        j, = self.jobs()
        self.assertEqual((j["book"], j["symbol"], j["venue"], j["price"], j["side"], j["shape"], j["blocked"]), ("rscalp", "AUSDT", "bybit", 101.5, 1, LOW, ""))
        self.assertAlmostEqual(j["sd"], abs(mp.entry - mp.stop) / mp.entry, places=9)
        self.assertAlmostEqual(j["td"], abs(mp.tp / mp.entry - 1), places=9)
        b = self.sc.live_rscalp
        b._open(j)
        p = b.positions["AUSDT"]
        self.assertEqual((p.side, p.mode, p.book, p.venue), (1, "dry", "rscalp", "bybit"))
        self.assertEqual(p.qty, 10.0 / j["sd"] // 101.5)                             # сумма = риск $10 / расстояние до стопа, вниз до шага количества (в тесте шаг 1)
        self.assertLessEqual(p.risk, 10.0)
        self.assertAlmostEqual(p.risk, p.qty * p.entry * j["sd"], delta=0.05)
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT symbol, book, mode FROM live_rscalp_positions")], [("AUSDT", "rscalp", "dry")])
        self.sweep("AUSDT", 1, T0 + 60)                                              # монета у мульти-бота занята — второго задания нет
        self.assertEqual(self.jobs(), [])
        self.sweep("BUSDT", -1, T0 + 120)                                            # шорт от снятого хая
        j, = self.jobs()
        self.assertEqual((j["symbol"], j["side"], j["shape"]), ("BUSDT", -1, HIGH))

    def test_source_button_stops_the_paper_trade_and_the_block_button_only_the_account(self):
        sc = self.sc
        sc.set_multi_sides("rscalp", long=False)                                     # источник без лонгов: нет бумажной сделки — нет и задания
        self.sweep("AUSDT", 1)
        self.assertEqual((sc.paper_multi.positions, self.jobs(), len(self.skips)), ({}, [], 1))
        sc.set_multi_sides("rscalp", long=True)
        sc.set_multi_sides(LIVE_RSCALP, long=False)                                  # кнопка блока: бумажная сделка есть, на счёт не идёт
        self.sweep("AUSDT", 1, T0 + 3600)
        self.assertIn("AUSDT", sc.paper_multi.positions)
        j, = self.jobs()
        self.assertEqual(j["blocked"], "лонги на реальном счёте выключены кнопкой")
        b = sc.live_rscalp
        b._open(j)
        self.assertEqual((b.positions, b.events[-1]["kind"], b.events[-1]["text"]), ({}, "skip", "не вхожу: лонги на реальном счёте выключены кнопкой"))
        self.sweep("BUSDT", -1, T0 + 3700)                                           # шорты включены
        j, = self.jobs()
        b._open(j)
        self.assertEqual((b.positions["BUSDT"].side, b.positions["BUSDT"].mode), (-1, "dry"))

    def test_whole_chain_through_the_block_thread(self):
        def wait(cond):
            end = time.time() + 5
            while not cond() and time.time() < end:
                time.sleep(0.02)
            return cond()

        sc, b = self.sc, self.sc.live_rscalp
        stop = threading.Event()
        th = threading.Thread(target=b.run, args=(stop,), daemon=True)
        th.start()
        try:
            sc.set_multi_sides(LIVE_RSCALP, short=False)
            now = time.time()
            self.sweep("AUSDT", -1, now)
            self.assertTrue(wait(lambda: any(e["kind"] == "skip" for e in b.events)))
            self.assertEqual((b.events[-1]["text"], b.positions), ("не вхожу: шорты на реальном счёте выключены кнопкой", {}))
            self.sweep("BUSDT", 1, now)
            self.assertTrue(wait(lambda: "BUSDT" in b.positions))
            self.assertEqual((b.positions["BUSDT"].side, b.positions["BUSDT"].mode, b.positions["BUSDT"].book), (1, "dry", "rscalp"))
        finally:
            stop.set()
            th.join(3)


class Block(unittest.TestCase):
    def three(self, mode="dry"):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        prices = {"AUSDT": 0.1234, "BUSDT": 0.1234}
        blocks = [book(mode=mode, db=db, prices=prices, notional=50.0), scalp(mode=mode, db=db, prices=prices), rscalp(mode=mode, db=db, prices=prices)]
        for x in blocks:                                                             # как в сканере: каждый блок знает двух других
            x.peers.extend(y for y in blocks if y is not x)
        return blocks

    def test_three_blocks_keep_separate_tables_and_share_a_coin_by_exchange(self):
        pump, sc, rs = self.three()
        sc._open(sjob("AUSDT"))                                                      # скальп взял AUSDT на Binance
        rs._open(rjob("AUSDT", side=-1))                                             # ренж-скальп по той же монете — уходит на Bybit
        self.assertEqual((rs.positions["AUSDT"].venue, rs.positions["AUSDT"].side, [e["kind"] for e in rs.events]), ("bybit", -1, ["move", "open"]))
        self.assertIn("другого блока", rs.events[0]["text"])
        pump._open(job("AUSDT"))                                                     # разгону места не осталось: обе биржи заняты
        self.assertNotIn("AUSDT", pump.positions)
        self.assertEqual(pump.events[-1]["kind"], "skip")
        rs._open(rjob("BUSDT"))                                                      # свободная монета — своя биржа
        rows = lambda t: sorted((r[0], r[1]) for r in pump.db.execute(f"SELECT symbol, venue FROM {t}"))   # noqa: E731
        self.assertEqual((rows("live_positions"), rows("live_scalp_positions"), rows("live_rscalp_positions")),
                         ([], [("AUSDT", "binance")], [("AUSDT", "bybit"), ("BUSDT", "binance")]))

    def test_trial_position_does_not_move_a_real_trade_of_the_scalp_block(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        prices = {"AUSDT": 0.1234}
        rs = rscalp(mode="dry", db=db, prices=prices)                                # ренж-скальп пробный, скальп боевой — как после перезапуска
        sc = scalp(mode="live", db=db, prices=prices)
        rs.peers.append(sc)
        sc.peers.append(rs)
        sc.preflight()
        sc.set_armed(True)
        rs._open(rjob("AUSDT"))                                                      # условная сделка ренж-скальпа на Binance
        sc._open(sjob("AUSDT", side=-1))                                             # настоящий скальп её не замечает
        self.assertEqual((sc.positions["AUSDT"].venue, sc.positions["AUSDT"].mode, sc.events[-1]["kind"]), ("binance", "live", "open"))
        self.assertEqual(rs.real["binance"].calls, [])                               # пробный блок на биржу ничего не отправлял

    def test_own_button_own_key_and_restart(self):
        pump, sc, rs = self.three("live")
        for x in (pump, sc, rs):
            x.preflight()
        self.assertFalse(rs.armed)                                                   # боевой режим без кнопки — входов нет
        rs._open(rjob())
        self.assertEqual((rs.positions, rs.real["binance"].calls), ({}, []))
        self.assertTrue(rs.set_armed(True)["ok"])
        self.assertEqual((rs.armed, sc.armed, pump.armed), (True, False, False))
        self.assertEqual(sorted(k for k, in pump.db.execute("SELECT key FROM paper_meta")), ["live_rscalp_armed"])
        again = LiveBook(pump.db, LiveParams(mode="live", **RSCALP), log=QUIET, venues=rs.real, filters=FakeFilters())
        self.assertTrue(again.armed)                                                 # кнопка переживает перезапуск
        row = again.summary()
        self.assertEqual((row["title"], row["env"], row["params"]["risk_usd"], row["params"]["books"]), ("ренж-скальп", "LIVE_RSCALP", 10.0, ["rscalp"]))
        self.assertEqual(lp.BOOK_RU["rscalp"], "ренж-скальп мульти-бота")

    def test_block_ignores_signals_of_other_books(self):
        rs = rscalp(mode="dry")
        rs.submit("scalp", "AUSDT", "binance", 0.1234, time.time(), side=1, sd=0.025, td=0.02, hold_h=24.0)
        rs.submit("pump", "AUSDT", "binance", 0.1234, time.time())
        self.assertTrue(rs.q.empty())
        rs.submit("rscalp", "AUSDT", "binance", 0.1234, time.time(), side=1, sd=0.025, td=0.02, hold_h=24.0)
        self.assertEqual(rs.q.get_nowait()["book"], "rscalp")


class Buttons(unittest.TestCase):
    def test_trade_button_is_routed_by_the_block(self):
        sc = Scanner.__new__(Scanner)
        self.assertIn("LIVE_RSCALP", sc.set_live(True, "rscalp")["error"])           # блока в процессе нет
        sc.live, sc.live_scalp, sc.live_rscalp = book(notional=50.0), scalp(), rscalp()
        for x in (sc.live, sc.live_scalp, sc.live_rscalp):
            x.preflight()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sc, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            self.assertEqual(post(base, "/api/live", {"armed": True, "book": "rscalp"}), (200, {"ok": True, "armed": True}))
            self.assertEqual((sc.live_rscalp.armed, sc.live_scalp.armed, sc.live.armed), (True, False, False))
            self.assertEqual(post(base, "/api/live", {"armed": True, "book": "scalp"}), (200, {"ok": True, "armed": True}))
            self.assertEqual(post(base, "/api/live", {"armed": False, "book": "rscalp"}), (200, {"ok": True, "armed": False}))
            self.assertEqual((sc.live_rscalp.armed, sc.live_scalp.armed, sc.live.armed), (False, True, False))
            self.assertEqual(post(base, "/api/live", {"armed": True, "book": "другое"})[0], 400)
            self.assertEqual(post(base, "/api/live", {"armed": "да", "book": "rscalp"})[0], 400)
        finally:
            srv.shutdown()

    def test_side_buttons_request(self):
        sc = scanner(sqlite3.connect(":memory:", check_same_thread=False))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sc, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, r = post(base, "/api/sides", {"source": LIVE_RSCALP, "long": False})
            self.assertEqual((code, r["ok"], r["long"], r["short"]), (200, True, False, True))
            st = sc.multi_sides.state()
            self.assertEqual((st[LIVE_SCALP]["long"], st["rscalp"]["long"], st[LIVE_RSCALP]["long"]), (True, True, False))   # соседние строки не задеты
        finally:
            srv.shutdown()


class Switch(unittest.TestCase):
    def test_state_saved_before_the_block_existed(self):
        db = sqlite3.connect(":memory:")
        old = SourceSides(db, tuple(SOURCES) + (LIVE_SCALP,))                        # как сохранено сейчас: строки нового блока в базе нет
        old.set(LIVE_SCALP, short=False, now=T0)
        sw = SourceSides(db, ALL)
        self.assertEqual((sw.unread, sw.state()[LIVE_RSCALP], sw.blocked(LIVE_SCALP, -1)), (False, {"long": True, "short": True, "since": None}, True))
        sw.set(LIVE_RSCALP, long=False, now=T0 + 5)                                  # новая строка сохраняется рядом со старой
        again = SourceSides(db, ALL)
        self.assertEqual((again.blocked(LIVE_RSCALP, 1), again.blocked(LIVE_RSCALP, -1), again.blocked(LIVE_SCALP, -1)), (True, False, True))

    def test_unreadable_state_closes_both_real_accounts(self):
        db, logs = sqlite3.connect(":memory:"), []
        db.execute("CREATE TABLE paper_meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO paper_meta VALUES (?, ?)", (SRC_KEY, "не json"))
        sw = SourceSides(db, ALL, log=logs.append)
        self.assertTrue(sw.unread)
        self.assertFalse(any(sw.blocked(s, side) for s in SOURCES for side in (1, -1)))                    # бумага — обе стороны
        self.assertTrue(all(sw.blocked(k, side) for k in LIVE_KEYS for side in (1, -1)))                   # настоящих сделок не будет
        self.assertIn("ВЫКЛЮЧЕНЫ", logs[0])


class FakeApi:
    def tickers(self):
        return {}


class InScanner(unittest.TestCase):
    """Настоящий сканер создаёт третий блок: пробный режим по умолчанию, свои таблицы, соседи связаны, строка кнопок сторон есть."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        names = ("MARKET_DB", "DATA_DIR", "LEARN_DIR", "LIVE_PUMP", "LIVE_SCALP", "LIVE_RSCALP", "LIVE_RSCALP_RISK")
        self.saved = {n: getattr(config, n) for n in names}
        config.MARKET_DB, config.DATA_DIR, config.LEARN_DIR = d / "m.db", d, d / "learn"
        config.LEARN_DIR.mkdir()
        config.LIVE_PUMP = config.LIVE_SCALP = config.LIVE_RSCALP = "dry"
        config.LIVE_RSCALP_RISK = 10.0
        self.scanners = []

    def tearDown(self):
        for sc in self.scanners:                                                     # Windows не даст удалить открытые базы
            sc.db.close()
            for x in (sc.marks, sc.reviews):
                for attr in ("db", "conn"):
                    if hasattr(x, attr):
                        getattr(x, attr).close()
        for n, v in self.saved.items():
            setattr(config, n, v)
        self.tmp.cleanup()

    def scanner(self):
        logs = []
        sc = Scanner(api=FakeApi(), telegram=False, log=logs.append, paper=True)
        sc.logs = logs
        self.scanners.append(sc)
        return sc

    def test_block_is_created_in_trial_mode_next_to_the_other_two(self):
        sc = self.scanner()
        if sc.paper_multi is None:
            self.skipTest("мульти-бот в этих настройках выключен")
        rs = sc.live_rscalp
        self.assertEqual((rs.p.mode, rs.p.books, rs.p.prefix, rs.p.env, rs.p.title, rs.p.risk_usd, rs.armed), ("dry", ("rscalp",), "live_rscalp", "LIVE_RSCALP", "ренж-скальп", 10.0, False))
        self.assertEqual((rs.p.stop, rs.p.tp, rs.p.hold_h), (sc.live_scalp.p.stop, sc.live_scalp.p.tp, sc.live_scalp.p.hold_h))   # уровни про запас — как у скальпа
        self.assertEqual(({id(x) for x in rs.peers}, {id(x) for x in sc.live_scalp.peers}, {id(x) for x in sc.live.peers}),
                         ({id(sc.live), id(sc.live_scalp)}, {id(sc.live), id(rs)}, {id(sc.live_scalp), id(rs)}))
        tables = {r[0] for r in sc.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'live_rscalp_%'")}
        self.assertEqual(tables, {"live_rscalp_positions", "live_rscalp_trades", "live_rscalp_events"})
        self.assertEqual(sc.multi_sides.state()[LIVE_RSCALP], {"long": True, "short": True, "since": None})
        self.assertEqual(sc._sides_names()[LIVE_RSCALP], "реальный счёт ренж-скальпа")
        self.assertIsNone(sc.db.execute("SELECT value FROM paper_meta WHERE key='live_rscalp_armed'").fetchone())   # кнопку никто не нажимал
        self.assertIn("реальный счёт · ренж-скальп: пробный режим", sc._live_follow_banner("live_rscalp"))

    def test_switched_off_in_settings(self):
        config.LIVE_RSCALP = "0"
        sc = self.scanner()
        self.assertIsNone(sc.live_rscalp)
        self.assertIn("LIVE_RSCALP", sc.set_live(True, "rscalp")["error"])
        if sc.live_scalp is not None and sc.live is not None:                        # два прежних блока связаны между собой как раньше
            self.assertEqual(([id(x) for x in sc.live.peers], [id(x) for x in sc.live_scalp.peers]), ([id(sc.live_scalp)], [id(sc.live)]))


class Settings(unittest.TestCase):
    def read(self, value=None):
        """Настройки блока в отдельном процессе: без файла .env и без переменных LIVE_RSCALP* из окружения."""
        import os
        import subprocess
        env = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_RSCALP")}
        if value is not None:
            env["LIVE_RSCALP"] = value
        with tempfile.TemporaryDirectory() as d:
            env["POLYAGENT_DATA_DIR"] = d
            code = ("import dotenv; dotenv.load_dotenv = lambda *a, **k: False; from polyagent import config as c; "
                    "print(c.LIVE_RSCALP, c.LIVE_RSCALP_RISK, c.LIVE_RSCALP_MARGIN, c.LIVE_RSCALP_LEVERAGE, c.LIVE_RSCALP_MAX_POSITIONS, c.LIVE_RSCALP_VENUES)")
            out = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent.parent), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-300:])
        return out.stdout.strip()

    def test_trial_mode_is_the_default(self):
        self.assertEqual(self.read(), "dry 10.0 isolated 5 20 ('binance', 'bybit')")
        self.assertEqual(self.read("1").split()[0], "live")
        self.assertEqual(self.read("live").split()[0], "live")
        self.assertEqual(self.read("0").split()[0], "0")
        self.assertEqual(self.read("").split()[0], "0")


if __name__ == "__main__":
    unittest.main()
