"""Выходы и размер позиции бумажных ботов (11.11): полный итог по всем сделкам, цель на середине, равный риск и итог в R,
цель в ATR и замок прибыли у бота по сетапам, пауза после стопов, скальп-бот, встречные карточки."""
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market.paper import HOUR, Costs, PaperTrader, Params, sized  # noqa: E402
from polyagent.market.paper_scalp import PaperScalp, ScalpParams, geometry  # noqa: E402
from polyagent.market.paper_setups import PaperSetups, SetupParams, lock_level  # noqa: E402
from polyagent.market.ranges import Range  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

T0 = 1_800_000_000.0
QUIET = lambda *a, **k: None  # noqa: E731
R = Range(lo=100.0, hi=120.0, bars=320, top_touches=5, bot_touches=5, inside=0.97, drift=0.0)


def tick_state(sym, price):
    return SimpleNamespace(symbol=sym, last=SimpleNamespace(last=price, funding=0.0, turnover24h=5e6), range=R, range_ts=time.time())


def open_long(pt, sym="AUSDT", now=None):
    now = now or time.time()
    pt.on_tick(tick_state(sym, 110.0), now)          # середина
    pt.on_tick(tick_state(sym, 101.0), now + 5)      # нижняя зона -> лонг
    return pt.positions[sym]


