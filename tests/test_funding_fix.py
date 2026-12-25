"""Правка записанного фандинга по истории биржи (22.11.2026, автор): файл поправок применяется при старте сканера до загрузки книг, один раз, прежние значения сохраняются."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.funding_fix import LOG_TABLE, REQUEST, apply_fix  # noqa: E402
from polyagent.market.paper import Costs  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0
QUIET = lambda *a, **k: None  # noqa: E731


def book(db):
    return PaperScalp(db, ScalpParams(setups={"Ложный пробой вверх": -1}), Costs(), log=QUIET, prefix="paper_pump", title="разгон")


class Fix(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        b = book(self.db)
        b.on_card("ZKCUSDT", "Ложный пробой вверх", -1, 5.0, 100.0, T0, atr=2.0, turnover=5e6)
        b.on_tick("ZKCUSDT", 96.9, 0.0, T0 + 600)                                  # цель: закрытая сделка
        b.on_card("OPENUSDT", "Ложный пробой вверх", -1, 5.0, 50.0, T0 + 700, atr=1.0, turnover=5e6)
        self.trade = self.db.execute("SELECT id, symbol, entry_ts, funding, pnl, notional FROM paper_pump_trades").fetchone()
        self.pos = self.db.execute("SELECT symbol, entry_ts, funding FROM paper_pump_positions").fetchone()
        self.dir = Path(tempfile.mkdtemp())

    def request(self, **over):
        t, p = self.trade, self.pos
        d = {"trades": [{"table": "paper_pump_trades", "id": t[0], "symbol": t[1], "entry_ts": t[2], "funding_old": t[3], "funding_new": 1.5}],
             "positions": [{"table": "paper_pump_positions", "symbol": p[0], "entry_ts": p[1], "funding_old": p[2], "funding_new": 0.4}]}
        d.update(over)
        f = self.dir / REQUEST
        f.write_text(json.dumps(d), encoding="utf-8")
        return f

    def test_trade_and_position_get_the_exchange_funding(self):
        res = apply_fix(self.db, self.request())
        f, pnl, ret, notional = self.db.execute("SELECT funding, pnl, ret, notional FROM paper_pump_trades").fetchone()
        self.assertAlmostEqual(f, 1.5)
        self.assertAlmostEqual(pnl, self.trade[4] - 1.5)                           # итог уменьшился на недосчитанный фандинг
        self.assertAlmostEqual(ret, pnl / notional)
        self.assertAlmostEqual(self.db.execute("SELECT funding FROM paper_pump_positions").fetchone()[0], 0.4)
        self.assertEqual((res["trades"], res["positions"], res["skipped"]), (1, 1, 0))
        self.assertAlmostEqual(res["delta"]["paper_pump_trades"], -1.5)
        log = self.db.execute(f"SELECT tbl, funding_old, funding_new, pnl_old, pnl_new FROM {LOG_TABLE} ORDER BY tbl DESC").fetchall()
        self.assertEqual(log[0][:3], ("paper_pump_trades", 0.0, 1.5))              # прежние значения сохранены
        self.assertAlmostEqual(log[0][3] - log[0][4], 1.5)
        again = book(self.db)                                                      # книга после правки грузится с новыми значениями
        self.assertAlmostEqual(again.trades[-1].pnl, self.trade[4] - 1.5)
        self.assertAlmostEqual(again.positions["OPENUSDT"].funding, 0.4)

    def test_second_run_and_foreign_rows_change_nothing(self):
        req = self.request()
        apply_fix(self.db, req)
        res = apply_fix(self.db, req)                                              # тот же файл ещё раз: фандинг уже не «прежний»
        self.assertEqual((res["trades"], res["positions"], res["skipped"]), (0, 0, 2))
        self.assertAlmostEqual(self.db.execute("SELECT funding FROM paper_pump_trades").fetchone()[0], 1.5)
        t = self.trade
        bad = self.request(trades=[{"table": "paper_pump_trades", "id": t[0], "symbol": "OTHERUSDT", "entry_ts": t[2], "funding_old": 1.5, "funding_new": 9.0},
                                   {"table": "sqlite_master", "id": 1, "symbol": "X", "entry_ts": 0, "funding_old": 0, "funding_new": 9.0}], positions=[])
        res = apply_fix(self.db, bad)
        self.assertEqual((res["trades"], res["skipped"]), (0, 2))                  # не та монета и не та таблица — мимо

    def test_broken_file_leaves_the_books_untouched(self):
        f = self.request(trades=[{"table": "paper_pump_trades", "id": self.trade[0], "symbol": self.trade[1], "entry_ts": self.trade[2], "funding_old": 0.0,
                                  "funding_new": 1.5}, {"table": "paper_pump_trades", "id": self.trade[0]}])       # вторая запись без полей
        with self.assertRaises(KeyError):
            apply_fix(self.db, f)
        self.assertAlmostEqual(self.db.execute("SELECT funding FROM paper_pump_trades").fetchone()[0], 0.0)

    def test_scanner_applies_the_request_before_loading_books(self):
        logs = []
        s = Scanner.__new__(Scanner)
        s.db, s.log = self.db, logs.append
        from polyagent import config
        old = config.DATA_DIR
        config.DATA_DIR = self.dir
        try:
            self.request()
            s._funding_fix_if_requested()
            self.assertFalse((self.dir / REQUEST).exists())
            self.assertTrue((self.dir / REQUEST).with_suffix(".done").exists())
            self.assertTrue(any("фандинг исправлен" in x for x in logs))
            (self.dir / REQUEST).write_text("не json", encoding="utf-8")
            s._funding_fix_if_requested()
            self.assertTrue((self.dir / REQUEST).with_suffix(".failed").exists())
            self.assertTrue(any("не выполнена" in x for x in logs))
        finally:
            config.DATA_DIR = old


if __name__ == "__main__":
    unittest.main()
