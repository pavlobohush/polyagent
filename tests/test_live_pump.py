"""Реальный счёт для книг разгона и всплеска (24.11.2026, автор). Здесь ни одна заявка никуда не уходит: биржи заменены подставными объектами, а подпись
запросов проверяется на подставной сессии."""
import hashlib
import hmac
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

import requests  # noqa: E402

from polyagent.market import live_pump as lp  # noqa: E402
from polyagent.market.live_pump import (BinanceVenue, BybitVenue, DryVenue, Filters, LiveBook, LiveParams, VenueError, err_text, fmt,  # noqa: E402
                                        max_isolated_leverage, round_step)
from polyagent.market.paper_scalp import PaperScalp, ScalpParams  # noqa: E402
from polyagent.market.pump_fade import PumpFade  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

QUIET = lambda *a, **k: None  # noqa: E731
F = Filters(tick=0.0001, step=1.0, min_qty=1.0, min_notional=5.0)


class FakeFilters:
    def __init__(self, f=F):
        self.f = f
        self.missing: set[str] = set()            # биржи, на которых монеты нет
        self.px: dict[str, float] = {}            # цена монеты на бирже по открытым данным; по умолчанию как в сигнале

    def get(self, venue, symbol):
        return None if venue in self.missing else self.f

    def price(self, venue, symbol):
        return self.px.get(venue, 0.1234)


class FakeVenue:
    """Подставная биржа: помнит вызовы, исполняет вход по заданной цене."""

    def __init__(self, name="binance", price=0.1234, ready=True):
        self.name, self.price, self.is_ready, self.offset = name, price, ready, 0.0
        self.calls: list[tuple] = []
        self.pos: dict[str, dict] = {}            # что «на счёте»
        self.orders = 0                           # чужие ордера по монете
        self.stop_ok, self.tp_ok = True, True
        self.open_error: Exception | None = None  # что бросить на входе
        self.found: dict | None = None            # что вернёт find_order
        self.info: dict = {}                      # что вернёт exit_info
        self.prepare_error: Exception | None = None
        self.sides: list[tuple] = []              # (call, side) for the side-aware calls

    def ready(self):
        return self.is_ready

    def check(self):
        return {"balance": 500.0, "available": 400.0, "hedge": False}

    def position(self, symbol, side=-1):
        self.calls.append(("position", symbol))
        return dict(self.pos.get(symbol) or {"short": 0.0, "long": 0.0, "entry": 0.0, "liq": 0.0})

    def open_orders(self, symbol):
        return self.orders

    def prepare(self, symbol, leverage, margin):
        self.calls.append(("prepare", symbol, leverage, margin))
        if self.prepare_error:
            raise self.prepare_error

    def open(self, symbol, side, qty, f, cid, stop=0.0, tp=0.0):
        self.calls.append(("open", symbol, qty, cid))
        self.sides.append(("open", side, stop, tp))
        if self.open_error:
            raise self.open_error
        self.pos[symbol] = {"short": qty if side < 0 else 0.0, "long": qty if side > 0 else 0.0, "entry": self.price, "liq": 0.0}
        return {"qty": qty, "avg": self.price, "order_id": "1", "status": "FILLED"}

    def find_order(self, symbol, cid, side=-1):
        self.calls.append(("find", symbol, cid))
        return self.found

    def protect(self, symbol, qty, stop, tp, f, cid="", side=-1):
        self.calls.append(("protect", symbol, qty, stop, tp))
        self.sides.append(("protect", side))
        return {"stop_id": "a:7" if self.stop_ok else "", "tp_id": "o:8" if self.tp_ok else "", "errors": [] if self.stop_ok else ["стоп: -1 отказ"]}

    def cancel(self, symbol, stop_id="", tp_id="", side=-1):
        self.calls.append(("cancel", symbol, stop_id, tp_id))
        return []

    def cancel_all(self, symbol, side=-1):
        self.calls.append(("cancel_all", symbol))

    def close_market(self, symbol, qty, f, side=-1):
        self.calls.append(("close", symbol, qty))
        self.sides.append(("close", side))
        self.pos.pop(symbol, None)
        return {"qty": qty, "avg": self.price, "order_id": "2", "status": "FILLED"}

    def exit_info(self, symbol, since, stop_id="", tp_id="", side=-1, until=0.0):
        self.calls.append(("exit_info", symbol))
        self.sides.append(("exit_info", side, until))
        return dict(self.info)

    def names(self):
        return [c[0] for c in self.calls]


