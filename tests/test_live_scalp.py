"""Реальный счёт для скальпа мульти-бота (24.11.2026, автор). Второй блок реального счёта: лонги и
шорты, стоп и цель из сигнала, сумма от риска, свои таблицы и своя кнопка. Ни одна заявка никуда не уходит: биржи заменены
подставными объектами, запросы проверяются на подставной сессии."""
import json
import sqlite3
import sys
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market import live_pump as lp  # noqa: E402
from polyagent.market.live_pump import BinanceVenue, BybitVenue, DryVenue, LiveBook, LiveParams, VenueError  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

try:
    from test_live_pump import F, QUIET, FakeFilters, Session, book, job
except ImportError:
    from tests.test_live_pump import F, QUIET, FakeFilters, Session, book, job

SCALP = dict(books=("scalp",), skip_shapes=(), stop=0.05, tp=0.03, hold_h=24.0, leverage=5, prefix="live_scalp", title="скальп",
             env="LIVE_SCALP", sum_env="RISK", risk_usd=10.0, max_positions=20)
q_of = lambda s, i=0: dict(parse_qsl(urlsplit(s.sent[i][1]).query))  # noqa: E731


def scalp(mode="live", db=None, prices=None, notify=None, **params):
    return book(mode=mode, db=db, prices=prices, notify=notify, **{**SCALP, **params})


def armed_scalp(**params):
    b = scalp(**params)
    b.preflight()
    assert b.set_armed(True)["ok"]
    return b


def sjob(symbol="AUSDT", side=1, sd=0.025, td=0.02, price=0.1234, **kw):
    return job(symbol, book="scalp", price=price, shape="Ложный пробой вниз", side=side, sd=sd, td=td, hold_h=24.0, **kw)


class BinanceLong(unittest.TestCase):
    def test_long_is_bought_and_protected_with_sells(self):
        s = Session({"orderId": 5, "executedQty": "405", "avgPrice": "0.1234", "status": "FILLED"}, {"algoId": 77, "algoStatus": "NEW"},
                    {"orderId": 91}, {"orderId": 92, "executedQty": "405", "avgPrice": "0.1250", "status": "FILLED"})
        v = BinanceVenue("K", "S", session=s)
        v.open("AUSDT", 1, 405.0, F, "pa1")
        out = v.protect("AUSDT", 405.0, 0.1204, 0.1258, F, "pa1", side=1)
        v.close_market("AUSDT", 405.0, F, side=1)
        entry, stop, tp, close = (q_of(s, i) for i in range(4))
        self.assertEqual((entry["side"], entry["type"], entry["quantity"]), ("BUY", "MARKET", "405"))
        self.assertEqual((stop["type"], stop["side"], stop["triggerPrice"], stop["closePosition"]), ("STOP_MARKET", "SELL", "0.1204", "true"))
        self.assertEqual((tp["type"], tp["side"], tp["price"], tp["reduceOnly"]), ("LIMIT", "SELL", "0.1258", "true"))
        self.assertEqual((close["side"], close["type"], close["reduceOnly"]), ("SELL", "MARKET", "true"))
        self.assertEqual((out["stop_id"], out["tp_id"]), ("a:77", "o:91"))

    def test_hedge_mode_names_the_long_side(self):
        s = Session({"orderId": 5, "executedQty": "405", "avgPrice": "0.1234", "status": "FILLED"}, {"algoId": 77, "algoStatus": "NEW"}, {"orderId": 91})
        v = BinanceVenue("K", "S", session=s)
        v.hedge = True
        v.open("AUSDT", 1, 405.0, F, "pa1")
        v.protect("AUSDT", 405.0, 0.1204, 0.1258, F, "pa1", side=1)
        self.assertEqual([q_of(s, i)["positionSide"] for i in range(3)], ["LONG", "LONG", "LONG"])
        self.assertNotIn("reduceOnly", q_of(s, 2))                              # в режиме хеджа сторону задаёт positionSide

    def test_long_exit_is_read_from_sells_inside_the_window(self):
        s = Session([{"side": "BUY", "qty": "405", "price": "0.1234"}, {"side": "SELL", "qty": "405", "price": "0.1258"}],
                    [{"incomeType": "COMMISSION", "income": "-0.05", "asset": "USDT"}, {"incomeType": "REALIZED_PNL", "income": "0.97", "asset": "USDT"}])
        got = BinanceVenue("K", "S", session=s).exit_info("AUSDT", 1000.0, side=1, until=2000.0)
        self.assertAlmostEqual(got["exit"], 0.1258)
        self.assertAlmostEqual(got["pnl"], 0.97 - 0.05)
        self.assertEqual([(q_of(s, i)["startTime"], q_of(s, i)["endTime"]) for i in range(2)], [("990000", "2000000")] * 2)

    def test_all_position_sizes_in_one_request(self):
        s = Session([{"symbol": "AUSDT", "positionAmt": "-405"}, {"symbol": "BUSDT", "positionAmt": "12"}, {"symbol": "CUSDT", "positionAmt": "0"}])
        got = BinanceVenue("K", "S", session=s).sizes()
        self.assertEqual(got, {"AUSDT": {"short": 405.0, "long": 0.0}, "BUSDT": {"short": 0.0, "long": 12.0}})
        self.assertEqual(urlsplit(s.sent[0][1]).path, "/fapi/v3/positionRisk")

    def test_position_reports_the_side_that_was_asked(self):
        s = Session([{"positionAmt": "405", "entryPrice": "0.1234", "liquidationPrice": "0.10"}])
        self.assertEqual(BinanceVenue("K", "S", session=s).position("AUSDT", 1), {"short": 0.0, "long": 405.0, "entry": 0.1234, "liq": 0.10})


