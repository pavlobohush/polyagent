"""Архив бумажных книг и учёт заново (11.11): всё сохраняется в отдельную папку (база, CSV, итог), сверяется и только
потом книги очищаются; сканер делает это при старте по файлу-запросу; дашборд получает всю историю сделок книги."""
import csv
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.paper import Costs, PaperTrader  # noqa: E402
from polyagent.market.paper_archive import REQUEST, archive_and_reset, reset_since  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp  # noqa: E402
from polyagent.market.paper_setups import PaperSetups  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)
T0 = time.time() - 3600


def st(sym, price):
    return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=5e6), range=R, range_ts=T0)


def fill(db):
    """Три книги: у ренж-бота одна закрытая (стоп) и одна открытая, у бота по сетапам закрытая и открытая, у скальпа открытая."""
    pt = PaperTrader(db, log=QUIET)
    for sym in ("AUSDT", "BUSDT"):
        pt.on_tick(st(sym, 110.0), T0)
        pt.on_tick(st(sym, 101.0), T0 + 5)                # нижняя зона → лонг
    pt.on_tick(st("AUSDT", 97.0), T0 + 60)                 # стоп
    ps = PaperSetups(db, log=QUIET)
    ps.on_setup("CUSDT", "Снят лой", 1, 8.0, 50.0, T0, atr=1.0)
    ps.on_tick("CUSDT", 45.0, 0.0, T0 + 60)                # стоп
    ps.on_setup("DUSDT", "Снят хай", -1, 8.0, 20.0, T0, atr=0.4)
    sc = PaperScalp(db, log=QUIET)
    sc.on_card("EUSDT", "Ложный пробой вниз", 1, 5.0, 10.0, T0, atr=0.2, turnover=5e6)
    return pt, ps, sc


def count(db, table):
    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f, delimiter=";"))


class ArchiveAndReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_everything_saved_then_books_empty(self):
        db = sqlite3.connect(":memory:")
        pt, ps, sc = fill(db)
        before = {t: count(db, t) for t in ("paper_trades", "paper_positions", "paper_setup_trades", "paper_setup_positions",
                                            "paper_scalp_trades", "paper_scalp_positions")}
        self.assertEqual(before, {"paper_trades": 1, "paper_positions": 1, "paper_setup_trades": 1, "paper_setup_positions": 1,
                                  "paper_scalp_trades": 0, "paper_scalp_positions": 1})
        b_pos = pt.positions["BUSDT"]
        res = archive_and_reset(db, self.root, {"BUSDT": 105.0, "DUSDT": 19.0, "EUSDT": 10.1}, label="тест", now=T0 + 7200)
        out = Path(res["dir"])
        self.assertTrue(out.name.startswith("paper-"))
        arc = sqlite3.connect(str(out / "paper.db"))
        try:
            for t, n in before.items():
                self.assertEqual(count(arc, t), n, t)                        # копия полная
            self.assertEqual(dict(arc.execute("SELECT symbol, price FROM reset_prices").fetchall()), {"BUSDT": 105.0, "DUSDT": 19.0, "EUSDT": 10.1})
            self.assertEqual(dict(arc.execute("SELECT key, value FROM reset_meta").fetchall())["label"], "тест")
        finally:
            arc.close()
        for t in before:
            self.assertEqual(count(db, t), 0, t)                             # книги пусты
        self.assertEqual(count(db, "paper_setup_flips"), 0)
        self.assertAlmostEqual(reset_since(db), T0 + 7200)
        # оценка открытой позиции: как если бы закрыли по рынку по цене сброса
        net = (105.0 / b_pos.entry - 1) * b_pos.notional - b_pos.fees - b_pos.funding - b_pos.notional * (0.00055 + 0.0005)
        self.assertAlmostEqual(res["books"]["range"]["open_net"], net)
        self.assertAlmostEqual(res["books"]["range"]["total"], res["books"]["range"]["pnl"] + net)
        self.assertEqual((res["books"]["range"]["trades"], res["books"]["setups"]["open"], res["books"]["scalp"]["open"]), (1, 1, 1))
        # CSV для Excel: «;», заголовок и строка на сделку, десятичная запятая
        rows = read_csv(out / "range_trades.csv")
        self.assertEqual(rows[0][:3], ["монета", "сторона", "вход"])
        self.assertEqual((len(rows), rows[1][0], rows[1][1], rows[1][6]), (2, "AUSDT", "лонг", "stop"))
        self.assertIn(",", rows[1][8])                                        # итог $ с запятой
        opens = read_csv(out / "range_open.csv")
        self.assertEqual((len(opens), opens[1][0], opens[1][8]), (2, "BUSDT", "105"))
        self.assertEqual(read_csv(out / "setups_trades.csv")[1][-2], "Снят лой")
        self.assertEqual(len(read_csv(out / "scalp_trades.csv")), 1)          # сделок не было — только заголовок
        summary = (out / "summary.md").read_text(encoding="utf-8")
        for word in ("Ренж-бот", "Бумага по сетапам", "Скальп-бот", "вместе", "тест"):
            self.assertIn(word, summary)
        # книги после сброса загружаются пустыми, учёт идёт дальше как обычно
        self.assertEqual((len(PaperTrader(db, log=QUIET).trades), len(PaperSetups(db, log=QUIET).positions), len(PaperScalp(db, log=QUIET).positions)), (0, 0, 0))

    def test_missing_tables_and_repeat(self):
        db = sqlite3.connect(":memory:")
        PaperTrader(db, log=QUIET)                                            # только ренж-бот, книг по карточкам ещё нет
        r1 = archive_and_reset(db, self.root, now=T0)
        r2 = archive_and_reset(db, self.root, now=T0)                         # та же минута — новая папка, старая не затёрта
        self.assertNotEqual(r1["dir"], r2["dir"])
        self.assertEqual(r1["books"]["scalp"]["trades"], 0)
        self.assertTrue((Path(r1["dir"]) / "summary.md").exists())

    def test_failure_keeps_books(self):
        db = sqlite3.connect(":memory:")
        fill(db)
        blocker = self.root / "file"
        blocker.write_text("x")
        with self.assertRaises(OSError):
            archive_and_reset(db, blocker, now=T0)                           # папку архива создать нельзя
        self.assertEqual((count(db, "paper_trades"), count(db, "paper_positions"), count(db, "paper_scalp_positions")), (1, 1, 1))
        self.assertIsNone(reset_since(db))


