"""Выносы: планка тихой монеты у коллектора (оборот со своей биржи и от сканера) и выборка выносов для графика."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from polyagent.learn.flow import CHART_BURSTS, SCHEMA, FlowCollector, flow_for_chart


class CollectorBurstFloor(unittest.TestCase):
    def fc(self, **kw):
        return FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A", "B"], log=lambda *a: None, burst_usd=30_000,
                             burst_floor_min=5_000, burst_floor_frac=0.005, **kw)

    def test_floor_from_seeds(self):
        fc = self.fc(seeds={"A": 1_000_000, "B": 90_000_000}, tape=["C"])
        self.assertEqual(fc.trades["A"].burst_floor_now(), 5_000)             # тихая монета — планка ниже
        self.assertEqual(fc.trades["B"].burst_floor_now(), 30_000)            # ликвидная — общая
        self.assertEqual(fc.trades["C"].burst_floor_now(), 30_000)            # оборот неизвестен — общая
        fc.set_symbols(["A", "B"], seeds={"A": 40_000_000, "C": 3_000_000}, tape=["C"])   # монета разогналась → планка выросла
        self.assertEqual(fc.trades["A"].burst_floor_now(), 30_000)
        self.assertEqual(fc.trades["C"].burst_floor_now(), 15_000)

    def test_largest_known_turnover_wins(self):
        fc = self.fc(seeds={"A": 60_000_000})                                 # на основной бирже монета ликвидная
        fc.own_turnover["A"] = 800_000                                        # а здесь тонкая
        fc.set_symbols(["A", "B"], seeds={"A": 60_000_000})
        self.assertEqual(fc.trades["A"].burst_floor_now(), 30_000)            # мелочь с тонкой биржи выносом не считаем
        fc.own_turnover["B"] = 2_000_000                                      # оборот со своей биржи без сидов сканера
        self.assertEqual(fc._day_turnover("B"), 2_000_000)

    def test_off_by_default(self):
        fc = FlowCollector(Path(tempfile.mkdtemp()) / "f.db", ["A"], log=lambda *a: None, seeds={"A": 1_000_000})
        self.assertEqual(fc.trades["A"].burst_floor_now(), fc.burst_usd)


class ChartBursts(unittest.TestCase):
    def test_largest_over_whole_range(self):
        p = Path(tempfile.mkdtemp()) / "f.db"
        db = sqlite3.connect(p)
        db.executescript(SCHEMA)
        t0 = 1_800_000_000.0
        n = CHART_BURSTS + 100
        for i in range(n):                                                    # крупные — в начале периода, мелкие — в конце
            db.execute("INSERT INTO bursts(ts, symbol, side, usd, ratio, price) VALUES (?,?,?,?,?,?)", (t0 + i * 60, "X", "Buy", 100_000 - i, 9.0, 1.0))
        db.execute("INSERT INTO bursts(ts, symbol, side, usd, ratio, price) VALUES (?,?,?,?,?,?)", (t0, "Y", "Sell", 9e9, 9.0, 1.0))
        db.commit()
        db.close()
        rows = flow_for_chart(p, "X", t0)["bursts"]
        self.assertEqual(len(rows), CHART_BURSTS)
        self.assertEqual(max(r["usd"] for r in rows), 100_000)                # раньше отдавались последние 30 — самых крупных не было
        self.assertEqual(min(r["usd"] for r in rows), 100_000 - (CHART_BURSTS - 1))
        self.assertEqual(len(flow_for_chart(p, "X", t0 + 60 * (n - 5))["bursts"]), 5)


if __name__ == "__main__":
    unittest.main()