class BybitLong(unittest.TestCase):
    def test_long_entry_carries_levels_rounded_towards_the_entry(self):
        s = Session({"retCode": 0, "result": {"orderId": "o1"}},
                    {"retCode": 0, "result": {"list": [{"orderId": "o1", "orderStatus": "Filled", "cumExecQty": "405", "avgPrice": "0.1234"}]}})
        v = BybitVenue("K", "S", session=s)
        v.open("AUSDT", 1, 405.0, F, "pa1", stop=0.120315, tp=0.125868)
        body = json.loads(s.sent[0][2]["data"])
        self.assertEqual((body["side"], body["positionIdx"], body["stopLoss"], body["takeProfit"]), ("Buy", 0, "0.1204", "0.1258"))

    def test_hedge_mode_uses_the_long_side_index(self):
        s = Session({"retCode": 0, "result": {"list": [{"positionIdx": 1, "side": "Buy", "size": "10", "avgPrice": "1", "stopLoss": "0.97", "takeProfit": ""},
                                                        {"positionIdx": 2, "side": "", "size": "0"}]}},
                    {"retCode": 0, "result": {"orderId": "o1"}},
                    {"retCode": 0, "result": {"list": [{"orderId": "o1", "orderStatus": "Filled", "cumExecQty": "10", "avgPrice": "1"}]}})
        v = BybitVenue("K", "S", session=s)
        st = v.position("AUSDT", 1)
        self.assertEqual((st["long"], st["short"], st["entry"], st["sl"]), (10.0, 0.0, 1.0, 0.97))
        v.close_market("AUSDT", 10.0, F, side=1)
        body = json.loads(s.sent[1][2]["data"])
        self.assertEqual((body["positionIdx"], body["reduceOnly"], body["side"]), (1, True, "Sell"))

    def test_all_position_sizes_in_one_request(self):
        s = Session({"retCode": 0, "result": {"list": [{"symbol": "AUSDT", "side": "Sell", "size": "405"}, {"symbol": "BUSDT", "side": "Buy", "size": "12"},
                                                        {"symbol": "CUSDT", "side": "", "size": "0"}]}})
        self.assertEqual(BybitVenue("K", "S", session=s).sizes(), {"AUSDT": {"short": 405.0, "long": 0.0}, "BUSDT": {"short": 0.0, "long": 12.0}})
        self.assertIn("settleCoin=USDT", urlsplit(s.sent[0][1]).query)