class FakeApi:
    def tickers(self):
        return {"BUSDT": SimpleNamespace(last=104.0)}


class ScannerReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.saved = (config.MARKET_DB, config.DATA_DIR, config.LEARN_DIR)
        config.MARKET_DB, config.DATA_DIR, config.LEARN_DIR = d / "m.db", d, d / "learn"
        config.LEARN_DIR.mkdir()
        self.logs, self.scanners = [], []

    def tearDown(self):
        for sc in self.scanners:   # Windows не даст удалить открытые базы
            sc.db.close()
            for x in (sc.marks, sc.reviews):
                for attr in ("db", "conn"):
                    if hasattr(x, attr):
                        getattr(x, attr).close()
        config.MARKET_DB, config.DATA_DIR, config.LEARN_DIR = self.saved
        self.tmp.cleanup()

    def scanner(self):
        sc = Scanner(api=FakeApi(), telegram=False, log=self.logs.append, paper=True)
        self.scanners.append(sc)
        return sc

    def test_request_file_resets_books_at_start(self):
        sc = self.scanner()
        rows = [(f"S{i}USDT", 1, T0 + i, T0 + i + 60, 101.0, 98.0, "stop", 100.0, -3.0, -0.03, 0.11, 0.0, 100.0, 120.0) for i in range(50)]
        sc.db.executemany("INSERT INTO paper_trades(symbol, side, entry_ts, exit_ts, entry, exit, reason, notional, pnl, ret, fees, funding, lo, hi) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        sc.db.commit()
        sc2 = self.scanner()                                                 # рестарт без запроса: книги на месте, вся история отдаётся
        all_rows = sc2.trades_list("paper")
        self.assertEqual((len(all_rows), all_rows[0]["symbol"], all_rows[-1]["symbol"]), (50, "S49USDT", "S0USDT"))   # новые сверху
        self.assertEqual(len(sc2.paper.summary({})["closed"]), 20)           # в сводке по-прежнему только последние
        self.assertIsNone(sc2.trades_list("nope"))
        self.assertIsNone(sc2.paper_since)
        (config.DATA_DIR / REQUEST).write_text("новый учёт", encoding="utf-8")
        sc3 = self.scanner()                                                  # рестарт с запросом
        self.assertEqual((len(sc3.paper.trades), sc3.trades_list("paper")), (0, []))
        self.assertFalse((config.DATA_DIR / REQUEST).exists())
        self.assertTrue((config.DATA_DIR / "paper_reset.done").exists())
        arcs = list((config.DATA_DIR / "archive").glob("paper-*/paper.db"))
        self.assertEqual(len(arcs), 1)
        arc = sqlite3.connect(str(arcs[0]))
        try:
            self.assertEqual(count(arc, "paper_trades"), 50)
        finally:
            arc.close()
        self.assertIsNotNone(sc3.paper_since)
        self.assertTrue(any("🗄" in str(x) for x in self.logs))
        sc4 = self.scanner()                                                  # следующий рестарт: запроса нет — ничего не стирается
        self.assertEqual(len(list((config.DATA_DIR / "archive").glob("paper-*"))), 1)
        self.assertEqual(sc4.paper_since, sc3.paper_since)


if __name__ == "__main__":
    unittest.main()