class RangeBot(unittest.TestCase):
    def test_default_target_is_middle(self):
        pt = PaperTrader(sqlite3.connect(":memory:"), log=QUIET)
        pos = open_long(pt)
        self.assertAlmostEqual(pos.tp, 110.0)                              # середина коридора 100–120
        self.assertAlmostEqual(pos.risk, 100 * (pos.entry - 98.0) / pos.entry)   # риск в $ записан: до стопа 98

    def test_totals_cover_all_trades(self):
        db = sqlite3.connect(":memory:")
        PaperTrader(db, log=QUIET)                                         # создаёт таблицы
        db.executemany("INSERT INTO paper_trades(symbol, side, entry_ts, exit_ts, entry, exit, reason, notional, pnl, ret, fees, funding, lo, hi) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(f"S{i}USDT", 1, T0 + i, T0 + i + 60, 101.0, 98.0, "stop", 100.0, -3.0, -0.03, 0.11, 0.0, 100.0, 120.0) for i in range(350)])
        db.commit()
        pt = PaperTrader(db, log=QUIET)
        s = pt.summary({})
        self.assertEqual((len(pt.trades), s["stats"]["n"]), (350, 350))    # раньше в память и в итог попадали только последние 300
        self.assertAlmostEqual(s["stats"]["total"], -1050.0)
        # риск старых сделок восстановлен из коридора: стоп 98 при входе 101 -> $2.97 на $100
        self.assertAlmostEqual(pt.trades[0].risk, 100 * 3.0 / 101.0)
        self.assertAlmostEqual(s["stats"]["total_r"], 350 * (-3.0 / (100 * 3.0 / 101.0)))
        self.assertEqual(s["stats"]["n_r"], 350)

    def test_retarget_closes_at_market_when_price_is_past_new_target(self):
        db = sqlite3.connect(":memory:")
        pt = PaperTrader(db, p=Params(tp_pos=0.85), log=QUIET)
        now = time.time()
        self.assertAlmostEqual(open_long(pt, now=now).tp, 117.0)
        pt2 = PaperTrader(db, p=Params(tp_pos=0.5), log=QUIET)             # «рестарт» с целью на середине
        self.assertAlmostEqual(pt2.positions["AUSDT"].tp, 110.0)
        pt2.on_tick(tick_state("AUSDT", 115.0), now + 60)                  # цена уже за новой целью
        t = pt2.trades[-1]
        self.assertEqual(t.reason, "tp")
        self.assertAlmostEqual(t.exit, 115.0 * (1 - 0.0005))               # закрыто по рынку (со слиппеджем), а не «лимиткой» по 110
        pos = open_long(pt2, "BUSDT", now + 100)                           # обычная сделка дальше исполняется лимитом по уровню
        pt2.on_tick(tick_state("BUSDT", 112.0), now + 200)
        self.assertAlmostEqual(pt2.trades[-1].exit, pos.tp)

    def test_position_survives_when_its_range_disappears(self):
        """YOFC 11.11: коридор при пересчёте исчез — раньше позиция закрывалась по рынку («range_gone»), теперь живёт по своим
        уровням: стоп, цель, время. Старое поведение — флагом range_gone_exit."""
        logs = []
        pt = PaperTrader(sqlite3.connect(":memory:"), log=logs.append)
        now = time.time()
        pos = open_long(pt, now=now)
        gone = SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=102.0, funding=0.0, turnover24h=5e6), range=None, range_ts=now + 60)
        pt.on_tick(gone, now + 60)
        pt.on_tick(gone, now + 65)
        self.assertIn("AUSDT", pt.positions)                                  # держим
        self.assertEqual(sum("коридор при пересчёте исчез" in x for x in logs), 1)   # в лог — один раз
        gone.last.last = pos.tp + 0.5                                          # цель взята — лимит по уровню, как обычно
        pt.on_tick(gone, now + 120)
        self.assertEqual((pt.trades[-1].reason, pt.trades[-1].exit), ("tp", pos.tp))
        old = PaperTrader(sqlite3.connect(":memory:"), p=Params(range_gone_exit=True), log=QUIET)
        open_long(old, now=now)
        gone.last.last = 102.0
        old.on_tick(gone, now + 60)
        self.assertEqual(old.trades[-1].reason, "range_gone")                 # флагом можно вернуть старое правило

    def test_equal_risk_sizing(self):
        self.assertEqual(sized(100.0, 100.0, 97.0), (100.0, 3.0))          # фиксированная сумма: риск $3
        n, r = sized(100.0, 100.0, 97.0, risk_usd=10.0)
        self.assertAlmostEqual(n, 10 / 0.03)
        self.assertAlmostEqual(r, 10.0)
        n, r = sized(100.0, 100.0, 99.7, risk_usd=10.0, max_notional=1000.0)   # короткий стоп: позиция упирается в потолок
        self.assertAlmostEqual(n, 1000.0)
        self.assertAlmostEqual(r, 3.0)
        pt = PaperTrader(sqlite3.connect(":memory:"), log=QUIET, risk_usd=10.0, max_notional=1000.0)
        pos = open_long(pt)
        self.assertAlmostEqual(pos.risk, 10.0)
        self.assertAlmostEqual(pos.notional, 10.0 / ((pos.entry - 98.0) / pos.entry))
        pt.on_tick(tick_state("AUSDT", 97.0), time.time() + 60)            # стоп
        t = pt.trades[-1]
        self.assertAlmostEqual(t.pnl / t.risk, pt.summary({})["stats"]["total_r"])
        self.assertLess(t.pnl / t.risk, -1.0)                              # стоп с проскальзыванием и комиссиями чуть хуже −1R

    def test_open_positions_are_valued_net_of_exit_costs(self):
        pt = PaperTrader(sqlite3.connect(":memory:"), log=QUIET)
        pos = open_long(pt)
        s = pt.summary({"AUSDT": 105.0})
        gross = 100 * (105.0 / pos.entry - 1) - pos.fees
        self.assertAlmostEqual(s["unrealized"], gross)
        self.assertAlmostEqual(s["unrealized_net"], gross - 100 * (0.00055 + 0.0005))   # закрыть по рынку: тейкер и проскальзывание
        self.assertAlmostEqual(s["unrealized_net_r"], s["unrealized_net"] / pos.risk)
        b = book()
        p2 = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=2.0)
        s2 = b.summary({"AUSDT": 101.0})
        self.assertAlmostEqual(s2["unrealized_net"], s2["unrealized"] - p2.notional * 0.00105)
        sc = scalp()
        p3 = sc.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=2.0, turnover=5e6)
        s3 = sc.summary({"AUSDT": 101.0})
        self.assertAlmostEqual(s3["unrealized_net_r"], (s3["unrealized"] - p3.notional * 0.00105) / p3.risk)


