"""Сетапы в Telegram: при появлении с баллом от порога, при росте до порога, не дважды и не после рестарта."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market import scanner as scanner_mod  # noqa: E402
from polyagent.market.bybit import Ticker  # noqa: E402
from polyagent.market.scanner import Scanner, SymbolState  # noqa: E402
from polyagent.market.setups import Factor, Setup  # noqa: E402


class FakeApi:
    def open_interest_hist(self, symbol, *a, **k):
        return []

    def account_ratio(self, symbol, *a, **k):
        return 0.5


def setup(score, bias=-1, lean=None):
    return Setup("AUSDT", "Снят хай", bias, score, [Factor("sweep_high", "level", "снят хай", 0, 3.0)], 1.0, 0.0,
                 lean=lean if lean is not None else bias * 3.0)


class SetupTelegram(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (config.MARKET_DB, config.SETUP_TG_MIN_SCORE, config.SETUP_TG_MIN_TURNOVER,
                      scanner_mod.send_telegram, scanner_mod.tg_enabled, scanner_mod.compute_factors, scanner_mod.find_setups)
        config.MARKET_DB = Path(self.tmp.name) / "m.db"
        config.SETUP_TG_MIN_SCORE, config.SETUP_TG_MIN_TURNOVER = 7.0, 5e6
        self.sent = []
        scanner_mod.send_telegram = lambda text: self.sent.append(text) or True
        scanner_mod.tg_enabled = lambda: True
        scanner_mod.compute_factors = lambda inp: []
        self.current = []
        scanner_mod.find_setups = lambda *a, **k: list(self.current)
        self.stop = threading.Event()
        self.stop.set()   # паузы между запросами не ждём
        self.scanners = []

    def tearDown(self):
        for sc in self.scanners:   # Windows не даст удалить открытую базу
            sc.db.close()
        (config.MARKET_DB, config.SETUP_TG_MIN_SCORE, config.SETUP_TG_MIN_TURNOVER, scanner_mod.send_telegram,
         scanner_mod.tg_enabled, scanner_mod.compute_factors, scanner_mod.find_setups) = self.saved
        self.tmp.cleanup()

    def scanner(self, turnover=1e7):
        sc = Scanner(api=FakeApi(), telegram=True, log=lambda *a: None, paper=False)
        self.scanners.append(sc)
        st = SymbolState("AUSDT")
        st.last = Ticker("AUSDT", 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 1.0, turnover, 0.0001)
        sc.symbols["AUSDT"] = st
        return sc, st

    def test_grows_into_telegram_once(self):
        sc, st = self.scanner()
        self.current = [setup(5.0)]
        sc._update_setups(st, self.stop)
        self.assertEqual(self.sent, [])                                  # слабый — только дашборд
        self.current = [setup(7.5)]
        sc._update_setups(st, self.stop)
        self.assertEqual(len(self.sent), 1)                              # дорос — одно сообщение
        self.assertIn("вырос с 5", self.sent[0])
        self.current = [setup(8.0)]
        sc._update_setups(st, self.stop)
        self.assertEqual(len(self.sent), 1)                              # растёт дальше — второй раз не шлём
        tg_ts = sc.db.execute("SELECT tg_ts FROM setups").fetchone()[0]
        self.assertIsNotNone(tg_ts)
        self.assertEqual(sc.db.execute("SELECT kind FROM alerts ORDER BY id").fetchall(),
                         [("setup:Снят хай",), ("setup+:Снят хай",)])

    def test_strong_at_birth_and_restart(self):
        sc, st = self.scanner()
        self.current = [setup(9.5)]
        sc._update_setups(st, self.stop)
        self.assertEqual(len(self.sent), 1)                              # сразу в Telegram
        sc2, st2 = self.scanner()                                        # рестарт: строка восстановлена с tg_ts
        sc2._update_setups(st2, self.stop)
        self.assertEqual(len(self.sent), 1)                              # не дублируем
        sc2.db.execute("UPDATE setups SET tg_ts=NULL")                   # как после старой версии без отметки
        sc2.db.commit()
        sc3, st3 = self.scanner()
        sc3._update_setups(st3, self.stop)
        self.assertEqual(len(self.sent), 2)                              # неотправленный сильный — отправляем
        self.assertNotIn("вырос", self.sent[1])

    def test_paper_setups_enters_on_telegram_card(self):
        sc, st = self.scanner()
        sc.paper_setups = __import__("polyagent.market.paper_setups", fromlist=["PaperSetups"]).PaperSetups(
            sc.db, log=lambda *a: None)
        self.current = [setup(5.0)]
        sc._update_setups(st, self.stop)
        self.assertEqual(sc.paper_setups.positions, {})                 # слабая карточка — без сделки
        self.current = [setup(7.5)]
        sc._update_setups(st, self.stop)
        pos = sc.paper_setups.positions["AUSDT"]                         # дорос, ушёл в Telegram → шорт по уклону −1
        self.assertEqual((pos.side, pos.setup, pos.score), (-1, "Снят хай", 7.5))
        self.current = [setup(8.0)]
        sc._update_setups(st, self.stop)
        self.assertEqual(len(sc.paper_setups.positions), 1)             # повторно не входим

    def test_thin_turnover_and_low_score_stay_out(self):
        sc, st = self.scanner(turnover=3e6)                              # ниже SETUP_TG_MIN_TURNOVER
        self.current = [setup(9.5)]
        sc._update_setups(st, self.stop)
        self.assertEqual(self.sent, [])
        sc, st = self.scanner()
        self.current = [setup(6.5)]                                      # ниже порога 7
        sc._update_setups(st, self.stop)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()


class BiasFlip(unittest.TestCase):
    """Карточка жива, но уклон сменился: бумажный бот получает сигнал (переворот), Telegram второй раз не шлём."""

    def setUp(self):
        SetupTelegram.setUp(self)

    def tearDown(self):
        SetupTelegram.tearDown(self)

    def test_flip_reaches_paper_bot_once(self):
        sc, st = SetupTelegram.scanner(self)
        calls = []

        class FakePaper:
            positions = {}

            def on_setup(self, symbol, name, bias, score, price, now, atr=None, bars=None, **kw):
                calls.append((name, bias, score, bars is not None))
                return None

        sc.paper_setups = FakePaper()
        self.current = [setup(8.0, bias=1)]
        sc._update_setups(st, self.stop)                                  # появилась — в Telegram и в бумагу
        self.current = [setup(8.2, bias=-1, lean=-1.2)]
        sc._update_setups(st, self.stop)                                  # перевес слабый — направление липкое, стрелка не меняется
        self.assertEqual(sc.setup_rows[("AUSDT", "Снят хай")]["bias"], 1)
        self.current = [setup(8.3, bias=-1, lean=-3.0)]
        sc._update_setups(st, self.stop)                                  # перевес сильный, но прошло меньше 2 ч — тоже нет
        self.assertEqual(sc.setup_rows[("AUSDT", "Снят хай")]["bias"], 1)
        self.assertEqual(len(calls), 1)
        sc.setup_rows[("AUSDT", "Снят хай")]["bias_ts"] -= 3 * 3600        # направление держалось 3 часа
        self.current = [setup(8.5, bias=-1, lean=-3.0)]
        sc._update_setups(st, self.stop)                                  # теперь уклон ↓ — бумаге новый сигнал
        self.current = [setup(9.0, bias=-1)]
        sc._update_setups(st, self.stop)                                  # уклон тот же — ничего
        self.assertEqual([(c[1], c[2]) for c in calls], [(1, 8.0), (-1, 8.5)])
        self.assertTrue(all(c[3] for c in calls))                          # свечи для структурного стопа переданы
        self.assertEqual(len(self.sent), 1)                                # в Telegram только первое появление
        kinds = [a["kind"] for a in sc.alerts]
        self.assertIn("setup~:Снят хай", kinds)                            # смена уклона видна в ленте алертов
        self.assertEqual(sc.setup_rows[("AUSDT", "Снят хай")]["bias"], -1)


class ReconcileAfterRestart(unittest.TestCase):
    """После рестарта позиция против живой карточки от порога один раз уходит в бумагу (переворот), дальше только события."""

    def setUp(self):
        SetupTelegram.setUp(self)

    def tearDown(self):
        SetupTelegram.tearDown(self)

    def test_position_against_live_card(self):
        from types import SimpleNamespace
        sc, st = SetupTelegram.scanner(self)
        calls = []

        class FakePaper:
            positions = {"AUSDT": SimpleNamespace(side=1)}               # лонг с прошлого запуска

            def on_setup(self, symbol, name, bias, score, price, now, atr=None, bars=None, **kw):
                calls.append((name, bias, score))
                return None

        sc.paper_setups = FakePaper()
        sc.setup_rows[("AUSDT", "Снят хай")] = {"id": 1, "first_ts": 0.0, "first_price": 1.0, "score": 10.5, "tg_ts": 1.0, "bias": -1}
        self.current = [setup(10.5, bias=-1)]                              # карточка ↓ уже была активна до рестарта
        sc._update_setups(st, self.stop)
        self.assertEqual(calls, [("Снят хай", -1, 10.5)])                  # сверка: бумаге сигнал на переворот
        sc._update_setups(st, self.stop)
        self.assertEqual(len(calls), 1)                                    # второй проход — ничего нового
        self.assertEqual(self.sent, [])                                    # в Telegram карточка повторно не уходит