def job(symbol="AUSDT", book="pump", venue="binance", price=0.1234, shape="", **kw):
    return {"book": book, "symbol": symbol, "venue": venue, "price": price, "ts": time.time(), "shape": shape, "funding": 0.0,
            "next_funding": 0.0, **kw}


def book(mode="live", db=None, prices=None, notify=None, **params):
    db = db or sqlite3.connect(":memory:", check_same_thread=False)
    prices = prices if prices is not None else {"AUSDT": 0.1234}
    real = {"binance": FakeVenue("binance"), "bybit": FakeVenue("bybit")}
    b = LiveBook(db, LiveParams(mode=mode, **params), price_of=lambda s: prices.get(s, 0.0), log=QUIET, notify=notify, venues=real,
                 filters=FakeFilters())
    b.prices = prices
    return b


def armed(**params):
    b = book(notional=50.0, **params)
    b.preflight()
    assert b.set_armed(True)["ok"]
    return b


class Arithmetic(unittest.TestCase):
    def test_rounding_to_exchange_steps(self):
        self.assertEqual(round_step(0.09 * 1.02, 0.0001), 0.0918)              # 0.0917999… не должно стать 0.0917
        self.assertEqual(round_step(405.99, 1.0), 405.0)
        self.assertEqual(round_step(0.10489, 0.0001, up=True), 0.1049)
        self.assertEqual((fmt(12.5, 0.01), fmt(405.0, 1.0), fmt(0.00001234, 1e-8), fmt(120.0, 10.0)), ("12.50", "405", "0.00001234", "120"))

    def test_isolated_leverage_keeps_liquidation_beyond_the_stop(self):
        self.assertEqual((max_isolated_leverage(0.25), max_isolated_leverage(0.10)), (3, 5))
        b = book(leverage=10)                                                  # 10x изолированно: ликвидация на +10%, стоп на +25% не успел бы
        self.assertEqual(b.p.leverage, 3)
        self.assertEqual(book(leverage=10, margin="keep").p.leverage, 10)      # общую маржу не трогаем — плечо как просили

    def test_error_text_hides_the_signed_query(self):
        e = RuntimeError("Max retries exceeded with url: /fapi/v1/order?symbol=AUSDT&timestamp=1&signature=abcdef (Caused by X)")
        self.assertNotIn("signature", err_text(e))
        self.assertIn("/fapi/v1/order?…", err_text(e))


class Session:
    """Подставная сессия requests: помнит запросы, отвечает из очереди."""

    def __init__(self, *answers):
        self.answers, self.sent, self.headers = list(answers), [], {}

    def request(self, method, url, **kw):
        self.sent.append((method, url, kw))
        return SimpleNamespace(json=lambda a=self.answers.pop(0): a, status_code=200, text="")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)