def book(**kw):
    kw.setdefault("stop_mode", "atr")
    return PaperSetups(sqlite3.connect(":memory:"), SetupParams(**kw), Costs(), notional=100.0, log=QUIET)


class SetupsBot(unittest.TestCase):
    def test_target_in_atr_is_a_limit(self):
        b = book()
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=2.0)
        self.assertAlmostEqual(pos.tp, pos.entry + 1.5 * 2.0)              # цель 1.5 ATR
        self.assertAlmostEqual(pos.stop, pos.entry - 2 * 2.0)
        self.assertAlmostEqual(pos.risk, 100 * 4.0 / pos.entry)
        b.on_tick("AUSDT", pos.tp + 0.4, 0.0, T0 + HOUR)
        t = b.trades[-1]
        self.assertEqual(t.reason, "tp")
        self.assertAlmostEqual(t.exit, pos.tp)                             # лимит по уровню
        short = b.on_setup("BUSDT", "x", -1, 8.0, 100.0, T0, atr=2.0)
        self.assertAlmostEqual(short.tp, short.entry - 3.0)

    def test_no_atr_no_target_until_ensure(self):
        b = book()
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0)                  # ATR неизвестен (или позиция открыта до 11.11)
        self.assertEqual((pos.tp, pos.atr), (0.0, 0.0))
        b.ensure_targets("AUSDT", 2.0, 101.0, T0 + 60)                     # медленный цикл принёс ATR
        self.assertAlmostEqual(pos.tp, pos.entry + 3.0)
        self.assertEqual((pos.atr, pos.best), (2.0, 101.0))
        b.ensure_targets("AUSDT", 5.0, 101.0, T0 + 120)                    # второй раз ничего не меняет
        self.assertAlmostEqual(pos.tp, pos.entry + 3.0)
        b.on_setup("BUSDT", "x", -1, 8.0, 100.0, T0)
        b.ensure_targets("BUSDT", 2.0, 90.0, T0 + 60)                      # шорт уже далеко за целью -> закрываем по рынку
        t = b.trades[-1]
        self.assertEqual((t.symbol, t.reason), ("BUSDT", "tp"))
        self.assertAlmostEqual(t.exit, 90.0 * (1 + 0.0005))
        self.assertGreater(t.pnl, 9.0)

    def test_profit_lock(self):
        b = book()
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=2.0)         # вход 100.05, цель 103.05, стоп 96.05
        b.on_tick("AUSDT", 101.5, 0.0, T0 + 60)                            # +0.7 ATR: замок ещё не включён
        self.assertIsNone(lock_level(pos, b.p))
        b.on_tick("AUSDT", 100.2, 0.0, T0 + 120)                           # откат без замка — держим
        self.assertIn("AUSDT", b.positions)
        b.on_tick("AUSDT", 102.6, 0.0, T0 + 180)                           # +1.3 ATR: замок держит 30% хода
        self.assertAlmostEqual(lock_level(pos, b.p), pos.entry + 0.3 * (102.6 - pos.entry))
        self.assertIsNotNone(b.summary({"AUSDT": 102.6})["open"][0]["lock"])
        b.on_tick("AUSDT", 100.7, 0.0, T0 + 240)                           # цена отдала назад больше 70% хода
        t = b.trades[-1]
        self.assertEqual(t.reason, "lock")
        self.assertGreater(t.pnl, 0)                                       # сделка, бывшая в плюсе, закрыта в плюс
        off = book(lock_atr=0.0)
        p2 = off.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=2.0)
        off.on_tick("AUSDT", 102.6, 0.0, T0 + 60)
        off.on_tick("AUSDT", 100.7, 0.0, T0 + 120)
        self.assertIn("AUSDT", off.positions)                              # замок выключен — держим до стопа/цели
        self.assertIsNone(lock_level(p2, off.p))

    def test_pause_after_two_stops(self):
        b = book()
        for i in range(2):
            self.assertIsNotNone(b.on_setup("AUSDT", "x", -1, 8.0, 100.0, T0 + i * 3 * HOUR))
            b.on_tick("AUSDT", 106.0, 0.0, T0 + i * 3 * HOUR + 600)        # стоп 5%
        self.assertEqual([t.reason for t in b.trades], ["stop", "stop"])
        self.assertIsNone(b.on_setup("AUSDT", "x", -1, 9.0, 100.0, T0 + 7 * HOUR))     # третий вход за сутки — пауза
        self.assertIsNotNone(b.on_setup("BUSDT", "x", -1, 9.0, 100.0, T0 + 7 * HOUR))  # другие монеты не трогаем
        self.assertIsNotNone(b.on_setup("AUSDT", "x", -1, 9.0, 100.0, T0 + 30 * HOUR))  # сутки прошли
        free = book(sym_stops_max=0)
        for i in range(3):
            self.assertIsNotNone(free.on_setup("AUSDT", "x", -1, 8.0, 100.0, T0 + i * 3 * HOUR))
            free.on_tick("AUSDT", 106.0, 0.0, T0 + i * 3 * HOUR + 600)

    def test_paused_coin_closes_on_reverse_but_does_not_flip(self):
        b = book()
        for i in range(2):
            b.on_setup("AUSDT", "x", -1, 8.0, 100.0, T0 + i * 3 * HOUR)
            b.on_tick("AUSDT", 106.0, 0.0, T0 + i * 3 * HOUR + 600)
        b.p.sym_stops_max = 3
        b.on_setup("AUSDT", "x", -1, 8.0, 100.0, T0 + 7 * HOUR)            # ещё одна позиция (лимит стопов временно поднят)
        b.p.sym_stops_max = 2
        self.assertIsNone(b.on_setup("AUSDT", "y", 1, 9.0, 99.0, T0 + 10 * HOUR))   # обратная карточка: закрыли, но не перевернулись
        self.assertNotIn("AUSDT", b.positions)
        self.assertEqual(b.trades[-1].reason, "reverse")

    def test_equal_risk(self):
        b = book(risk_usd=5.0)
        pos = b.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=2.0)         # стоп 4.0 от 100.05 -> 4%
        self.assertAlmostEqual(pos.risk, 5.0)
        self.assertAlmostEqual(pos.notional, 5.0 / (4.0 / pos.entry))
        self.assertAlmostEqual(pos.fees, pos.notional * 0.00055)
        b.on_tick("AUSDT", 95.0, 0.0, T0 + HOUR)
        t = b.trades[-1]
        self.assertLess(t.pnl, -5.0)                                       # −1R и издержки
        self.assertGreater(t.pnl, -7.0)
        tight = book(risk_usd=5.0, max_notional=300.0, stop_atr=0.2)
        p2 = tight.on_setup("AUSDT", "x", 1, 8.0, 100.0, T0, atr=1.0)      # стоп 0.2% -> позиция $2500, режем до потолка
        self.assertAlmostEqual(p2.notional, 300.0)

    def test_all_trades_in_stats_and_legacy_rows(self):
        db = sqlite3.connect(":memory:")
        db.executescript("""CREATE TABLE paper_setup_positions (symbol TEXT PRIMARY KEY, side INTEGER, entry REAL, entry_ts REAL,
          notional REAL, stop REAL, tp REAL, deadline REAL, lo REAL, hi REAL, fees REAL, funding REAL, last_check REAL, setup TEXT, score REAL);
          CREATE TABLE paper_setup_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side INTEGER, entry_ts REAL, exit_ts REAL,
          entry REAL, exit REAL, reason TEXT, notional REAL, pnl REAL, ret REAL, fees REAL, funding REAL, lo REAL, hi REAL, setup TEXT, score REAL);""")
        db.execute("INSERT INTO paper_setup_positions VALUES ('OLDUSDT', -1, 100.0, ?, 100.0, 108.0, 0.0, ?, 0, 0, 0.055, 0, ?, 'Снят хай', 9.0)",
                   (T0, T0 + 48 * HOUR, T0))
        db.executemany("INSERT INTO paper_setup_trades(symbol, side, entry_ts, exit_ts, entry, exit, reason, notional, pnl, ret, fees, funding, lo, hi, setup, score) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(f"S{i}USDT", 1, T0 + i, T0 + i + 60, 100.0, 99.0, "stop", 100.0, -1.0, -0.01, 0.11, 0.0, 0.0, 0.0, "x", 7.0) for i in range(600)])
        db.commit()
        b = PaperSetups(db, SetupParams(), Costs(), log=QUIET)             # база со старой схемы: колонки добавляются
        self.assertEqual(len(b.trades), 600)                               # раньше в статистику попадали только последние 500
        pos = b.positions["OLDUSDT"]
        self.assertEqual((pos.atr, pos.tp), (0.0, 0.0))
        self.assertAlmostEqual(pos.risk, 8.0)                              # риск восстановлен по стопу
        b.on_tick("OLDUSDT", 95.0, 0.0, T0 + 60)                           # без ATR цели и замка нет — позиция живёт
        self.assertIn("OLDUSDT", b.positions)
        b.ensure_targets("OLDUSDT", 2.0, 95.0, T0 + 120)                   # ATR пришёл: цель 97 уже пройдена -> закрыли по рынку
        self.assertEqual(b.trades[-1].reason, "tp")


def scalp(**kw):
    return PaperScalp(sqlite3.connect(":memory:"), ScalpParams(**kw), Costs(), log=QUIET)


class ScalpBot(unittest.TestCase):
    def test_geometry_clipped(self):
        p = ScalpParams()
        self.assertEqual(geometry(100.0, 1.0, p), (0.02, 0.02))            # ATR 1%: стоп 2 ATR = 2%, цель 1.5 ATR -> не ближе 2%
        stop, tp = geometry(100.0, 1.8, p)                                 # ATR 1.8%: стоп 3.6%, цель 2.7%
        self.assertAlmostEqual(stop, 0.036)
        self.assertAlmostEqual(tp, 0.027)
        self.assertEqual(geometry(100.0, 4.0, p), (0.05, 0.03))            # бурная монета: стоп не дальше 5%, цель не дальше 3%
        self.assertIsNone(geometry(100.0, 0.5, p))                         # тихая (ATR 0.5%) — не скальпим
        self.assertIsNone(geometry(100.0, None, p))

    def test_entries_only_for_listed_cards_in_their_direction(self):
        s = scalp()
        self.assertIsNone(s.on_card("AUSDT", "Снят хай", -1, 9.0, 100.0, T0, atr=2.0, turnover=5e6))            # не наш вид карточки
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", -1, 9.0, 100.0, T0, atr=2.0, turnover=5e6))  # наш вид, но стрелка не та
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=0.5, turnover=5e6))   # тихая монета
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=2.0, turnover=1e6))   # тонкая монета
        pos = s.on_card("AUSDT", "Ложный пробой вниз", 1, 4.5, 100.0, T0, atr=2.0, turnover=5e6)                # балл не важен
        self.assertEqual(pos.side, 1)
        self.assertAlmostEqual(pos.stop, pos.entry * 0.96)                 # 2 ATR = 4%
        self.assertAlmostEqual(pos.tp, pos.entry * 1.03)                   # 1.5 ATR = 3%
        self.assertAlmostEqual(pos.risk, 3.0)                              # равный риск $3
        self.assertAlmostEqual(pos.notional, 3.0 / 0.04)
        short = s.on_card("BUSDT", "Ложный пробой вверх", -1, 6.0, 50.0, T0, atr=0.6, turnover=5e6)
        self.assertEqual(short.side, -1)
        self.assertAlmostEqual(short.tp, short.entry * 0.98)
        self.assertIsNotNone(s.on_card("CUSDT", "Капитуляция лонгов", 1, 7.0, 10.0, T0, atr=0.2, turnover=5e6))
        st = s.summary({})
        self.assertEqual((st["cards"], st["opened"], st["quiet"], st["thin"]), (5, 3, 1, 1))

    def test_wild_coin_is_skipped(self):
        s = scalp()
        self.assertIsNone(s.on_card("AUSDT", "Капитуляция лонгов", 1, 5.5, 100.0, T0, atr=18.0, turnover=5e7))    # ATR часа 18% цены (INIT 11.11)
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=4.5, turnover=5e7))     # ровно на потолке — тоже нет
        self.assertIsNotNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=4.4, turnover=5e7))  # чуть тише — берём
        st = s.summary({})
        self.assertEqual((st["cards"], st["opened"], st["wild"], st["quiet"]), (3, 1, 2, 0))
        free = scalp(max_atr=0.0)                                                                                 # потолок выключен
        pos = free.on_card("AUSDT", "Капитуляция лонгов", 1, 5.5, 100.0, T0, atr=18.0, turnover=5e7)
        self.assertAlmostEqual(pos.stop, pos.entry * 0.95)                                                        # стоп и цель по-прежнему зажаты
        self.assertAlmostEqual(pos.tp, pos.entry * 1.03)

    def test_exits_cooldown_and_restart(self):
        db = sqlite3.connect(":memory:")
        s = PaperScalp(db, ScalpParams(), Costs(), log=QUIET)
        pos = s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0, atr=2.0, turnover=5e6)
        self.assertIsNone(s.on_card("AUSDT", "Капитуляция лонгов", 1, 8.0, 100.0, T0 + 60, atr=2.0, turnover=5e6))   # уже в позиции
        s.on_tick("AUSDT", pos.tp * 1.002, 0.0, T0 + 600)
        t = s.trades[-1]
        self.assertEqual(t.reason, "tp")
        self.assertAlmostEqual(t.exit, pos.tp)                             # лимит
        self.assertAlmostEqual(t.pnl / t.risk, (0.03 * 75.0 - 75.0 * (0.00055 + 0.0002)) / 3.0)   # +0.75R минус комиссии
        self.assertIsNone(s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0 + 900, atr=2.0, turnover=5e6))  # пауза 30 мин
        p2 = s.on_card("AUSDT", "Ложный пробой вниз", 1, 5.0, 100.0, T0 + 600 + 31 * 60, atr=2.0, turnover=5e6)
        self.assertIsNotNone(p2)
        s.on_tick("AUSDT", 95.0, 0.0, T0 + 3 * HOUR)                       # стоп по рынку
        self.assertEqual(s.trades[-1].reason, "stop")
        self.assertLess(s.trades[-1].pnl / s.trades[-1].risk, -1.0)
        p3 = s.on_card("BUSDT", "Ложный пробой вверх", -1, 5.0, 100.0, T0 + 4 * HOUR, atr=2.0, turnover=5e6)
        s.on_tick("BUSDT", 100.5, 0.0, T0 + 4 * HOUR + 24 * HOUR)          # сутки прошли — выход по времени
        self.assertEqual(s.trades[-1].reason, "time")
        s.on_card("CUSDT", "Ложный пробой вверх", -1, 5.0, 100.0, T0 + 30 * HOUR, atr=2.0, turnover=5e6)
        s2 = PaperScalp(db, ScalpParams(), Costs(), log=QUIET)             # рестарт
        self.assertEqual((len(s2.trades), set(s2.positions)), (3, {"CUSDT"}))
        self.assertEqual(s2.last_exit["BUSDT"], s.last_exit["BUSDT"])
        self.assertEqual(s2.summary({})["stats"]["n"], 3)
        self.assertIsNotNone(p3)