class DryLong(unittest.TestCase):
    def test_long_target_above_and_stop_below(self):
        prices = {"AUSDT": 1.0}
        d = DryVenue("binance", lambda s: prices.get(s, 0.0))
        d.open("AUSDT", 1, 100.0, F, "c")
        d.protect("AUSDT", 100.0, 0.975, 1.02, F, side=1)
        self.assertEqual((d.position("AUSDT", 1)["long"], d.position("AUSDT", 1)["short"]), (100.0, 0.0))
        prices["AUSDT"] = 1.03                                                 # цена прошла цель: выход по уровню цели
        self.assertEqual(d.position("AUSDT", 1)["long"], 0.0)
        info = d.exit_info("AUSDT", 0, side=1)
        self.assertEqual((info["reason"], info["exit"]), ("tp", 1.02))
        self.assertAlmostEqual(info["pnl"], (1.02 - 1.0) * 100 - (1.0 + 1.02) * 100 * lp.TAKER)
        prices["AUSDT"] = 1.0
        d.open("AUSDT", 1, 100.0, F, "c")
        d.protect("AUSDT", 100.0, 0.975, 1.02, F, side=1)
        prices["AUSDT"] = 0.96                                                 # гэп через стоп: выход по цене рынка, в минус
        d.position("AUSDT", 1)
        info = d.exit_info("AUSDT", 0, side=1)
        self.assertEqual((info["reason"], info["exit"]), ("stop", 0.96))
        self.assertLess(info["pnl"], -4.0)


class ScalpEntry(unittest.TestCase):
    def test_risk_sets_the_size_and_a_long_gets_its_levels(self):
        sent = []
        b = armed_scalp(notify=sent.append)
        v = b.real["binance"]
        b._open(sjob())                                                        # лонг, стоп 2.5%, цель 2%
        pos = b.positions["AUSDT"]
        self.assertEqual((pos.side, pos.qty, pos.stop, pos.tp, pos.stop_id, pos.tp_id), (1, 3241.0, 0.1204, 0.1258, "a:7", "o:8"))   # $10 / 2.5% = $400
        self.assertAlmostEqual(pos.risk, 10.0, delta=0.01)
        self.assertAlmostEqual(pos.deadline - pos.entry_ts, 24 * 3600, delta=1)
        self.assertIn(("prepare", "AUSDT", 5, "isolated"), v.calls)
        self.assertEqual([x[:2] for x in v.sides], [("open", 1), ("protect", 1)])
        text = sent[-1]
        for part in ("реальный счёт · скальп", "LONG Binance 3241", "риск $10.00", "скальп мульти-бота", "Ложный пробой вниз", "стоп 0.1204 на бирже", "до 24 ч"):
            self.assertIn(part, text)
        self.assertEqual(b.db.execute("SELECT symbol, side, sd, td FROM live_scalp_positions").fetchone()[:], ("AUSDT", 1, 0.025, 0.02))

    def test_wide_stop_lowers_the_leverage_and_the_size(self):
        b = armed_scalp(leverage=10)
        b._open(sjob(sd=0.05, td=0.03))
        self.assertIn(("prepare", "AUSDT", 7, "isolated"), b.real["binance"].calls)   # при стопе 5% ликвидация с плечом 10 была бы ближе стопа
        self.assertEqual(b.positions["AUSDT"].qty, 1620.0)                           # $10 / 5% = $200
        c = armed_scalp(max_notional=250.0)
        c._open(sjob(sd=0.02))                                                       # $10 / 2% = $500, но потолок $250
        self.assertEqual(c.positions["AUSDT"].qty, 2025.0)

    def test_nothing_is_sent_without_risk_or_button(self):
        b = scalp(risk_usd=0.0)
        b.preflight()
        self.assertIn("LIVE_SCALP_RISK", b.set_armed(True)["error"])
        b = scalp()
        b.preflight()
        b._open(sjob())                                                        # боевой режим, кнопка не нажата
        self.assertEqual((b.positions, b.real["binance"].calls), ({}, []))
        self.assertIn("торговля выключена кнопкой", b.events[-1]["text"])

    def test_funding_guard_follows_the_side(self):
        b = armed_scalp()
        soon = time.time() + 60
        b._open(sjob(funding=0.006, next_funding=soon))                        # лонг заплатил бы +0.6% через минуту — ждём расчёта
        self.assertEqual((b.positions, len(b.delayed), b.events[-1]["kind"]), ({}, 1, "wait"))
        c = armed_scalp()
        c._open(sjob(funding=-0.006, next_funding=soon))                       # лонгу минусовая ставка платит — входим сразу
        self.assertIn("AUSDT", c.positions)
        d = armed_scalp()
        d._open(sjob(side=-1, funding=-0.006, next_funding=soon))              # шорт при минусовой ставке — ждём
        self.assertEqual(len(d.delayed), 1)