class BinanceWire(unittest.TestCase):
    def test_request_is_signed_with_exchange_time(self):
        s = Session({"orderId": 5, "executedQty": "405", "avgPrice": "0", "cumQuote": "49.977", "status": "FILLED"})
        v = BinanceVenue("KEY", "SECRET", session=s)
        v.offset = 5.8                                                         # часы ноутбука отстают от биржи на 5.8 с
        got = v.open_short("AUSDT", 405.0, F, "pa1")
        method, url, _ = s.sent[0]
        query = urlsplit(url).query
        body, sig = query.rsplit("&signature=", 1)
        self.assertEqual(sig, hmac.new(b"SECRET", body.encode(), hashlib.sha256).hexdigest())
        q = dict(parse_qsl(body))
        self.assertEqual((method, urlsplit(url).path, q["side"], q["type"], q["quantity"], q["newClientOrderId"]),
                         ("POST", "/fapi/v1/order", "SELL", "MARKET", "405", "pa1"))
        self.assertAlmostEqual(int(q["timestamp"]) / 1000, time.time() + 5.8, delta=2)
        self.assertNotIn("positionSide", q)
        self.assertEqual(s.headers["X-MBX-APIKEY"], "KEY")
        self.assertEqual((got["qty"], round(got["avg"], 4)), (405.0, 0.1234))  # avgPrice «0» — цена из cumQuote / executedQty

    def test_hedge_mode_and_refusals(self):
        s = Session({"code": -2019, "msg": "Margin is insufficient."})
        v = BinanceVenue("K", "S", session=s)
        v.hedge = True
        with self.assertRaises(VenueError) as cm:
            v.open_short("AUSDT", 405.0, F, "pa1")
        self.assertEqual(cm.exception.code, "-2019")
        self.assertEqual(dict(parse_qsl(urlsplit(s.sent[0][1]).query))["positionSide"], "SHORT")

    def test_stop_is_a_conditional_order_for_the_whole_position(self):
        s = Session({"code": -4509, "msg": "GTE can only be used with open positions"}, {"code": -2013, "msg": "нет"},
                    {"algoId": 77, "algoStatus": "NEW"}, {"orderId": 91})
        v = BinanceVenue("K", "S", session=s)
        real_sleep, lp.time.sleep = lp.time.sleep, lambda x: None
        try:
            out = v.protect("AUSDT", 405.0, 0.1542, 0.1049, F, "pa1")
        finally:
            lp.time.sleep = real_sleep
        self.assertEqual((out["stop_id"], out["tp_id"], out["errors"]), ("a:77", "o:91", []))
        stop = dict(parse_qsl(urlsplit(s.sent[0][1]).query))
        self.assertEqual((urlsplit(s.sent[0][1]).path, stop["type"], stop["side"], stop["triggerPrice"], stop["closePosition"], stop["algoType"]),
                         ("/fapi/v1/algoOrder", "STOP_MARKET", "BUY", "0.1542", "true", "CONDITIONAL"))
        tp = dict(parse_qsl(urlsplit(s.sent[3][1]).query))
        self.assertEqual((tp["type"], tp["price"], tp["reduceOnly"], tp["quantity"]), ("LIMIT", "0.1049", "true", "405"))

    def test_cancel_answer_with_code_200_is_not_an_error(self):
        s = Session({"algoId": 7, "code": "200", "msg": "success"}, {"code": -2011, "msg": "Unknown order sent."})
        v = BinanceVenue("K", "S", session=s)
        self.assertEqual(v.cancel("AUSDT", "a:7", "o:8"), [])
        self.assertEqual([urlsplit(u).path for _, u, _ in s.sent], ["/fapi/v1/algoOrder", "/fapi/v1/order"])

    def test_clock_error_resyncs_and_repeats(self):
        s = Session({"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}, {"serverTime": int((time.time() + 6) * 1000)},
                    [{"positionAmt": "-405", "entryPrice": "0.1234", "liquidationPrice": "0.18", "positionSide": "BOTH"}])
        v = BinanceVenue("K", "S", session=s)
        self.assertEqual(v.position("AUSDT"), {"short": 405.0, "long": 0.0, "entry": 0.1234, "liq": 0.18})
        self.assertAlmostEqual(v.offset, 6.0, delta=1)

    def test_exit_numbers_come_from_the_account(self):
        s = Session({"status": "CANCELED"}, {"algoStatus": "FINISHED", "actualOrderId": "55"},
                    [{"side": "SELL", "qty": "405", "price": "0.1234"}, {"side": "BUY", "qty": "405", "price": "0.1550"}],
                    [{"incomeType": "COMMISSION", "income": "-0.025", "asset": "USDT"}, {"incomeType": "COMMISSION", "income": "-0.031", "asset": "USDT"},
                     {"incomeType": "FUNDING_FEE", "income": "-0.40", "asset": "USDT"}, {"incomeType": "REALIZED_PNL", "income": "-12.80", "asset": "USDT"}])
        got = BinanceVenue("K", "S", session=s).exit_info("AUSDT", 1000.0, "a:7", "o:8")
        self.assertEqual(got["reason"], "stop")
        self.assertAlmostEqual(got["exit"], 0.155)
        self.assertAlmostEqual(got["fees"], 0.056)
        self.assertAlmostEqual(got["funding"], -0.40)
        self.assertAlmostEqual(got["pnl"], -12.80 - 0.056 - 0.40)


class BybitWire(unittest.TestCase):
    def test_signature_follows_the_v5_rule(self):
        s = Session({"retCode": 0, "result": {"list": [{"positionIdx": 0, "side": "Sell", "size": "405", "avgPrice": "0.1234", "liqPrice": "",
                                                        "stopLoss": "0.1542", "takeProfit": "0.1049"}]}})
        v = BybitVenue("KEY", "SECRET", session=s)
        self.assertEqual(v.position("AUSDT"), {"short": 405.0, "long": 0.0, "entry": 0.1234, "liq": 0.0, "sl": 0.1542, "tp": 0.1049})
        method, url, kw = s.sent[0]
        h, query = kw["headers"], urlsplit(url).query
        self.assertEqual((method, urlsplit(url).path, query), ("GET", "/v5/position/list", "category=linear&symbol=AUSDT"))
        expect = hmac.new(b"SECRET", (h["X-BAPI-TIMESTAMP"] + "KEY" + "5000" + query).encode(), hashlib.sha256).hexdigest()
        self.assertEqual((h["X-BAPI-SIGN"], h["X-BAPI-API-KEY"], h["X-BAPI-RECV-WINDOW"]), (expect, "KEY", "5000"))

    def test_entry_carries_stop_and_target(self):
        s = Session({"retCode": 0, "result": {"orderId": "o1"}},
                    {"retCode": 0, "result": {"list": [{"orderId": "o1", "orderStatus": "Filled", "cumExecQty": "405", "avgPrice": "0.1230"}]}})
        v = BybitVenue("KEY", "SECRET", session=s)
        got = v.open_short("AUSDT", 405.0, F, "pa1", stop=0.15425, tp=0.10489)
        method, url, kw = s.sent[0]
        body = json.loads(kw["data"])
        self.assertEqual((method, urlsplit(url).path), ("POST", "/v5/order/create"))
        self.assertEqual((body["side"], body["orderType"], body["qty"], body["positionIdx"], body["orderLinkId"], body["stopLoss"], body["takeProfit"],
                          body["tpslMode"]), ("Sell", "Market", "405", 0, "pa1", "0.1542", "0.1049", "Full"))
        h = kw["headers"]
        self.assertEqual(h["X-BAPI-SIGN"], hmac.new(b"SECRET", (h["X-BAPI-TIMESTAMP"] + "KEY" + "5000" + kw["data"]).encode(), hashlib.sha256).hexdigest())
        self.assertEqual((got["qty"], got["avg"], got["status"]), (405.0, 0.123, "Filled"))

    def test_refusal_is_an_error_with_the_exchange_code(self):
        v = BybitVenue("K", "S", session=Session({"retCode": 110007, "retMsg": "ab not enough for new order"}))
        with self.assertRaises(VenueError) as cm:
            v.open_orders("AUSDT")
        self.assertEqual(cm.exception.code, "110007")

    def test_hedge_mode_uses_the_short_side_index(self):
        s = Session({"retCode": 0, "result": {"list": [{"positionIdx": 1, "side": "", "size": "0"}, {"positionIdx": 2, "side": "", "size": "0"}]}},
                    {"retCode": 0, "result": {"orderId": "o1"}},
                    {"retCode": 0, "result": {"list": [{"orderId": "o1", "orderStatus": "Filled", "cumExecQty": "10", "avgPrice": "1"}]}})
        v = BybitVenue("K", "S", session=s)
        v.position("AUSDT")
        v.close_market("AUSDT", 10.0, F)
        body = json.loads(s.sent[1][2]["data"])
        self.assertEqual((body["positionIdx"], body["reduceOnly"], body["side"]), (2, True, "Buy"))


class Entry(unittest.TestCase):
    def test_live_entry_sizes_protects_and_reports(self):
        sent = []
        b = book(notional=50.0, notify=sent.append)
        b.preflight()
        self.assertTrue(b.set_armed(True)["ok"])
        v = b.real["binance"]
        b._open(job())
        pos = b.positions["AUSDT"]
        self.assertEqual((pos.qty, pos.entry, pos.mode, pos.venue, pos.book, pos.stop_id, pos.tp_id), (405.0, 0.1234, "live", "binance", "pump", "a:7", "o:8"))
        self.assertEqual((pos.stop, pos.tp), (0.1542, 0.1049))                 # +25% вниз по шагу цены, −15% вверх по шагу
        self.assertEqual(v.names(), ["position", "prepare", "open", "protect"])
        self.assertEqual(v.calls[1], ("prepare", "AUSDT", 2, "isolated"))
        self.assertAlmostEqual(pos.deadline - pos.entry_ts, 72 * 3600)
        self.assertTrue(any("SHORT Binance 405 @ 0.1234" in x for x in sent))
        again = LiveBook(b.db, LiveParams(mode="live", notional=50.0), log=QUIET, venues=b.real, filters=FakeFilters())   # перезапуск сканера
        self.assertEqual((again.positions["AUSDT"].qty, again.armed), (405.0, True))

    def test_creeping_pumps_are_not_taken(self):
        b = armed()
        b._open(job(shape="creep"))
        self.assertEqual((b.positions, b.real["binance"].calls), ({}, []))
        self.assertIn("ползучий", b.events[-1]["text"])
        b._open(job(shape="stale"))                                            # поздние по умолчанию берём
        self.assertIn("AUSDT", b.positions)
        late = armed(skip_shapes=("creep", "stale"))
        late._open(job(shape="stale"))
        self.assertEqual(late.positions, {})

    def test_nothing_is_sent_until_the_button_is_on(self):
        b = book(notional=50.0)
        b.preflight()
        b._open(job())
        self.assertEqual((b.positions, b.real["binance"].calls), ({}, []))
        self.assertIn("торговля выключена кнопкой", b.events[-1]["text"])
        nosize = book()
        nosize.preflight()
        self.assertEqual(nosize.set_armed(True)["ok"], False)                  # сумма сделки не задана — кнопка не включается
        nokeys = book(notional=50.0)
        for v in nokeys.real.values():
            v.is_ready = False
        nokeys.preflight()
        self.assertEqual(nokeys.set_armed(True)["ok"], False)                  # ни одной биржи с ключами

    def test_venue_without_keys_is_skipped(self):
        b = armed()
        b.real["bybit"].is_ready = False
        b._open(job(venue="bybit"))
        self.assertEqual(b.positions, {})
        self.assertIn("нет ключей Bybit", b.events[-1]["text"])

    def test_busy_coin_is_opened_on_the_other_exchange(self):
        sent = []
        b = armed(notify=sent.append)
        bn, by = b.real["binance"], b.real["bybit"]
        bn.pos["AUSDT"] = {"short": 10.0, "long": 0.0, "entry": 0.12, "liq": 0.0}   # на счёте Binance уже есть шорт (бот фандинга или руками)
        b._open(job())                                                         # автор 24.11
        pos = b.positions["AUSDT"]
        self.assertEqual((pos.venue, pos.qty, "open" in bn.names(), "open" in by.names()), ("bybit", 405.0, False, True))
        self.assertEqual([e["kind"] for e in b.events][-2:], ["move", "open"])
        self.assertIn("монета есть на Bybit, вхожу там", b.events[-2]["text"])
        self.assertIn("SHORT Bybit 405", sent[-1])
        self.assertEqual(b.db.execute("SELECT venue FROM live_positions").fetchone()[0], "bybit")

    def test_busy_coin_is_skipped_when_the_other_exchange_cannot_take_it(self):
        def blocked(setup):
            b = armed()
            b.real["binance"].orders = 1                                       # на Binance по монете висят чужие ордера
            setup(b)
            b._open(job())
            self.assertEqual((b.positions, [v.names().count("open") for v in b.real.values()]), ({}, [0, 0]))
            return b.events[-1]["text"]
        self.assertIn("монеты там нет", blocked(lambda b: b.filters.missing.add("bybit")))
        self.assertIn("другая монета", blocked(lambda b: b.filters.px.update(bybit=0.2)))             # то же название, другая цена
        self.assertIn("её не трогаю", blocked(lambda b: b.real["bybit"].pos.update(AUSDT={"short": 0.0, "long": 5.0, "entry": 0.1, "liq": 0.0})))
        self.assertIn("выключена в настройках", blocked(lambda b: setattr(b.p, "venues", ("binance",))))
        self.assertIn("не прошла проверку связи", blocked(lambda b: b.status["bybit"].update(ok=False)))
        text = blocked(lambda b: b.filters.missing.add("bybit"))
        self.assertIn("ордера по монете — их не трогаю (Binance); на Bybit тоже не вхожу", text)

    def test_public_price_and_only_trading_contracts(self):
        fl = [{"filterType": "PRICE_FILTER", "tickSize": "0.0001"}, {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
              {"filterType": "MIN_NOTIONAL", "notional": "5"}]
        info = {"symbols": [{"symbol": "AUSDT", "status": "TRADING", "filters": fl}, {"symbol": "OLDUSDT", "status": "SETTLING", "filters": fl}]}
        dead = {"retCode": 0, "result": {"list": [{"status": "Closed", "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1"}, "priceFilter": {"tickSize": "0.1"}}]}}
        fc = lp.FilterCache(session=Session(info, info, {"price": "0.1240"}, {"retCode": 0, "result": {"list": [{"lastPrice": "0.1238"}]}}, dead,
                                            {"retCode": 0, "result": {"list": []}}))
        self.assertEqual((fc.get("binance", "AUSDT").tick, fc.get("binance", "OLDUSDT")), (0.0001, None))   # снятый с торгов контракт — не монета для входа
        self.assertEqual((fc.price("binance", "AUSDT"), fc.price("bybit", "AUSDT")), (0.1240, 0.1238))
        self.assertEqual((fc.get("bybit", "DEADUSDT"), fc.price("bybit", "NOUSDT")), (None, 0.0))

    def test_position_without_exchange_stop_is_closed_at_once(self):
        b = armed()
        v = b.real["binance"]
        v.stop_ok = False
        v.info = {"exit": 0.1236, "pnl": -0.13, "fees": 0.05, "funding": 0.0}
        b._open(job())
        self.assertEqual(b.positions, {})
        self.assertEqual(v.names()[-4:], ["cancel_all", "position", "close", "exit_info"])
        self.assertEqual((b.trades[-1]["reason"], b.trades[-1]["pnl"]), ("nostop", -0.13))

    def test_small_size_and_limits(self):
        b = book(notional=3.0)                                                 # $3 при минимуме биржи $5
        b.preflight()
        b.set_armed(True)
        b._open(job())
        self.assertIn("меньше минимальной", b.events[-1]["text"])
        two = armed(max_positions=1)
        two.prices["BUSDT"] = 2.0
        two._open(job())
        two._open(job("BUSDT", price=2.0))
        self.assertEqual(list(two.positions), ["AUSDT"])
        self.assertIn("лимит", two.events[-1]["text"])
        loss = armed(day_loss=20.0)
        loss.trades.append({"mode": "live", "pnl": -25.0, "exit_ts": time.time() - 3600, "fees": 0.0, "funding": 0.0})
        loss._open(job())
        self.assertEqual(loss.positions, {})
        self.assertIn("убыток за 24 часа", loss.events[-1]["text"])

    def test_stale_signal_and_funding_settlement(self):
        b = armed()
        b._open(job(ts=time.time() - 60))                                      # сигнал минутной давности не исполняем
        self.assertIn("устарел", b.events[-1]["text"])
        b._open(job(funding=-0.02, next_funding=time.time() + 40))             # через 40 с спишут 2% — входим после расчёта
        self.assertEqual((b.positions, len(b.delayed)), ({}, 1))
        self.assertAlmostEqual(b.delayed[0]["not_before"] - time.time(), 45, delta=2)
        j = b.delayed.pop()
        j["not_before"] = time.time() - 1                                      # время пришло
        b._open(j)
        self.assertIn("AUSDT", b.positions)
        calm = armed()
        calm._open(job(funding=-0.0001, next_funding=time.time() + 40))        # обычная ставка — не ждём
        self.assertIn("AUSDT", calm.positions)

    def test_lost_answer_is_looked_up_by_our_id(self):
        real_sleep, lp.time.sleep = lp.time.sleep, lambda x: None
        try:
            b = armed()
            v = b.real["binance"]
            v.open_error = requests.ConnectionError("обрыв")
            v.found = {"qty": 405.0, "avg": 0.1231, "order_id": "1", "status": "FILLED"}      # заявка дошла, ответ потерялся
            b._open(job())
            self.assertEqual((b.positions["AUSDT"].entry, b.positions["AUSDT"].stop_id), (0.1231, "a:7"))
            gone = armed()
            gone.real["binance"].open_error = requests.ConnectionError("обрыв")                 # заявка не дошла
            gone._open(job())
            self.assertEqual(gone.positions, {})
            self.assertEqual(gone.db.execute("SELECT COUNT(*) FROM live_positions").fetchone()[0], 0)
            no = armed()
            no.real["binance"].open_error = VenueError(-2019, "Margin is insufficient.")       # отказ биржи — искать нечего
            no._open(job())
            self.assertEqual((no.positions, "find" in no.real["binance"].names()), ({}, False))
        finally:
            lp.time.sleep = real_sleep

    def test_trace_of_an_unrecorded_entry_is_recovered_on_start(self):
        b = armed()
        v = b.real["binance"]
        b._save(lp.LivePos("AUSDT", "binance", "pump", "live", 0.0, 0.0, time.time(), 0.1234, 50.0, 0.0, 0.0, time.time() + 72 * 3600,
                           cid="pa9", note="pending"))
        v.found = {"qty": 405.0, "avg": 0.1234, "order_id": "1", "status": "FILLED"}
        b._recover()
        self.assertEqual((b.positions["AUSDT"].qty, b.positions["AUSDT"].stop_id), (405.0, "a:7"))
        c = armed()
        c._save(lp.LivePos("BUSDT", "binance", "pump", "live", 0.0, 0.0, time.time(), 2.0, 50.0, 0.0, 0.0, time.time(), cid="pa8", note="pending"))
        c._recover()                                                           # биржа такой заявки не знает — след убираем
        self.assertEqual(c.positions, {})


class Lifecycle(unittest.TestCase):
    def test_exchange_closed_the_position(self):
        sent = []
        b = book(notional=50.0, notify=sent.append)
        b.preflight()
        b.set_armed(True)
        v = b.real["binance"]
        b._open(job())
        v.pos.clear()                                                          # стоп на бирже сработал
        v.info = {"reason": "stop", "exit": 0.1550, "pnl": -12.9, "fees": 0.05, "funding": -0.1}
        b._manage()
        t = b.trades[-1]
        self.assertEqual((b.positions, t["reason"], t["exit"], t["pnl"], t["final"]), ({}, "stop", 0.155, -12.9, 0))
        self.assertIn(("cancel", "AUSDT", "a:7", "o:8"), v.calls)             # оставшийся ордер снят
        t["exit_ts"] -= 61                                                     # через минуту биржа отдала комиссии и фандинг
        v.info = {"exit": 0.1551, "pnl": -13.4, "fees": 0.06, "funding": -0.45}
        b._finalize()
        row = b.db.execute("SELECT pnl, funding, final FROM live_trades").fetchone()
        self.assertEqual((t["pnl"], tuple(row)), (-13.4, (-13.4, -0.45, 1)))
        self.assertTrue(any("итог по счёту: -13.40$" in x for x in sent))

    def test_time_exit_closes_by_market(self):
        b = armed()
        v = b.real["binance"]
        b._open(job())
        b.positions["AUSDT"].deadline = time.time() - 1
        v.info = {"exit": 0.12, "pnl": 1.3, "fees": 0.05, "funding": 0.0}
        b._manage()
        self.assertEqual((b.positions, b.trades[-1]["reason"]), ({}, "time"))
        self.assertEqual(v.names()[-5:], ["position", "cancel", "position", "close", "exit_info"])

    def test_partial_target_fill_updates_the_size(self):
        b = armed()
        b._open(job())
        b.real["binance"].pos["AUSDT"]["short"] = 200.0
        b._manage()
        self.assertEqual(b.positions["AUSDT"].qty, 200.0)

    def test_missing_target_is_done_by_the_bot(self):
        b = armed()
        v = b.real["binance"]
        v.tp_ok = False
        b._open(job())
        self.assertEqual(b.positions["AUSDT"].tp_id, "")
        b._manage()
        self.assertIn("AUSDT", b.positions)                                    # цена выше цели — держим
        b.prices["AUSDT"] = 0.10
        b._manage()
        self.assertEqual((b.positions, b.trades[-1]["reason"]), ({}, "tp_bot"))

    def test_one_broken_coin_does_not_stop_the_others(self):
        b = armed()
        b.prices["BUSDT"] = 2.0
        b._open(job())
        b._open(job("BUSDT", price=2.0))
        v = b.real["binance"]
        v.pos.pop("BUSDT")
        real = v.position
        v.position = lambda s, side=-1: (_ for _ in ()).throw(requests.ConnectionError("обрыв")) if s == "AUSDT" else real(s, side)
        b._manage()
        self.assertEqual(list(b.positions), ["AUSDT"])                         # вторая монета закрыта, первая ждёт связи
        self.assertEqual(b.trades[-1]["symbol"], "BUSDT")


class DryRun(unittest.TestCase):
    def test_dry_mode_trades_on_ticker_prices_without_keys(self):
        b = book(mode="dry")
        for v in b.real.values():
            v.is_ready = False
        b._open(job())                                                         # кнопка и сумма не нужны: $100, как на бумаге
        pos = b.positions["AUSDT"]
        self.assertEqual((pos.mode, pos.qty, pos.stop_id), ("dry", 810.0, "dry"))
        self.assertEqual([v.calls for v in b.real.values()], [[], []])         # настоящих бирж не касались
        again = LiveBook(b.db, LiveParams(mode="dry"), price_of=lambda s: b.prices.get(s, 0.0), log=QUIET, venues=b.real, filters=FakeFilters())
        b.prices["AUSDT"] = 0.1040                                             # цена дошла до цели −15%
        again._manage()
        t = again.trades[-1]
        self.assertEqual((again.positions, t["reason"], t["exit"], t["mode"], t["final"]), ({}, "tp", 0.1049, "dry", 1))
        self.assertAlmostEqual(t["pnl"], (0.1234 - 0.1049) * 810 - (0.1234 + 0.1049) * 810 * 0.0005)
        s = again.summary()
        self.assertEqual((s["mode"], s["stats"]["dry"]["n"], s["stats"]["live"]["n"], s["open"]), ("dry", 1, 0, []))

    def test_dry_stop_and_summary_rows(self):
        prices = {"AUSDT": 1.0}
        d = DryVenue("binance", lambda s: prices.get(s, 0.0))
        d.open_short("AUSDT", 100.0, F, "c")
        d.protect("AUSDT", 100.0, 1.25, 0.85, F)
        self.assertEqual(d.position("AUSDT")["short"], 100.0)
        prices["AUSDT"] = 1.30                                                 # гэп через стоп: выход по цене рынка
        self.assertEqual(d.position("AUSDT")["short"], 0.0)
        info = d.exit_info("AUSDT", 0)
        self.assertEqual((info["reason"], info["exit"]), ("stop", 1.30))
        b = book(mode="dry")
        b._open(job())
        row = b.summary()["open"][0]
        self.assertEqual((row["symbol"], row["venue"], row["book"], row["mode"]), ("AUSDT", "binance", "pump", "dry"))

    def test_off_mode_takes_nothing_new(self):
        b = book(mode="off")
        b.submit("pump", "AUSDT", "binance", 0.1234, time.time())
        self.assertTrue(b.q.empty())
        live = book(mode="dry", books=("pump",))
        live.submit("spike", "AUSDT", "binance", 0.1234, time.time())          # книга всплеска выключена в настройках
        self.assertTrue(live.q.empty())
        live.submit("pump", "AUSDT", "binance", 0.1234, time.time(), shape="stale", funding=-0.001, next_funding=5.0)
        self.assertEqual(live.q.get_nowait()["shape"], "stale")


class ScannerWiring(unittest.TestCase):
    def scanner(self):
        try:
            from test_pump_fade import book as paper_book, quiet_bars
        except ImportError:
            from tests.test_pump_fade import book as paper_book, quiet_bars
        sc = Scanner.__new__(Scanner)
        sc.log = QUIET
        sc.paper_pump, sc.pump, sc.tradfi = paper_book(), PumpFade(), {"SOXLUSDT"}
        sc.api = SimpleNamespace(venue=lambda s: "binance_fut" if s == "AUSDT" else "bybit")
        sc.live = SimpleNamespace(got=[], submit=lambda *a, **k: sc.live.got.append((a, k)))
        return sc, quiet_bars

    def feed(self, sc, bars, sym, ticks):
        st = SimpleNamespace(symbol=sym, bars=bars())
        t0 = 1_800_000_000.0
        for i, (p, turn) in enumerate(ticks):
            sc._pump_fade(st, SimpleNamespace(last=p, turnover24h=turn, funding=-0.003, next_funding=t0 + 900), t0 + 10 * (i + 1))

    def test_paper_entry_is_passed_to_the_live_book(self):
        sc, bars = self.scanner()
        self.feed(sc, bars, "AUSDT", [(1.0, 1e6), (1.13, 1.0e7)])
        (a, k), = sc.live.got
        self.assertEqual(a[:4], ("pump", "AUSDT", "binance", 1.13))
        self.assertEqual((k["shape"], k["funding"]), ("", -0.003))
        self.feed(sc, bars, "BUSDT", [(1.0, 1e6), (1.13, 1.0e7)])
        self.assertEqual(sc.live.got[-1][0][2], "bybit")                       # монеты нет на Binance — биржа Bybit

    def test_no_paper_entry_no_live_signal(self):
        sc, bars = self.scanner()
        self.feed(sc, bars, "SOXLUSDT", [(1.0, 1e6), (1.13, 1.0e7)])           # токен акции — бумажная книга не входит
        self.assertEqual(sc.live.got, [])
        plain = Scanner.__new__(Scanner)                                       # книги реального счёта нет вовсе
        self.assertEqual(plain.set_live(True)["ok"], False)

    def test_dashboard_button(self):
        sc = Scanner.__new__(Scanner)
        sc.live = book(notional=50.0)
        sc.live.preflight()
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
            self.assertEqual(post({"armed": True}), (200, {"ok": True, "armed": True}))
            self.assertEqual(post({"armed": "да"})[0], 400)                    # не true/false — ничего не меняем
            self.assertTrue(sc.live.armed)
            self.assertEqual(post({"armed": False}), (200, {"ok": True, "armed": False}))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
