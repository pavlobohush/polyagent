"""Фандинг по расписанию биржи (11.11): выплата в момент, который биржа показывает в тикере, по последней ставке перед ним;
интервалы у монет разные (1–8 ч); выплата учитывается один раз; переживает рестарт; бэктест — по фактическим выплатам."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.paper import HOUR, Costs, Position, apply_funding_history, close_position, settle_funding  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams  # noqa: E402

T0 = 1_800_000_000.0          # кратно часу
QUIET = lambda *a, **k: None  # noqa: E731


def pos(side=1, entry_ts=T0):
    return Position("X", side, 100.0, entry_ts, 100.0, 90.0, 110.0, entry_ts + 48 * HOUR, 0.0, 0.0, last_check=entry_ts)


def run(p, ticks):
    """ticks: (время, ставка, время ближайшей выплаты)."""
    for now, rate, nxt in ticks:
        settle_funding(p, rate, nxt, now)
        p.last_check = now


class Schedule(unittest.TestCase):
    def test_long_pays_short_receives_once_per_settlement(self):
        nxt = T0 + 2 * HOUR
        for side, sign in ((1, 1), (-1, -1)):
            p = pos(side)
            run(p, [(T0 + 60, 0.0005, nxt), (T0 + HOUR, 0.001, nxt),           # ставка обновляется до выплаты
                    (nxt + 1, 0.0002, nxt),                                       # биржа ещё пару секунд показывает старое время
                    (nxt + 5, 0.0002, nxt), (nxt + 10, 0.0002, nxt + 4 * HOUR)])
            self.assertAlmostEqual(p.funding, sign * 0.001 * 100)               # по последней ставке перед выплатой и один раз
            self.assertEqual((p.fund_next, p.fund_rate), (nxt + 4 * HOUR, 0.0002))

    def test_hourly_coin_pays_every_hour(self):
        p = pos(1)
        ticks = []
        for h in range(8):                                                       # монета с выплатой каждый час, ставка −0.5%
            for m in (0, 20, 40):
                now = T0 + h * HOUR + m * 60 + 30
                ticks.append((now, -0.005, T0 + (h + 1) * HOUR))
        run(p, ticks + [(T0 + 8 * HOUR + 30, -0.005, T0 + 9 * HOUR)])
        self.assertAlmostEqual(p.funding, 8 * -0.005 * 100)                     # лонг получил 8 выплат по 0.5%
        t = close_position(p, 100.0, T0 + 8 * HOUR + 60, "time", Costs())
        self.assertAlmostEqual(t.pnl, (t.exit / 100.0 - 1) * 100 - t.fees + 4.0)   # +4$ фандинга, минус комиссии и проскальзывание выхода
        self.assertAlmostEqual(t.funding, -4.0)

    def test_lagging_clock_does_not_lose_the_settlement(self):
        """22.11.2026: часы ноутбука отставали от биржи на 5.8 с — биржа показывала следующую выплату раньше, чем текущая
        наступала по местным часам, и выплата терялась (ZKC: 1.3% вместо 15.8%)."""
        nxt = T0 + 4 * HOUR
        for side, sign in ((1, 1), (-1, -1)):
            p = pos(side)
            run(p, [(nxt - 11, -0.02, nxt), (nxt - 6, -0.013, nxt),             # по местным часам до выплаты ещё 6 секунд
                    (nxt - 1, -0.011, nxt + HOUR),                              # а биржа уже показывает следующую — эта состоялась
                    (nxt + 4, -0.011, nxt + HOUR)])
            self.assertAlmostEqual(p.funding, sign * -0.013 * 100)              # учтена один раз, по последней ставке перед ней
            self.assertEqual((p.fund_next, p.fund_rate), (nxt + HOUR, -0.011))
        p = pos(-1)                                                             # выплаты каждый час, часы отстают на 6 с: шорт платит все восемь
        ticks = []
        for h in range(8):
            for dt in range(-6, 3600 - 6, 5):
                ticks.append((T0 + h * HOUR + dt, -0.01, T0 + (h + 1) * HOUR))
        run(p, ticks[1:] + [(T0 + 8 * HOUR - 6, -0.01, T0 + 9 * HOUR)])
        self.assertAlmostEqual(p.funding, 8 * 0.01 * 100)

    def test_clock_ahead_pays_once(self):
        nxt = T0 + 4 * HOUR
        p = pos(1)
        run(p, [(nxt - 30, 0.001, nxt), (nxt + 3, 0.001, nxt), (nxt + 8, 0.002, nxt),   # по местным часам время прошло, биржа ещё показывает его же
                (nxt + 13, 0.002, nxt + 4 * HOUR), (nxt + 18, 0.002, nxt + 4 * HOUR)])
        self.assertAlmostEqual(p.funding, 0.001 * 100)
        self.assertEqual(p.fund_next, nxt + 4 * HOUR)

    def test_interval_change_far_from_settlement_is_not_a_payment(self):
        p = pos(1)
        run(p, [(T0 + 60, 0.003, T0 + HOUR), (T0 + 120, 0.003, T0 + 4 * HOUR)])     # биржа сменила интервал: час → четыре, выплаты не было
        self.assertEqual((p.funding, p.fund_next), (0.0, T0 + 4 * HOUR))
        run(p, [(T0 + 180, 0.003, T0 + HOUR)])                                      # и обратно: время стало ближе
        self.assertEqual((p.funding, p.fund_next), (0.0, T0 + HOUR))

    def test_no_charge_for_settlement_before_entry(self):
        p = pos(1, entry_ts=T0 + 2 * HOUR + 30)                                  # вошли через 30 с после выплаты
        run(p, [(T0 + 2 * HOUR + 31, 0.003, T0 + 2 * HOUR), (T0 + 2 * HOUR + 40, 0.001, T0 + 6 * HOUR)])
        self.assertEqual(p.funding, 0.0)
        self.assertEqual(p.fund_next, T0 + 6 * HOUR)

    def test_without_next_time_falls_back_to_8h_grid(self):
        p = pos(1, entry_ts=T0 - 60)
        run(p, [(T0 + 7 * HOUR, 0.0001, 0.0), (T0 + 9 * HOUR, 0.0001, 0.0)])
        self.assertGreater(p.funding, 0)

    def test_backtest_uses_actual_settlements(self):
        p = pos(-1)
        rates = {int(T0 + h * 4 * HOUR): 0.001 for h in range(1, 7)}            # выплаты каждые 4 часа
        apply_funding_history(p, T0, T0 + 24 * HOUR, sorted(rates), rates)
        self.assertAlmostEqual(p.funding, 6 * -0.001 * 100)                     # шорт получил 6 выплат


class Books(unittest.TestCase):
    def test_setups_and_scalp_settle_and_survive_restart(self):
        db = sqlite3.connect(":memory:")
        s = PaperSetups(db, SetupParams(), Costs(), log=QUIET)
        p = s.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)
        s.on_tick("AUSDT", 100.0, 0.002, T0 + 60, T0 + HOUR)
        s2 = PaperSetups(db, SetupParams(), Costs(), log=QUIET)                 # рестарт до выплаты
        self.assertEqual((s2.positions["AUSDT"].fund_next, s2.positions["AUSDT"].fund_rate), (T0 + HOUR, 0.002))
        s2.on_tick("AUSDT", 100.0, 0.0001, T0 + HOUR + 120, T0 + 2 * HOUR)      # выплата прошла, пока сканер стоял
        self.assertAlmostEqual(s2.positions["AUSDT"].funding, 0.002 * p.notional)
        sc = PaperScalp(sqlite3.connect(":memory:"), ScalpParams(), Costs(), log=QUIET)
        q = sc.on_card("BUSDT", "Ложный пробой вверх", -1, 5.0, 100.0, T0, atr=2.0, turnover=5e6)
        sc.on_tick("BUSDT", 100.0, -0.01, T0 + 60, T0 + HOUR)                    # шорт при отрицательной ставке платит
        sc.on_tick("BUSDT", 100.0, -0.01, T0 + HOUR + 5, T0 + 2 * HOUR)
        self.assertAlmostEqual(sc.positions["BUSDT"].funding, 0.01 * q.notional)


if __name__ == "__main__":
    unittest.main()