class Leverage(unittest.TestCase):
    """Кросс-маржа и наибольшее плечо монеты."""

    def test_binance_cross_margin_and_the_largest_leverage(self):
        s = Session({"code": 200, "msg": "success"}, [{"symbol": "AUSDT", "brackets": [{"bracket": 1, "initialLeverage": 50}, {"bracket": 2, "initialLeverage": 25}]}],
                    {"leverage": 50, "symbol": "AUSDT"})
        BinanceVenue("K", "S", session=s).prepare("AUSDT", -1, "cross")
        self.assertEqual([urlsplit(u).path for _, u, _ in s.sent], ["/fapi/v1/marginType", "/fapi/v1/leverageBracket", "/fapi/v1/leverage"])
        self.assertEqual((q_of(s, 0)["marginType"], q_of(s, 2)["leverage"]), ("CROSSED", "50"))

    def test_binance_number_above_the_coin_limit_becomes_the_limit(self):
        s = Session({"code": -4046, "msg": "No need to change margin type."}, {"code": -4028, "msg": "Leverage 20 is not valid"},
                    [{"symbol": "AUSDT", "brackets": [{"initialLeverage": 10}]}], {"leverage": 10})
        BinanceVenue("K", "S", session=s).prepare("AUSDT", 20, "isolated")
        self.assertEqual((q_of(s, 0)["marginType"], q_of(s, 1)["leverage"], q_of(s, 3)["leverage"]), ("ISOLATED", "20", "10"))

    def test_binance_refusal_for_another_reason_is_not_hidden(self):
        no = {"code": -4161, "msg": "Leverage reduction is not supported in Isolated Margin Mode with open positions"}
        s = Session({"code": 200, "msg": "success"}, no, [{"symbol": "AUSDT", "brackets": [{"initialLeverage": 50}]}], no)
        with self.assertRaises(VenueError) as cm:
            BinanceVenue("K", "S", session=s).prepare("AUSDT", 2, "isolated")
        self.assertEqual((cm.exception.code, q_of(s, 3)["leverage"]), ("-4161", "2"))   # плечо само не выросло: повтор с тем же числом

    def test_bybit_largest_leverage_comes_from_public_data(self):
        s = Session({"retCode": 0, "result": {"list": [{"leverageFilter": {"maxLeverage": "75.00"}}]}}, {"retCode": 0, "result": {}})
        BybitVenue("K", "S", session=s).prepare("AUSDT", -1, "cross")
        body = json.loads(s.sent[1][2]["data"])
        self.assertEqual((urlsplit(s.sent[1][1]).path, body["buyLeverage"], body["sellLeverage"]), ("/v5/position/set-leverage", "75", "75"))
        s = Session({"retCode": 110043, "retMsg": "leverage not modified"})
        BybitVenue("K", "S", session=s).prepare("AUSDT", 5, "cross")           # плечо уже такое — не ошибка и не повод искать наибольшее
        self.assertEqual(len(s.sent), 1)

    def test_block_passes_cross_and_max_to_the_exchange(self):
        b = armed_scalp(leverage=-1, margin="cross")
        b._open(sjob(sd=0.05, td=0.03))
        self.assertIn(("prepare", "AUSDT", -1, "cross"), b.real["binance"].calls)    # кросс-маржа: плечо по стопу не режется
        c = armed_scalp(leverage=-1)                                                 # изолированная + «наибольшее» = наибольшее безопасное
        c._open(sjob(sd=0.05, td=0.03))
        self.assertIn(("prepare", "AUSDT", 7, "isolated"), c.real["binance"].calls)