class ConflictingCards(unittest.TestCase):
    def scanner(self):
        sc = Scanner.__new__(Scanner)
        sc.log = QUIET
        sc.paper_setups = PaperSetups(sqlite3.connect(":memory:"), SetupParams(), Costs(), log=QUIET)
        sc.paper_scalp = PaperScalp(sqlite3.connect(":memory:"), ScalpParams(), Costs(), log=QUIET)
        bars = [SimpleNamespace(h=101.0, l=99.0, c=100.0) for _ in range(30)]          # ATR(1ч) = 2
        st = SimpleNamespace(symbol="AUSDT", last=SimpleNamespace(last=100.0, turnover24h=1e7), bars=bars)
        return sc, st

    def test_opposite_cards_in_one_pass_do_nothing_for_setups_book(self):
        sc, st = self.scanner()
        up = SimpleNamespace(name="Ложный пробой вниз", bias=1, score=8.0)
        dn = SimpleNamespace(name="Сжатие у уровня", bias=-1, score=7.5)
        sc._paper_on_cards(st, [up, dn], [up, dn], T0)
        self.assertEqual((len(sc.paper_setups.positions), len(sc.paper_setups.trades)), (0, 0))   # раньше: вход и выход в ту же секунду
        self.assertEqual((sc.paper_scalp.positions, sc.paper_scalp.stats["conflict"]), ({}, 1))   # скальп тоже не входит (11.11, INJ)
        sc2, st2 = self.scanner()
        sc2._paper_on_cards(st2, [up], [up], T0)                                                   # без противоречия — обычный вход
        pos = sc2.paper_setups.positions["AUSDT"]
        self.assertEqual(pos.side, 1)
        self.assertAlmostEqual(pos.tp, pos.entry + 1.5 * 2.0)                                      # цель от ATR часовых свечей монеты
        self.assertEqual(sc2.paper_scalp.positions["AUSDT"].side, 1)

    def test_opposite_card_that_did_not_fire_now_also_blocks(self):
        """INJ 11.11 02:43: «Ложный пробой вниз ↑» сработал, а у монеты уже висит «Снят хай ↓» — входить в лонг нельзя."""
        sc, st = self.scanner()
        up = SimpleNamespace(name="Ложный пробой вниз", bias=1, score=6.0)
        dn = SimpleNamespace(name="Снят хай", bias=-1, score=6.0)
        sc._paper_on_cards(st, [], [up], T0, current=[up, dn])
        self.assertEqual((sc.paper_scalp.positions, sc.paper_scalp.stats["conflict"]), ({}, 1))
        strong = SimpleNamespace(name="Снят лой", bias=1, score=8.0)
        weak = SimpleNamespace(name="Сходятся факторы", bias=-1, score=4.5)                       # слабая встречная, в Telegram не уходит
        sc._paper_on_cards(st, [strong], [], T0, current=[strong, weak])
        self.assertEqual(sc.paper_setups.positions, {})
        sc._paper_on_cards(st, [strong], [], T0 + 60, current=[strong])                            # встречной больше нет — входим
        self.assertEqual(sc.paper_setups.positions["AUSDT"].side, 1)
        sc3, st3 = self.scanner()
        sc3._paper_on_cards(st3, [], [up], T0, current=[up, SimpleNamespace(name="Снят лой", bias=1, score=5.0)])   # попутная не мешает
        self.assertEqual(sc3.paper_scalp.positions["AUSDT"].side, 1)

    def test_existing_position_is_not_flipped_by_conflict(self):
        sc, st = self.scanner()
        up = SimpleNamespace(name="Снят лой", bias=1, score=8.0)
        dn = SimpleNamespace(name="Снят хай", bias=-1, score=9.0)
        sc._paper_on_cards(st, [up], [], T0)
        sc._paper_on_cards(st, [dn, up], [], T0 + 3 * HOUR)
        self.assertEqual(sc.paper_setups.positions["AUSDT"].side, 1)
        sc._paper_on_cards(st, [dn], [], T0 + 4 * HOUR)                                            # одна обратная карточка — переворот как раньше
        self.assertEqual(sc.paper_setups.positions["AUSDT"].side, -1)


if __name__ == "__main__":
    unittest.main()