class ScalpLifecycle(unittest.TestCase):
    def test_dry_short_takes_the_target_and_dry_long_hits_the_stop(self):
        b = scalp(mode="dry")
        b.prices["BUSDT"] = 0.1234
        b._open(sjob("AUSDT", side=-1, sd=0.03, td=0.02))
        b._open(sjob("BUSDT", side=1, sd=0.025, td=0.02))
        a, c = b.positions["AUSDT"], b.positions["BUSDT"]
        self.assertEqual((a.qty, a.stop, a.tp, c.qty, c.stop, c.tp), (2701.0, 0.1271, 0.1210, 3241.0, 0.1204, 0.1258))
        self.assertEqual([v.calls for v in b.real.values()], [[], []])         # настоящих бирж не касались
        b.prices.update(AUSDT=0.1205, BUSDT=0.1200)
        b._manage()
        short, long_ = b.trades
        self.assertEqual((b.positions, short["reason"], short["exit"], short["side"], long_["reason"], long_["exit"], long_["side"]),
                         ({}, "tp", 0.1210, -1, "stop", 0.12, 1))
        self.assertAlmostEqual(short["pnl"], (0.1234 - 0.1210) * 2701 - (0.1234 + 0.1210) * 2701 * lp.TAKER)
        self.assertAlmostEqual(long_["pnl"], (0.12 - 0.1234) * 3241 - (0.1234 + 0.12) * 3241 * lp.TAKER)
        self.assertEqual(b.db.execute("SELECT COUNT(*), SUM(side) FROM live_scalp_trades").fetchone()[:], (2, 0))

    def test_dry_long_survives_a_restart_as_a_long(self):
        b = scalp(mode="dry")
        b._open(sjob())
        again = LiveBook(b.db, LiveParams(mode="dry", **SCALP), price_of=lambda s: b.prices.get(s, 0.0), log=QUIET, venues=b.real, filters=FakeFilters())
        b.prices["AUSDT"] = 0.1300                                             # выше цели лонга
        again._manage()
        self.assertEqual((again.positions, again.trades[-1]["reason"], again.trades[-1]["exit"]), ({}, "tp", 0.1258))
        self.assertGreater(again.trades[-1]["pnl"], 0)
        row = again.summary()
        self.assertEqual((row["title"], row["env"], row["params"]["risk_usd"]), ("скальп", "LIVE_SCALP", 10.0))

    def test_long_time_exit_sells_and_reason_is_judged_by_the_levels(self):
        b = armed_scalp()
        v = b.real["binance"]
        b._open(sjob())
        b.positions["AUSDT"].deadline = time.time() - 1
        v.info = {"exit": 0.1240, "pnl": 1.5, "fees": 0.3, "funding": 0.0}
        b._manage()
        self.assertEqual((b.positions, b.trades[-1]["reason"]), ({}, "time"))
        self.assertEqual([x[:2] for x in v.sides][-2:], [("close", 1), ("exit_info", 1)])
        b._open(sjob())                                                        # закрылась на бирже, чем — биржа не сказала
        v.pos.clear()
        v.info = {"exit": 0.1205}                                              # почти у стопа 0.1204
        b._manage()
        self.assertEqual(b.trades[-1]["reason"], "stop")
        self.assertAlmostEqual(b.trades[-1]["pnl"], (0.1205 - 0.1234) * 3241 - (0.1234 + 0.1205) * 3241 * lp.TAKER)
        b._open(sjob())
        v.pos.clear()
        v.info = {"exit": 0.1240}                                              # ни стоп, ни цель: закрыли руками
        b._manage()
        self.assertEqual(b.trades[-1]["reason"], "exchange")

    def test_final_numbers_are_asked_for_the_window_of_the_trade(self):
        b = armed_scalp()
        v = b.real["binance"]
        v.offset = 4.9                                                         # часы биржи впереди часов ноутбука
        b._open(sjob())
        v.pos.clear()
        v.info = {"reason": "tp", "exit": 0.1258, "pnl": 7.4, "fees": 0.3, "funding": 0.0}
        b._manage()
        t = b.trades[-1]
        t["exit_ts"] -= 61
        b._finalize()
        call, side, until = v.sides[-1]
        self.assertEqual((call, side, t["final"]), ("exit_info", 1, 1))
        self.assertAlmostEqual(until, t["exit_ts"] + 4.9 + 30)

    def test_many_positions_are_checked_with_one_request(self):
        b = armed_scalp()
        v = b.real["binance"]
        for s in ("AUSDT", "BUSDT", "CUSDT"):
            b.prices[s] = 0.1234
            b._open(sjob(s))
        size = lambda names: {s: {"short": 0.0, "long": b.positions[s].qty} for s in names}   # noqa: E731
        v.calls.clear()
        v.sizes = lambda: size(("AUSDT", "BUSDT", "CUSDT"))
        b._manage()
        self.assertNotIn("position", v.names())                                # общий список подтвердил все три — отдельных запросов нет
        v.sizes = lambda: size(("AUSDT", "BUSDT"))                             # одной монеты в списке нет, но позиция на счёте есть
        b._manage()
        self.assertEqual((v.names().count("position"), len(b.positions)), (1, 3))   # исчезновение перепроверено запросом по монете
        v.pos.pop("CUSDT")
        b._manage()
        self.assertEqual(sorted(b.positions), ["AUSDT", "BUSDT"])


class TwoBlocks(unittest.TestCase):
    def pair(self, mode="dry"):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        prices = {"AUSDT": 0.1234, "BUSDT": 0.1234}
        pump = book(mode=mode, db=db, prices=prices, notional=50.0)
        sc = scalp(mode=mode, db=db, prices=prices)
        pump.peers.append(sc)
        sc.peers.append(pump)
        return pump, sc

    def test_blocks_keep_separate_tables_and_a_busy_coin_goes_to_the_other_exchange(self):
        pump, sc = self.pair()
        pump._open(job())                                                      # пробный шорт разгона по AUSDT на Binance
        sc._open(sjob("AUSDT"))                                                # скальп по той же монете: Binance занят — вход на Bybit
        self.assertEqual((sc.positions["AUSDT"].venue, [e["kind"] for e in sc.events]), ("bybit", ["move", "open"]))
        self.assertIn("другого блока", sc.events[0]["text"])
        sc._open(sjob("BUSDT"))                                                # монета свободна — своя биржа
        pump.filters.missing.add("bybit")
        pump._open(job("BUSDT"))                                               # разгон по монете скальпа, а на Bybit её нет — пропуск
        self.assertNotIn("BUSDT", pump.positions)
        self.assertIn("монеты там нет", pump.events[-1]["text"])
        rows = lambda t: sorted((r[0], r[1]) for r in pump.db.execute(f"SELECT symbol, venue FROM {t}"))   # noqa: E731
        self.assertEqual((rows("live_positions"), rows("live_scalp_positions")),
                         ([("AUSDT", "binance")], [("AUSDT", "bybit"), ("BUSDT", "binance")]))

    def test_trial_position_does_not_move_a_real_trade_of_the_other_block(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        prices = {"AUSDT": 0.1234, "BUSDT": 0.1234}
        sc = scalp(mode="dry", db=db, prices=prices)                           # скальп в пробном режиме, разгон в боевом
        pump = book(mode="live", db=db, prices=prices, notional=50.0)
        pump.peers.append(sc)
        sc.peers.append(pump)
        pump.preflight()
        pump.set_armed(True)
        sc._open(sjob("AUSDT", side=-1))                                       # условная сделка скальпа на Binance
        pump._open(job())                                                      # настоящий шорт разгона её не замечает: своя биржа
        self.assertEqual((pump.positions["AUSDT"].venue, pump.positions["AUSDT"].mode, pump.events[-1]["kind"]), ("binance", "live", "open"))
        pump._open(job("BUSDT"))
        sc._open(sjob("BUSDT"))                                                # а пробный вход с настоящей позицией считается
        self.assertEqual((sc.positions["BUSDT"].venue, sc.positions["BUSDT"].mode), ("bybit", "dry"))

    def test_each_block_has_its_own_button(self):
        pump, sc = self.pair("live")
        pump.preflight()
        sc.preflight()
        self.assertTrue(sc.set_armed(True)["ok"])
        self.assertEqual((sc.armed, pump.armed), (True, False))
        keys = dict(pump.db.execute("SELECT key, value FROM paper_meta").fetchall())
        self.assertEqual(sorted(keys), ["live_scalp_armed"])
        again = LiveBook(pump.db, LiveParams(mode="live", **SCALP), log=QUIET, venues=sc.real, filters=FakeFilters())
        self.assertTrue(again.armed)                                           # кнопка переживает перезапуск

    def test_tables_made_before_longs_get_the_new_columns(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.executescript("""
CREATE TABLE live_positions (symbol TEXT PRIMARY KEY, venue TEXT, book TEXT, mode TEXT, qty REAL, entry REAL, entry_ts REAL, signal_px REAL,
  notional REAL, stop REAL, tp REAL, deadline REAL, stop_id TEXT, tp_id TEXT, shape TEXT, cid TEXT, note TEXT);
CREATE TABLE live_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, venue TEXT, book TEXT, mode TEXT, qty REAL, entry REAL,
  entry_ts REAL, signal_px REAL, exit REAL, exit_ts REAL, reason TEXT, notional REAL, pnl REAL, fees REAL, funding REAL, shape TEXT,
  final INTEGER DEFAULT 0, note TEXT);
INSERT INTO live_positions VALUES ('SAHARAUSDT','binance','pump','dry',17018,0.005876,1.0,0.005876,99.99,0.007345,0.004995,9e9,'dry','dry','','c1','');
INSERT INTO live_trades(symbol, venue, book, mode, qty, entry, entry_ts, signal_px, exit, exit_ts, reason, notional, pnl, fees, funding, shape, final, note)
  VALUES ('OLDUSDT','binance','pump','dry',10,1.0,1.0,1.0,0.85,2.0,'tp',10.0,1.4,0.01,0.0,'',1,'');""")
        prices = {"SAHARAUSDT": 0.0049}
        b = LiveBook(db, LiveParams(mode="dry"), price_of=lambda s: prices.get(s, 0.0), log=QUIET, venues={}, filters=FakeFilters())
        pos = b.positions["SAHARAUSDT"]
        self.assertEqual((pos.side, pos.sd, b.trades[0]["side"], b.trades[0]["risk"]), (-1, 0.0, -1, 0.0))   # старые строки — шорты
        b._manage()                                                            # цена ниже цели шорта — пробная позиция закрывается в плюс
        self.assertEqual((b.positions, b.trades[-1]["reason"], b.trades[-1]["side"]), ({}, "tp", -1))
        self.assertGreater(b.trades[-1]["pnl"], 0)


class ScalpWiring(unittest.TestCase):
    def test_multibot_scalp_trade_goes_to_the_scalp_block(self):
        sc = Scanner.__new__(Scanner)
        sc.log = QUIET
        sc.api = SimpleNamespace(venue=lambda s: "binance_fut" if s == "AUSDT" else "bybit")
        sc.live_scalp = SimpleNamespace(got=[], submit=lambda *a, **k: sc.live_scalp.got.append((a, k)))
        now = 1_800_000_000.0
        st = SimpleNamespace(last=SimpleNamespace(last=0.1234, funding=0.0001, next_funding=now + 900))
        pos = SimpleNamespace(symbol="AUSDT", side=1, entry=0.12346, stop=0.12037, tp=0.12593, deadline=now + 24 * 3600, setup="скальп: Ложный пробой вниз")
        sc._live_scalp_submit(pos, st, now)
        (a, k), = sc.live_scalp.got
        self.assertEqual(a, ("scalp", "AUSDT", "binance", 0.1234, now))
        self.assertEqual((k["side"], k["shape"], k["hold_h"], k["funding"]), (1, "Ложный пробой вниз", 24.0, 0.0001))
        self.assertAlmostEqual(k["sd"], 0.02503, places=4)
        self.assertAlmostEqual(k["td"], 0.02001, places=4)
        sc._live_scalp_submit(None, st, now)                                   # мульти-бот сделку не взял (фильтр, монета занята) — сигнала нет
        self.assertEqual(len(sc.live_scalp.got), 1)
        pos.symbol = "BUSDT"
        sc._live_scalp_submit(pos, st, now)
        self.assertEqual(sc.live_scalp.got[-1][0][2], "bybit")

    def test_button_is_routed_by_the_block(self):
        sc = Scanner.__new__(Scanner)
        self.assertIn("LIVE_SCALP", sc.set_live(True, "scalp")["error"])       # блока скальпа в процессе нет
        sc.live, sc.live_scalp = book(notional=50.0), scalp()
        sc.live.preflight()
        sc.live_scalp.preflight()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sc, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def post(body):
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/live", data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            self.assertEqual(post({"armed": True, "book": "scalp"}), (200, {"ok": True, "armed": True}))
            self.assertEqual((sc.live_scalp.armed, sc.live.armed), (True, False))
            self.assertEqual(post({"armed": True, "book": "другое"})[0], 400)
            self.assertEqual(post({"armed": True}), (200, {"ok": True, "armed": True}))    # без book — блок разгона, как раньше
            self.assertTrue(sc.live.armed)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
