"""Реальный счёт для книг «Разгон тихих монет» и «Всплеск часа» (24.11.2026).

Что делает. Когда бумажная книга разгона или всплеска открыла шорт, сканер кладёт сигнал сюда (`submit`). Отдельный поток
(`run`) проверяет его и открывает такой же шорт на бирже монеты — Binance USDT-M или Bybit linear:
  1. форма разгона не из списка пропуска (по умолчанию не берём «ползучие»), по монете нет нашей позиции, лимиты не выбраны;
  2. на счёте по монете нет чужой позиции и чужих ордеров (на том же счёте Binance работает бот фандинга — его не трогаем)
     и её не держит другой блок; если монета на своей бирже занята — вход переносится на другую биржу, когда монета там
     торгуется по той же цене и свободна (`_other_ok`), иначе пропуск;
  3. если до расчёта фандинга меньше `fund_guard_s` секунд, а ставка сильно отрицательная — ждём расчёта: шорт заплатил бы
     её сразу, и в эти секунды на той же монете может входить бот фандинга;
  4. маржа и плечо монеты (Binance: изолированная, плечо `leverage`), рыночная продажа на сумму `notional`;
  5. сразу после исполнения — стоп на бирже (+25% от цены входа) и цель (−15%). Если стоп на бирже не встал, позиция тут же
     закрывается по рынку: без стопа на бирже она не остаётся ни на секунду дольше, чем нужно;
  6. дальше раз в `poll_sec` секунд сверка с биржей: закрылась (цель, стоп, вручную) — записываем итог по данным биржи и
     снимаем оставшийся ордер; вышел срок (72 часа) — закрываем по рынку.
Стоп и цель стоят на бирже, поэтому сработают и при выключенном ноутбуке; только выход по сроку ждёт запуска сканера.

Режимы (`LIVE_PUMP`): `dry` — пробный: заявки не отправляются, исполнение считается по цене тикера, но шаги цены и объёма,
минимальная сумма и лимиты — настоящие; `live` — боевой; `0` — новых сделок нет (уже открытые боевые сопровождаются).
В боевом режиме новые сделки открываются только после кнопки «Торговля: вкл» на дашборде (состояние хранится в
paper_meta и переживает перезапуск). Сумма сделки в боевом режиме задаётся явно (`LIVE_PUMP_NOTIONAL`) — без неё входов нет.

Ключи: BINANCE_API_KEY / BINANCE_API_SECRET и BYBIT_API_KEY / BYBIT_API_SECRET в polyagent/.env, кладёт владелец счёта.
Часы ноутбука отстают от бирж на несколько секунд — время подписи считается от часов биржи (`sync_clock`).

Второй блок — скальп мульти-бота (24.11.2026, автор). Это тот же `LiveBook` с другими настройками
(`LiveParams.prefix="live_scalp"`): свои таблицы и своя кнопка, сигнал несёт сторону (лонг или шорт), расстояния до стопа и
цели и срок, сумма сделки считается от риска (`risk_usd / расстояние до стопа`). Два блока не берут одну монету (`peers`) и
входят по очереди (`ENTRY_LOCK`). Биржевые адаптеры умеют обе стороны: `open(symbol, side, …)`, `protect(…, side=)`,
`close_market(…, side=)`; `open_short` оставлен для книг разгона.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, fields
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from urllib.parse import urlencode

import requests

BINANCE = "https://fapi.binance.com"
BYBIT = "https://api.bybit.com"
HOUR = 3600.0
TAKER = 0.0005                    # комиссия тейкера — только для оценки в пробном режиме
ARMED_KEY = "live_armed"
SHAPE_RU = {"": "резкий", "stale": "поздний", "creep": "ползучий"}
VENUE_RU = {"binance": "Binance", "bybit": "Bybit"}
REASON_RU = {"tp": "цель", "stop": "стоп", "time": "срок", "exchange": "закрыта не ботом", "nostop": "стоп на бирже не встал",
             "stop_bot": "стоп ботом", "tp_bot": "цель ботом"}


# ---------------- чистая арифметика ----------------
def round_step(x: float, step: float, up: bool = False) -> float:
    """Число, округлённое к шагу биржи: вниз (по умолчанию) или вверх."""
    q = Decimal(str(step))
    return float((Decimal(str(round(x, 12))) / q).quantize(Decimal(1), rounding=ROUND_UP if up else ROUND_DOWN) * q)


def fmt(x: float, step: float) -> str:
    """Число строкой с точностью шага (биржи не принимают лишние знаки)."""
    places = max(0, -Decimal(str(step)).normalize().as_tuple().exponent)
    return f"{x:.{places}f}"


def err_text(e: Exception) -> str:
    """Текст ошибки для журнала: без строки запроса (в ней подпись и время)."""
    return re.sub(r"\?\S*", "?…", f"{type(e).__name__}: {e}")[:160]


@dataclass
class Filters:
    tick: float
    step: float
    min_qty: float
    min_notional: float
    max_qty: float = 0.0          # потолок рыночного ордера; 0 — неизвестен


class VenueError(RuntimeError):
    """Биржа ответила отказом: заявка НЕ принята (в отличие от обрыва связи, когда судьба заявки неизвестна)."""

    def __init__(self, code, msg):
        super().__init__(f"{code} {msg}")
        self.code = str(code)


class FilterCache:
    """Шаги цены и объёма монет из открытых данных бирж (ключи не нужны); обновляются раз в час."""

    def __init__(self, session: requests.Session | None = None, ttl: float = 3600.0, timeout: float = 15.0):
        self.s, self.ttl, self.timeout = session or requests.Session(), ttl, timeout
        self._bn: dict[str, Filters] = {}
        self._bn_ts = 0.0
        self._by: dict[str, tuple[float, Filters]] = {}

    def get(self, venue: str, symbol: str) -> Filters | None:
        now = time.time()
        if venue == "binance":
            if now - self._bn_ts > self.ttl or symbol not in self._bn:
                self._bn, self._bn_ts = self._binance_all(), now
            return self._bn.get(symbol)
        hit = self._by.get(symbol)
        if hit and now - hit[0] <= self.ttl:
            return hit[1]
        f = self._bybit(symbol)
        if f:
            self._by[symbol] = (now, f)
        return f

    def _binance_all(self) -> dict[str, Filters]:
        info = self.s.get(BINANCE + "/fapi/v1/exchangeInfo", timeout=self.timeout).json()
        out = {}
        for s in info.get("symbols", []):
            if s.get("status") not in (None, "TRADING"):      # снятые с торгов и ещё не запущенные контракты — не монета для входа
                continue
            fl = {x.get("filterType"): x for x in s.get("filters", [])}
            try:
                lot, mkt = fl["LOT_SIZE"], fl.get("MARKET_LOT_SIZE") or {}
                out[s["symbol"]] = Filters(tick=float(fl["PRICE_FILTER"]["tickSize"]),
                                           step=max(float(lot["stepSize"]), float(mkt.get("stepSize") or 0)),
                                           min_qty=max(float(lot["minQty"]), float(mkt.get("minQty") or 0)),
                                           min_notional=float((fl.get("MIN_NOTIONAL") or {}).get("notional") or 5),
                                           max_qty=float(mkt.get("maxQty") or 0))
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def _bybit(self, symbol: str) -> Filters | None:
        d = self.s.get(BYBIT + "/v5/market/instruments-info", params={"category": "linear", "symbol": symbol}, timeout=self.timeout).json()
        rows = (d.get("result") or {}).get("list") or []
        if not rows or rows[0].get("status") not in (None, "Trading"):
            return None
        try:
            lot, pf = rows[0]["lotSizeFilter"], rows[0]["priceFilter"]
            return Filters(tick=float(pf["tickSize"]), step=float(lot["qtyStep"]), min_qty=float(lot["minOrderQty"]),
                           min_notional=float(lot.get("minNotionalValue") or 5), max_qty=float(lot.get("maxMktOrderQty") or 0))
        except (KeyError, ValueError, TypeError):
            return None

    def price(self, venue: str, symbol: str) -> float:
        """Последняя цена монеты на бирже из открытых данных (ключи не нужны); 0 — цены нет. Нужна, когда вход переносится
        на другую биржу: цена там должна совпадать с ценой сигнала, иначе под тем же названием торгуется другая монета."""
        try:
            if venue == "binance":
                return float(self.s.get(BINANCE + "/fapi/v1/ticker/price", params={"symbol": symbol}, timeout=self.timeout).json().get("price") or 0)
            d = self.s.get(BYBIT + "/v5/market/tickers", params={"category": "linear", "symbol": symbol}, timeout=self.timeout).json()
            rows = (d.get("result") or {}).get("list") or []
            return float(rows[0].get("lastPrice") or 0) if rows else 0.0
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            return 0.0


# ---------------- Binance USDT-M ----------------
class BinanceVenue:
    """Шорт на Binance USDT-M: рыночный вход, стоп — условный ордер Algo Service на всю позицию (closePosition), цель —
    лимитка reduceOnly. Идентификаторы ордеров: «o:…» — обычный ордер, «a:…» — условный (algo)."""
    name = "binance"

    def __init__(self, key: str = "", secret: str = "", session: requests.Session | None = None, timeout: float = 10.0,
                 stop_by: str = "last"):
        self.key, self.secret, self.timeout = key, secret, timeout
        self.s = session or requests.Session()
        if key:
            self.s.headers["X-MBX-APIKEY"] = key
        self.offset = 0.0             # часы биржи минус часы компьютера, секунды
        self.hedge = False
        self.working = "MARK_PRICE" if stop_by == "mark" else "CONTRACT_PRICE"

    def ready(self) -> bool:
        return bool(self.key and self.secret)

    def sync_clock(self) -> None:
        t0 = time.time()
        d = self.s.get(BINANCE + "/fapi/v1/time", timeout=self.timeout).json()
        self.offset = d["serverTime"] / 1000 - (t0 + time.time()) / 2

    def _signed(self, method: str, path: str, _retry: bool = True, **params):
        p = dict(params, recvWindow=5000, timestamp=int((time.time() + self.offset) * 1000))
        qs = urlencode(p)
        sig = hmac.new(self.secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        r = self.s.request(method, f"{BINANCE}{path}?{qs}&signature={sig}", timeout=self.timeout)
        try:
            d = r.json()
        except ValueError:
            raise VenueError(r.status_code, (r.text or "")[:120]) from None
        if isinstance(d, dict) and "msg" in d and str(d.get("code", 0)) not in ("0", "200"):
            if str(d.get("code")) == "-1021" and _retry:      # время запроса вне окна: заявка не принята — сверяем часы и повторяем
                self.sync_clock()
                return self._signed(method, path, False, **params)
            raise VenueError(d.get("code"), d.get("msg"))
        return d

    def check(self) -> dict:
        """Проверка связи без заявок: часы, баланс USDT, режим позиций."""
        self.sync_clock()
        usdt = next((b for b in self._signed("GET", "/fapi/v2/balance") if b.get("asset") == "USDT"), {})
        self.hedge = bool(self._signed("GET", "/fapi/v1/positionSide/dual").get("dualSidePosition"))
        return {"balance": float(usdt.get("balance") or 0), "available": float(usdt.get("availableBalance") or 0), "hedge": self.hedge}

    def position(self, symbol: str, side: int = -1) -> dict:
        """Объём позиции по монете в обе стороны; цена входа и ликвидации — той стороны, о которой спрашивают."""
        rows = self._signed("GET", "/fapi/v2/positionRisk", symbol=symbol)
        out = {"short": 0.0, "long": 0.0, "entry": 0.0, "liq": 0.0}
        for x in rows if isinstance(rows, list) else []:
            amt = float(x.get("positionAmt") or 0)
            if amt < 0:
                out["short"] += -amt
            elif amt > 0:
                out["long"] += amt
            if amt * side > 0:
                out["entry"], out["liq"] = float(x.get("entryPrice") or 0), float(x.get("liquidationPrice") or 0)
        return out

    def sizes(self) -> dict:
        """Размеры всех открытых позиций счёта одним запросом: {монета: {"short": объём, "long": объём}}. Это подсказка для
        сверки, когда монет много: «позиция на месте» берём отсюда, а её исчезновение всегда перепроверяется запросом по монете."""
        out: dict[str, dict] = {}
        for x in self._signed("GET", "/fapi/v3/positionRisk"):
            amt = float(x.get("positionAmt") or 0)
            if amt:
                out.setdefault(x.get("symbol", ""), {"short": 0.0, "long": 0.0})["long" if amt > 0 else "short"] += abs(amt)
        return out

    def open_orders(self, symbol: str) -> int:
        n = len(self._signed("GET", "/fapi/v1/openOrders", symbol=symbol))
        try:
            d = self._signed("GET", "/fapi/v1/openAlgoOrders", symbol=symbol)
            n += len(d if isinstance(d, list) else (d.get("orders") or d.get("data") or []))
        except Exception:                                     # noqa: BLE001 — условных может не быть вовсе; обычные уже посчитаны
            pass
        return n

    def max_leverage(self, symbol: str) -> int:
        """Наибольшее плечо монеты для этого счёта (первая ступень — наши суммы в сотни долларов в неё укладываются)."""
        d = self._signed("GET", "/fapi/v1/leverageBracket", symbol=symbol)
        row = (d[0] if isinstance(d, list) and d else d) or {}
        return max((int(b.get("initialLeverage") or 0) for b in (row.get("brackets") or []) if isinstance(b, dict)), default=0)

    def prepare(self, symbol: str, leverage: int, margin: str) -> None:
        """Маржа и плечо монеты перед входом. margin: isolated — изолированная, cross — общая (кросс), keep — не трогать.
        leverage: число; 0 — не трогать; −1 — наибольшее для монеты. Число выше допустимого для монеты заменяется наибольшим."""
        kind = {"isolated": "ISOLATED", "cross": "CROSSED"}.get(margin)
        if kind:
            try:
                self._signed("POST", "/fapi/v1/marginType", symbol=symbol, marginType=kind)
            except VenueError as e:
                if e.code != "-4046":                         # −4046: маржа уже такая
                    raise
        if not leverage:
            return
        if leverage > 0:
            try:
                self._signed("POST", "/fapi/v1/leverage", symbol=symbol, leverage=int(leverage))
                return
            except VenueError:                                # возможно, плечо выше допустимого для монеты — смотрим наибольшее
                pass
        top = self.max_leverage(symbol)
        if top <= 0:
            raise VenueError("leverage", "биржа не отдала наибольшее плечо монеты")
        self._signed("POST", "/fapi/v1/leverage", symbol=symbol, leverage=min(top, int(leverage)) if leverage > 0 else top)

    def _fill(self, symbol: str, d: dict) -> dict:
        num = lambda k: float(d.get(k) or 0)                  # noqa: E731
        qty, avg = num("executedQty"), num("avgPrice")
        if qty > 0 and avg <= 0 and num("cumQuote") > 0:      # Binance бывает отдаёт avgPrice «0» при исполненном объёме
            avg = num("cumQuote") / qty
        if qty > 0 and avg <= 0:
            avg = self._avg_of_order(symbol, d.get("orderId"))
        return {"qty": qty, "avg": avg, "order_id": str(d.get("orderId") or ""), "status": d.get("status", "")}

    def _avg_of_order(self, symbol: str, order_id) -> float:
        try:
            rows = [x for x in self._signed("GET", "/fapi/v1/userTrades", symbol=symbol, limit=100) if str(x.get("orderId")) == str(order_id)]
            q = sum(float(x["qty"]) for x in rows)
            return sum(float(x["qty"]) * float(x["price"]) for x in rows) / q if q else 0.0
        except Exception:                                     # noqa: BLE001
            return 0.0

    def open(self, symbol: str, side: int, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        """Рыночный вход: side −1 — шорт (продажа), +1 — лонг (покупка). Стоп и цель ставятся отдельно (`protect`)."""
        o = dict(symbol=symbol, side="BUY" if side > 0 else "SELL", type="MARKET", quantity=fmt(qty, f.step), newOrderRespType="RESULT",
                 newClientOrderId=cid)
        if self.hedge:
            o["positionSide"] = "LONG" if side > 0 else "SHORT"
        return self._fill(symbol, self._signed("POST", "/fapi/v1/order", **o))

    def open_short(self, symbol: str, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        return self.open(symbol, -1, qty, f, cid, stop, tp)

    def find_order(self, symbol: str, cid: str, side: int = -1) -> dict | None:
        """Заявка по нашему идентификатору: None — биржа такой не знает (не дошла)."""
        try:
            return self._fill(symbol, self._signed("GET", "/fapi/v1/order", symbol=symbol, origClientOrderId=cid))
        except VenueError as e:
            if e.code == "-2013":
                return None
            raise

    def _algo(self, kind: str, symbol: str, trigger: float, f: Filters, cid: str, side: int = -1) -> str:
        """Условный ордер на всю позицию (side — сторона позиции: шорт закрывается покупкой, лонг — продажей). Сразу после
        входа сервис условных ордеров может ещё не видеть позицию (−4509) — повторяем. Если ответ потерялся, а ордер встал,
        находим его по нашему идентификатору."""
        o = dict(algoType="CONDITIONAL", symbol=symbol, side="SELL" if side > 0 else "BUY", type=kind, triggerPrice=fmt(trigger, f.tick),
                 closePosition="true", workingType=self.working, clientAlgoId=cid)
        if self.hedge:
            o["positionSide"] = "LONG" if side > 0 else "SHORT"
        last: Exception | None = None
        for _ in range(6):
            try:
                return "a:" + str(self._signed("POST", "/fapi/v1/algoOrder", **o)["algoId"])
            except VenueError as e:
                last = e
                if e.code != "-4509":
                    break
            except (requests.RequestException, KeyError) as e:
                last = e
            time.sleep(0.4)
            try:
                d = self._signed("GET", "/fapi/v1/algoOrder", clientAlgoId=cid)
                if d.get("algoId") and d.get("algoStatus") == "NEW":
                    return "a:" + str(d["algoId"])
            except Exception:                                 # noqa: BLE001
                pass
        raise last or RuntimeError("условный ордер не встал")

    def protect(self, symbol: str, qty: float, stop: float, tp: float, f: Filters, cid: str = "", side: int = -1) -> dict:
        out = {"stop_id": "", "tp_id": "", "errors": []}
        cid = cid or "pa" + uuid.uuid4().hex[:18]
        if stop > 0:
            try:
                out["stop_id"] = self._algo("STOP_MARKET", symbol, stop, f, cid + "s", side)
            except Exception as e:                            # noqa: BLE001
                out["errors"].append("стоп: " + err_text(e))
        if tp > 0:
            t = dict(symbol=symbol, side="SELL" if side > 0 else "BUY", type="LIMIT", timeInForce="GTC", quantity=fmt(qty, f.step),
                     price=fmt(tp, f.tick), newClientOrderId=cid + "t")
            if self.hedge:
                t["positionSide"] = "LONG" if side > 0 else "SHORT"
            else:
                t["reduceOnly"] = "true"
            try:
                out["tp_id"] = "o:" + str(self._signed("POST", "/fapi/v1/order", **t)["orderId"])
            except Exception as e:                            # noqa: BLE001 — лимитку не приняли: цель условным рыночным ордером
                try:
                    out["tp_id"] = self._algo("TAKE_PROFIT_MARKET", symbol, tp, f, cid + "p", side)
                except Exception as e2:                       # noqa: BLE001
                    out["errors"].append(f"цель: {err_text(e)}; условная: {err_text(e2)}")
        return out

    def cancel(self, symbol: str, stop_id: str = "", tp_id: str = "", side: int = -1) -> list[str]:
        """Снять наши ордера по монете. Возвращает то, что снять не удалось из-за связи (отказ биржи = ордера уже нет)."""
        left = []
        for oid in (stop_id, tp_id):
            if not oid or ":" not in oid:
                continue
            for attempt in range(2):
                try:
                    if oid.startswith("a:"):
                        self._signed("DELETE", "/fapi/v1/algoOrder", algoId=oid[2:])
                    else:
                        self._signed("DELETE", "/fapi/v1/order", symbol=symbol, orderId=oid[2:])
                    break
                except VenueError:
                    break                                     # уже исполнен или снят
                except requests.RequestException:
                    if attempt:
                        left.append(oid)
                    time.sleep(0.5)
        return left

    def cancel_all(self, symbol: str, side: int = -1) -> None:
        """Снять все ордера по монете, обычные и условные. Только для аварийного закрытия: перед входом мы проверили, что
        чужих ордеров по монете нет, а ответ на наш стоп мог потеряться — тогда он висит на бирже без нашего ведома."""
        for path in ("/fapi/v1/allOpenOrders", "/fapi/v1/algoOpenOrders"):
            try:
                self._signed("DELETE", path, symbol=symbol)
            except (VenueError, requests.RequestException):
                pass

    def close_market(self, symbol: str, qty: float, f: Filters, side: int = -1) -> dict:
        """Закрыть позицию по рынку: шорт (side −1) выкупаем, лонг (+1) продаём."""
        o = dict(symbol=symbol, side="SELL" if side > 0 else "BUY", type="MARKET", quantity=fmt(qty, f.step), newOrderRespType="RESULT")
        if self.hedge:
            o["positionSide"] = "LONG" if side > 0 else "SHORT"
        else:
            o["reduceOnly"] = "true"
        return self._fill(symbol, self._signed("POST", "/fapi/v1/order", **o))

    def _done(self, symbol: str, oid: str) -> bool:
        """Исполнился ли наш ордер (цель или стоп)."""
        if not oid or ":" not in oid:
            return False
        try:
            if oid.startswith("a:"):
                d = self._signed("GET", "/fapi/v1/algoOrder", algoId=oid[2:])
                return bool(d.get("actualOrderId")) or d.get("algoStatus") in ("TRIGGERED", "FINISHED")
            return self._signed("GET", "/fapi/v1/order", symbol=symbol, orderId=oid[2:]).get("status") == "FILLED"
        except Exception:                                     # noqa: BLE001
            return False

    def exit_info(self, symbol: str, since: float, stop_id: str = "", tp_id: str = "", side: int = -1, until: float = 0.0) -> dict:
        """Чем и как закрылась позиция — по данным счёта: средняя цена закрытия, результат, комиссии, фандинг.
        until — конец окна (время закрытия с запасом): следующая сделка по той же монете в итог не попадёт."""
        out: dict = {}
        if self._done(symbol, tp_id):
            out["reason"] = "tp"
        elif self._done(symbol, stop_id):
            out["reason"] = "stop"
        win = dict(startTime=int((since - 10) * 1000))
        if until:
            win["endTime"] = int(until * 1000)
        rows = self._signed("GET", "/fapi/v1/userTrades", symbol=symbol, limit=1000, **win)
        buys = [x for x in rows if x.get("side") == ("SELL" if side > 0 else "BUY")]
        q = sum(float(x["qty"]) for x in buys)
        if q:
            out["exit"] = sum(float(x["qty"]) * float(x["price"]) for x in buys) / q
        inc = self._signed("GET", "/fapi/v1/income", symbol=symbol, limit=1000, **win)
        total = lambda kind: sum(float(x.get("income") or 0) for x in inc if x.get("incomeType") == kind and x.get("asset") == "USDT")  # noqa: E731
        out["fees"], out["funding"] = -total("COMMISSION"), total("FUNDING_FEE")
        out["pnl"] = total("REALIZED_PNL") - out["fees"] + out["funding"]
        if any(x.get("incomeType") == "COMMISSION" and x.get("asset") != "USDT" for x in inc):
            out["note"] = "комиссия списана не в USDT — в итог не вошла"
        return out


# ---------------- Bybit linear ----------------
class BybitVenue:
    """Шорт на Bybit (USDT-перпы, API V5): стоп и цель задаются прямо в заявке на вход и принадлежат позиции
    (tpslMode Full: по срабатыванию — рыночное закрытие всей позиции), поэтому без стопа позиция не бывает."""
    name = "bybit"

    def __init__(self, key: str = "", secret: str = "", session: requests.Session | None = None, timeout: float = 10.0,
                 stop_by: str = "last"):
        self.key, self.secret, self.timeout = key, secret, timeout
        self.s = session or requests.Session()
        self.offset = 0.0
        self.trigger = "MarkPrice" if stop_by == "mark" else "LastPrice"
        self._hedge: dict[str, bool] = {}     # монета → режим хеджа (на Bybit он задаётся по монете)

    def ready(self) -> bool:
        return bool(self.key and self.secret)

    def sync_clock(self) -> None:
        t0 = time.time()
        d = self.s.get(BYBIT + "/v5/market/time", timeout=self.timeout).json()
        self.offset = int(d["time"]) / 1000 - (t0 + time.time()) / 2

    def _signed(self, method: str, path: str, params: dict | None = None, _retry: bool = True) -> dict:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        ts, recv = str(int((time.time() + self.offset) * 1000)), "5000"
        if method == "GET":
            payload, body = urlencode(params), None
            url = BYBIT + path + ("?" + payload if payload else "")
        else:
            payload = body = json.dumps(params, separators=(",", ":"))
            url = BYBIT + path
        sign = hmac.new(self.secret.encode(), (ts + self.key + recv + payload).encode(), hashlib.sha256).hexdigest()
        head = {"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": recv, "X-BAPI-SIGN": sign,
                "Content-Type": "application/json"}
        r = self.s.request(method, url, data=body, headers=head, timeout=self.timeout)
        try:
            d = r.json()
        except ValueError:
            raise VenueError(r.status_code, (r.text or "")[:120]) from None
        code = d.get("retCode")
        if code != 0:
            if code == 10002 and _retry:                      # время запроса вне окна: сверяем часы и повторяем
                self.sync_clock()
                return self._signed(method, path, params, False)
            raise VenueError(code, d.get("retMsg"))
        return d.get("result") or {}

    def check(self) -> dict:
        self.sync_clock()
        try:
            row = (self._signed("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"}).get("list") or [{}])[0]
        except VenueError:
            row = (self._signed("GET", "/v5/account/wallet-balance", {"accountType": "CONTRACT"}).get("list") or [{}])[0]
        usdt = next((c for c in row.get("coin") or [] if c.get("coin") == "USDT"), {})
        num = lambda v: float(v or 0)                         # noqa: E731
        return {"balance": num(row.get("totalEquity")) or num(usdt.get("equity")) or num(usdt.get("walletBalance")),
                "available": num(row.get("totalAvailableBalance")) or num(usdt.get("availableToWithdraw")), "hedge": None}

    def position(self, symbol: str, side: int = -1) -> dict:
        """Объём позиции в обе стороны; цена входа, ликвидации, стоп и цель — той стороны, о которой спрашивают."""
        rows = self._signed("GET", "/v5/position/list", {"category": "linear", "symbol": symbol}).get("list") or []
        out = {"short": 0.0, "long": 0.0, "entry": 0.0, "liq": 0.0, "sl": 0.0, "tp": 0.0}
        hedge = False
        for x in rows:
            size = float(x.get("size") or 0)
            hedge = hedge or int(x.get("positionIdx") or 0) in (1, 2)
            if size and x.get("side") == "Sell":
                out["short"] += size
            elif size and x.get("side") == "Buy":
                out["long"] += size
            if size and x.get("side") == ("Buy" if side > 0 else "Sell"):
                out["entry"], out["liq"] = float(x.get("avgPrice") or 0), float(x.get("liqPrice") or 0)
                out["sl"], out["tp"] = float(x.get("stopLoss") or 0), float(x.get("takeProfit") or 0)
        self._hedge[symbol] = hedge
        return out

    def sizes(self) -> dict:
        """Размеры всех открытых позиций счёта одним запросом — подсказка для сверки (см. BinanceVenue.sizes)."""
        out: dict[str, dict] = {}
        rows = self._signed("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT", "limit": 200}).get("list") or []
        for x in rows:
            size = float(x.get("size") or 0)
            if size and x.get("side") in ("Buy", "Sell"):
                out.setdefault(x.get("symbol", ""), {"short": 0.0, "long": 0.0})["long" if x["side"] == "Buy" else "short"] += size
        return out

    def _idx(self, symbol: str, side: int = -1) -> int:
        return (1 if side > 0 else 2) if self._hedge.get(symbol) else 0   # 0 — односторонний режим; в режиме хеджа 1 — лонг, 2 — шорт

    def open_orders(self, symbol: str) -> int:
        return len(self._signed("GET", "/v5/order/realtime", {"category": "linear", "symbol": symbol}).get("list") or [])

    def max_leverage(self, symbol: str) -> int:
        """Наибольшее плечо монеты из открытых данных биржи; 0 — не получилось."""
        try:
            d = self.s.get(BYBIT + "/v5/market/instruments-info", params={"category": "linear", "symbol": symbol}, timeout=self.timeout).json()
            rows = (d.get("result") or {}).get("list") or []
            return int(float(rows[0]["leverageFilter"]["maxLeverage"])) if rows else 0
        except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
            return 0

    def _set_leverage(self, symbol: str, x: int) -> None:
        try:
            self._signed("POST", "/v5/position/set-leverage", {"category": "linear", "symbol": symbol, "buyLeverage": str(int(x)),
                                                                "sellLeverage": str(int(x))})
        except VenueError as e:
            if e.code != "110043":                            # плечо уже такое
                raise

    def prepare(self, symbol: str, leverage: int, margin: str) -> None:
        """Плечо монеты перед входом: число; 0 — не трогать; −1 — наибольшее для монеты; число выше допустимого заменяется
        наибольшим. Режим маржи на Bybit общий для счёта — его не трогаем."""
        if not leverage:
            return
        if leverage > 0:
            try:
                return self._set_leverage(symbol, leverage)
            except VenueError:                                # возможно, плечо выше допустимого для монеты — смотрим наибольшее
                pass
        top = self.max_leverage(symbol)
        if top <= 0:
            raise VenueError("leverage", "биржа не отдала наибольшее плечо монеты")
        self._set_leverage(symbol, min(top, int(leverage)) if leverage > 0 else top)

    def _wait_fill(self, symbol: str, key: dict, tries: int = 10) -> dict | None:
        """Итог заявки: Bybit принимает её сразу, а исполнение отдаёт отдельным запросом."""
        for _ in range(tries):
            rows = self._signed("GET", "/v5/order/realtime", {"category": "linear", "symbol": symbol, **key}).get("list") or []
            if rows and rows[0].get("orderStatus") in ("Filled", "PartiallyFilledCanceled", "Cancelled", "Rejected", "Deactivated"):
                x = rows[0]
                return {"qty": float(x.get("cumExecQty") or 0), "avg": float(x.get("avgPrice") or 0), "order_id": str(x.get("orderId") or ""),
                        "status": x.get("orderStatus", "")}
            time.sleep(0.3)
        return None

    def open(self, symbol: str, side: int, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        """Рыночный вход со стопом и целью прямо в заявке: side −1 — шорт, +1 — лонг. Уровни округляются в сторону входа."""
        key = "long" if side > 0 else "short"
        o = {"category": "linear", "symbol": symbol, "side": "Buy" if side > 0 else "Sell", "orderType": "Market", "qty": fmt(qty, f.step),
             "positionIdx": self._idx(symbol, side), "orderLinkId": cid}
        if stop > 0:
            o.update(stopLoss=fmt(round_step(stop, f.tick, up=side > 0), f.tick), slTriggerBy=self.trigger, tpslMode="Full")
        if tp > 0:
            o.update(takeProfit=fmt(round_step(tp, f.tick, up=side < 0), f.tick), tpTriggerBy=self.trigger, tpslMode="Full")
        r = self._signed("POST", "/v5/order/create", o)
        got = self._wait_fill(symbol, {"orderId": r.get("orderId")})
        if got is None:                                       # статус заявки не пришёл — смотрим саму позицию
            p = self.position(symbol, side)
            got = {"qty": p[key], "avg": p["entry"], "order_id": str(r.get("orderId") or ""), "status": "?"}
        return got

    def open_short(self, symbol: str, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        return self.open(symbol, -1, qty, f, cid, stop, tp)

    def find_order(self, symbol: str, cid: str, side: int = -1) -> dict | None:
        got = self._wait_fill(symbol, {"orderLinkId": cid}, tries=3)
        if got:
            return got
        p, key = self.position(symbol, side), "long" if side > 0 else "short"   # заявки в списке нет: до входа позиции не было, значит она наша
        return {"qty": p[key], "avg": p["entry"], "order_id": "", "status": "?"} if p[key] else None

    def protect(self, symbol: str, qty: float, stop: float, tp: float, f: Filters, cid: str = "", side: int = -1) -> dict:
        out = {"stop_id": "", "tp_id": "", "errors": []}
        body = {"category": "linear", "symbol": symbol, "tpslMode": "Full", "positionIdx": self._idx(symbol, side),
                "stopLoss": fmt(stop, f.tick), "takeProfit": fmt(tp, f.tick), "slTriggerBy": self.trigger, "tpTriggerBy": self.trigger}
        try:
            self._signed("POST", "/v5/position/trading-stop", body)
        except VenueError as e:
            if e.code != "34040":                             # 34040 — уровни уже такие
                out["errors"].append("стоп и цель: " + err_text(e))
        except requests.RequestException as e:
            out["errors"].append("стоп и цель: " + err_text(e))
        try:
            p = self.position(symbol, side)                   # что реально стоит на позиции
            out["stop_id"], out["tp_id"] = ("p:sl" if p["sl"] > 0 else ""), ("p:tp" if p["tp"] > 0 else "")
        except Exception as e:                                # noqa: BLE001
            out["errors"].append("проверка стопа: " + err_text(e))
        return out

    def cancel(self, symbol: str, stop_id: str = "", tp_id: str = "", side: int = -1) -> list[str]:
        try:                                                  # стоп и цель принадлежат позиции: нет позиции — нет и их
            self._signed("POST", "/v5/position/trading-stop", {"category": "linear", "symbol": symbol, "tpslMode": "Full",
                                                                "positionIdx": self._idx(symbol, side), "stopLoss": "0", "takeProfit": "0"})
        except (VenueError, requests.RequestException):
            pass
        return []

    def cancel_all(self, symbol: str, side: int = -1) -> None:
        self.cancel(symbol, side=side)

    def close_market(self, symbol: str, qty: float, f: Filters, side: int = -1) -> dict:
        r = self._signed("POST", "/v5/order/create", {"category": "linear", "symbol": symbol, "side": "Sell" if side > 0 else "Buy",
                                                       "orderType": "Market", "qty": fmt(qty, f.step), "reduceOnly": True,
                                                       "positionIdx": self._idx(symbol, side)})
        return self._wait_fill(symbol, {"orderId": r.get("orderId")}) or {"qty": qty, "avg": 0.0, "order_id": str(r.get("orderId") or ""), "status": "?"}

    def exit_info(self, symbol: str, since: float, stop_id: str = "", tp_id: str = "", side: int = -1, until: float = 0.0) -> dict:
        rows = self._signed("GET", "/v5/position/closed-pnl", {"category": "linear", "symbol": symbol, "startTime": int((since - 10) * 1000),
                                                                 "endTime": int(until * 1000) if until else None, "limit": 100}).get("list") or []
        num = lambda k: sum(float(x.get(k) or 0) for x in rows)   # noqa: E731
        size = num("closedSize")
        if not size:
            return {}                                         # запись о закрытии появляется с задержкой — итог доберём позже
        return {"exit": num("cumExitValue") / size, "pnl": num("closedPnl"), "fees": num("openFee") + num("closeFee"), "funding": 0.0}


# ---------------- пробный режим ----------------
class DryVenue:
    """Пробный режим: заявки никуда не отправляются. Вход и выход по рынку считаются по последней цене из тикера сканера,
    цель — по её уровню, комиссия — тейкерская с обеих сторон; фандинг не считается."""

    def __init__(self, name: str, price_of):
        self.name, self.price_of, self.offset = name, price_of, 0.0
        self.pos: dict[str, dict] = {}
        self.done: dict[str, dict] = {}

    def ready(self) -> bool:
        return True

    def restore(self, symbol: str, qty: float, avg: float, stop: float, tp: float, side: int = -1) -> None:
        self.pos[symbol] = {"qty": qty, "avg": avg, "stop": stop, "tp": tp, "side": side}

    def _out(self, symbol: str, px: float, reason: str) -> None:
        q = self.pos.pop(symbol)
        fees = (q["avg"] + px) * q["qty"] * TAKER
        self.done[symbol] = {"exit": px, "reason": reason, "pnl": (px - q["avg"]) * q["qty"] * q.get("side", -1) - fees, "fees": fees,
                             "funding": 0.0}

    def position(self, symbol: str, side: int = -1) -> dict:
        q, px = self.pos.get(symbol), self.price_of(symbol)
        if q and px:
            s = q.get("side", -1)                             # шорт: стоп выше входа, цель ниже; лонг — наоборот
            if q["stop"] and (px - q["stop"]) * s <= 0:
                self._out(symbol, px, "stop")
            elif q["tp"] and (px - q["tp"]) * s >= 0:
                self._out(symbol, q["tp"], "tp")
        q = self.pos.get(symbol)
        s = q.get("side", -1) if q else -1
        return {"short": q["qty"] if q and s < 0 else 0.0, "long": q["qty"] if q and s > 0 else 0.0, "entry": q["avg"] if q else 0.0, "liq": 0.0}

    def open_orders(self, symbol: str) -> int:
        return 0

    def prepare(self, symbol: str, leverage: int, margin: str) -> None:
        return None

    def open(self, symbol: str, side: int, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        px = self.price_of(symbol)
        if not px:
            return {"qty": 0.0, "avg": 0.0, "order_id": "", "status": "нет цены"}
        self.pos[symbol] = {"qty": qty, "avg": px, "stop": 0.0, "tp": 0.0, "side": side}
        return {"qty": qty, "avg": px, "order_id": cid, "status": "DRY"}

    def open_short(self, symbol: str, qty: float, f: Filters, cid: str, stop: float = 0.0, tp: float = 0.0) -> dict:
        return self.open(symbol, -1, qty, f, cid, stop, tp)

    def find_order(self, symbol: str, cid: str, side: int = -1) -> dict | None:
        return None

    def protect(self, symbol: str, qty: float, stop: float, tp: float, f: Filters, cid: str = "", side: int = -1) -> dict:
        if symbol in self.pos:
            self.pos[symbol].update(stop=stop, tp=tp)
        return {"stop_id": "dry", "tp_id": "dry", "errors": []}

    def cancel(self, symbol: str, stop_id: str = "", tp_id: str = "", side: int = -1) -> list[str]:
        return []

    def cancel_all(self, symbol: str, side: int = -1) -> None:
        return None

    def close_market(self, symbol: str, qty: float, f: Filters, side: int = -1) -> dict:
        px = self.price_of(symbol) or self.pos.get(symbol, {}).get("avg", 0.0)
        if symbol in self.pos:
            self._out(symbol, px, "time")
        return {"qty": qty, "avg": px, "order_id": "", "status": "DRY"}

    def exit_info(self, symbol: str, since: float, stop_id: str = "", tp_id: str = "", side: int = -1, until: float = 0.0) -> dict:
        return self.done.pop(symbol, {})


# ---------------- книга реального счёта ----------------
@dataclass
class LiveParams:
    mode: str = "dry"                       # dry — пробный, live — боевой, off — новых сделок нет
    notional: float = 0.0                   # сумма сделки, $; в боевом режиме без неё входов нет
    dry_notional: float = 100.0             # сумма в пробном режиме, если notional не задана
    books: tuple = ("pump", "spike")        # какие книги повторяем
    skip_shapes: tuple = ("creep",)         # формы разгона, которые не берём
    venues: tuple = ("binance", "bybit")
    stop: float = 0.25                      # стоп, цель и срок — как у бумажной книги
    tp: float = 0.15
    hold_h: float = 72.0
    leverage: int = 2                       # 0 — плечо не трогать; −1 — наибольшее для монеты
    margin: str = "isolated"                # Binance: isolated — изолированная маржа на монету; cross — общая (кросс); keep — не трогать
    max_positions: int = 10                 # одновременно; 0 — без лимита
    day_loss: float = 0.0                   # убыток закрытых сделок за 24 часа, после которого новые не открываем, $; 0 — выкл
    max_delay: float = 20.0                 # сигнал старше стольких секунд не исполняем
    fund_guard_s: float = 100.0             # до расчёта фандинга меньше стольких секунд...
    fund_guard_rate: float = 0.005          # ...и ставка не выше −0.5% — ждём расчёта
    poll_sec: float = 15.0                  # как часто сверяем позиции с биржей
    stop_by: str = "last"                   # по какой цене срабатывают стоп и цель: last | mark
    # --- второй блок (скальп мульти-бота, 24.11): свои таблицы и кнопка, сторона и уровни приходят с сигналом ---
    prefix: str = "live"                    # таблицы {prefix}_positions / _trades / _events, ключ кнопки {prefix}_armed
    title: str = ""                         # приписка к метке в журнале ("скальп"); пусто — блок разгона
    env: str = "LIVE_PUMP"                  # как называются настройки блока в .env — для подсказок в сообщениях
    risk_usd: float = 0.0                   # > 0 — одинаковый риск: сумма сделки = риск / расстояние до стопа (notional не нужна)
    max_notional: float = 0.0               # потолок суммы при расчёте от риска; 0 — нет
    sum_env: str = "NOTIONAL"               # какой настройкой задаётся сумма: {env}_NOTIONAL или {env}_RISK


@dataclass
class LivePos:
    symbol: str
    venue: str
    book: str
    mode: str
    qty: float
    entry: float
    entry_ts: float
    signal_px: float
    notional: float
    stop: float
    tp: float
    deadline: float
    stop_id: str = ""
    tp_id: str = ""
    shape: str = ""                         # разгон: форма; скальп: название карточки
    cid: str = ""
    note: str = ""
    side: int = -1                          # −1 — шорт, +1 — лонг
    sd: float = 0.0                         # расстояние до стопа и до цели в долях цены входа (0 — из настроек блока)
    td: float = 0.0
    risk: float = 0.0                       # сколько заложено в стоп, $


POS_FIELDS = [f.name for f in fields(LivePos)]
TRADE_FIELDS = ["symbol", "venue", "book", "mode", "qty", "entry", "entry_ts", "signal_px", "exit", "exit_ts", "reason", "notional",
                "pnl", "fees", "funding", "shape", "final", "note", "side", "risk"]
ADDED = {"positions": (("side", "INTEGER DEFAULT -1"), ("sd", "REAL DEFAULT 0"), ("td", "REAL DEFAULT 0"), ("risk", "REAL DEFAULT 0")),
         "trades": (("side", "INTEGER DEFAULT -1"), ("risk", "REAL DEFAULT 0"))}   # столбцы, которых не было в таблицах от 24.11 утра
BOOK_RU = {"pump": "разгон", "spike": "всплеск часа", "scalp": "скальп мульти-бота", "rscalp": "ренж-скальп мульти-бота"}
ENTRY_LOCK = threading.Lock()               # один вход за раз на все блоки: два блока не откроют одну монету одновременно


def schema(prefix: str = "live") -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {prefix}_positions (symbol TEXT PRIMARY KEY, venue TEXT, book TEXT, mode TEXT, qty REAL, entry REAL,
  entry_ts REAL, signal_px REAL, notional REAL, stop REAL, tp REAL, deadline REAL, stop_id TEXT, tp_id TEXT, shape TEXT, cid TEXT,
  note TEXT, side INTEGER DEFAULT -1, sd REAL DEFAULT 0, td REAL DEFAULT 0, risk REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS {prefix}_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, venue TEXT, book TEXT, mode TEXT,
  qty REAL, entry REAL, entry_ts REAL, signal_px REAL, exit REAL, exit_ts REAL, reason TEXT, notional REAL, pnl REAL, fees REAL,
  funding REAL, shape TEXT, final INTEGER DEFAULT 0, note TEXT, side INTEGER DEFAULT -1, risk REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS {prefix}_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, book TEXT, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS paper_meta (key TEXT PRIMARY KEY, value TEXT);
"""


SCHEMA = schema("live")


def migrate(db, prefix: str = "live") -> None:
    """Таблицы, созданные до появления лонгов и расчёта от риска, получают недостающие столбцы (старые строки — шорты)."""
    for kind, cols in ADDED.items():
        have = {r[1] for r in db.execute(f"PRAGMA table_info({prefix}_{kind})")}
        for name, decl in cols:
            if name not in have:
                db.execute(f"ALTER TABLE {prefix}_{kind} ADD COLUMN {name} {decl}")
    db.commit()


def max_isolated_leverage(stop: float) -> int:
    """Наибольшее плечо, при котором ликвидация изолированной позиции дальше стопа с запасом 8% цены
    (поддерживающая маржа тонких монет и проскальзывание стопа)."""
    return max(1, int(1 / (stop + 0.08)))


class LiveBook:
    """Позиции и сделки реального (или пробного) счёта: таблицы live_positions / live_trades / live_events в market.db.
    Сетевые запросы идут только из потока `run`; `submit`, `summary` и `set_armed` сеть не трогают."""

    def __init__(self, db, p: LiveParams | None = None, price_of=None, log=print, notify=None, venues: dict | None = None,
                 dry_venues: dict | None = None, filters=None):
        self.db, self.p, self.log, self.notify = db, p or LiveParams(), log, notify
        self.price_of = price_of or (lambda symbol: 0.0)
        self.lock = threading.RLock()
        self.q: queue.Queue = queue.Queue()
        self.delayed: list[dict] = []
        self.filters = filters or FilterCache()
        if venues is None:
            env = os.environ.get
            venues = {"binance": BinanceVenue(env("BINANCE_API_KEY", ""), env("BINANCE_API_SECRET", ""), stop_by=self.p.stop_by),
                      "bybit": BybitVenue(env("BYBIT_API_KEY", ""), env("BYBIT_API_SECRET", ""), stop_by=self.p.stop_by)}
        self.real = venues
        self.dry = dry_venues or {n: DryVenue(n, self.price_of) for n in ("binance", "bybit")}
        if not self.p.risk_usd and self.p.margin == "isolated" and self.p.leverage > max_isolated_leverage(self.p.stop):   # при расчёте от риска стоп у каждой сделки свой — плечо режем на входе
            cap = max_isolated_leverage(self.p.stop)
            self.log(f"! реальный счёт: плечо {self.p.leverage}x при изолированной марже ставит ликвидацию ближе стопа "
                     f"{self.p.stop * 100:g}% — беру {cap}x")
            self.p.leverage = cap
        db.row_factory = sqlite3.Row
        pre = self.p.prefix
        self.t_pos, self.t_tr, self.t_ev = f"{pre}_positions", f"{pre}_trades", f"{pre}_events"
        self.armed_key = ARMED_KEY if pre == "live" else f"{pre}_armed"
        self.peers: list = []                                 # другие блоки реального счёта: монету с их позицией не берём
        db.executescript(schema(pre))
        migrate(db, pre)
        row = lambda r, names: {k: r[k] for k in names}       # noqa: E731
        self.positions: dict[str, LivePos] = {r["symbol"]: LivePos(**row(r, POS_FIELDS)) for r in db.execute(f"SELECT * FROM {self.t_pos}")}
        self.trades: list[dict] = [dict(row(r, TRADE_FIELDS), id=r["id"]) for r in db.execute(f"SELECT * FROM {self.t_tr} ORDER BY id")]
        self.events: deque = deque(({"ts": r["ts"], "symbol": r["symbol"], "book": r["book"], "kind": r["kind"], "text": r["text"]}
                                    for r in reversed(db.execute(f"SELECT * FROM {self.t_ev} ORDER BY id DESC LIMIT 60").fetchall())), maxlen=60)
        self.armed, self.armed_ts = False, 0.0
        try:
            r = db.execute("SELECT value FROM paper_meta WHERE key=?", (self.armed_key,)).fetchone()
            if r and r[0]:
                d = json.loads(r[0])
                self.armed, self.armed_ts = bool(d.get("on")), float(d.get("ts") or 0.0)
        except (ValueError, TypeError):
            pass
        for pos in self.positions.values():                   # пробные позиции живут в памяти — восстанавливаем после перезапуска
            if pos.mode == "dry" and pos.qty > 0:
                self.dry[pos.venue].restore(pos.symbol, pos.qty, pos.entry, pos.stop, pos.tp, pos.side)
        self.status: dict[str, dict] = {n: {"keys": v.ready(), "ok": False, "ts": 0.0} for n, v in self.real.items()}
        self._err_ts: dict[str, float] = {}

    # ---------- мелочи ----------
    def _tag(self, mode: str | None = None) -> str:
        return ("💵 реальный счёт" if (mode or self.p.mode) == "live" else "🧪 пробный счёт") + (f" · {self.p.title}" if self.p.title else "")

    def _venue(self, mode: str, name: str):
        return (self.real if mode == "live" else self.dry)[name]

    def _what(self, pos: LivePos) -> str:
        """Откуда сделка — для журнала."""
        if pos.book in ("pump", "spike"):
            return f"книга «{BOOK_RU[pos.book]}», разгон {SHAPE_RU.get(pos.shape, pos.shape)}"
        return f"книга «{BOOK_RU.get(pos.book, pos.book)}»" + (f", {pos.shape}" if pos.shape else "")

    def _sum_missing(self) -> str:
        """Чего не хватает, чтобы посчитать сумму боевой сделки; пусто — всё задано."""
        if self.p.risk_usd > 0 or self.p.notional > 0:
            return ""
        return f"не задана сумма сделки: {self.p.env}_{self.p.sum_env} в .env"

    def _event(self, symbol: str, book: str, kind: str, text: str, mode: str | None = None, tg: bool = False) -> None:
        now = time.time()
        with self.lock:
            self.db.execute(f"INSERT INTO {self.t_ev}(ts, symbol, book, kind, text) VALUES (?,?,?,?,?)", (now, symbol, book, kind, text))
            self.db.commit()
            self.events.append({"ts": now, "symbol": symbol, "book": book, "kind": kind, "text": text})
        line = f"{self._tag(mode)}: {symbol + ' — ' if symbol else ''}{text}"
        self.log(f"{time.strftime('%H:%M:%S', time.localtime(now))} {line}")
        if tg and self.notify:
            try:
                self.notify(line)
            except Exception:                                 # noqa: BLE001 — Telegram не должен ронять сделку
                pass

    def _save(self, pos: LivePos) -> None:
        with self.lock:
            self.positions[pos.symbol] = pos
            self.db.execute(f"INSERT OR REPLACE INTO {self.t_pos}({','.join(POS_FIELDS)}) VALUES ({','.join('?' * len(POS_FIELDS))})",
                            [getattr(pos, k) for k in POS_FIELDS])
            self.db.commit()

    def _drop(self, symbol: str) -> None:
        with self.lock:
            self.positions.pop(symbol, None)
            self.db.execute(f"DELETE FROM {self.t_pos} WHERE symbol=?", (symbol,))
            self.db.commit()

    def _safe(self, fn, *args) -> None:
        try:
            fn(*args)
        except Exception as e:                                # noqa: BLE001 — поток сопровождения не должен умирать
            key = fn.__name__
            if time.time() - self._err_ts.get(key, 0.0) >= 300:
                self._err_ts[key] = time.time()
                self._event(args[0].get("symbol", "") if args and isinstance(args[0], dict) else "", "", "error", f"{key}: {err_text(e)}")

    def loss_24h(self, now: float | None = None) -> float:
        now = now or time.time()
        return sum(t["pnl"] or 0.0 for t in self.trades if t["mode"] == "live" and (t["exit_ts"] or 0) >= now - 24 * HOUR)

    # ---------- кнопка ----------
    def set_armed(self, on: bool) -> dict:
        """Кнопка «Торговля» на дашборде: в боевом режиме новые сделки открываются только когда она включена."""
        on = bool(on)
        if on and self.p.mode == "live":
            if self._sum_missing():
                return {"ok": False, "armed": self.armed, "error": self._sum_missing()}
            if not any(st.get("ok") for st in self.status.values()):
                return {"ok": False, "armed": self.armed, "error": "ни одна биржа не прошла проверку связи (ключи в .env?)"}
        with self.lock:
            changed = on != self.armed
            if changed:
                self.armed, self.armed_ts = on, time.time()
                self.db.execute("INSERT OR REPLACE INTO paper_meta(key, value) VALUES (?,?)",
                                (self.armed_key, json.dumps({"on": on, "ts": self.armed_ts})))
                self.db.commit()
        if changed:
            self._event("", "", "arm", "торговля включена" if on else "торговля выключена: новые сделки не открываются, открытые сопровождаются",
                        tg=self.p.mode == "live")
        return {"ok": True, "armed": self.armed}

    # ---------- вход ----------
    def submit(self, book: str, symbol: str, venue: str, price: float, now: float, shape: str = "", funding: float = 0.0,
               next_funding: float = 0.0, side: int = -1, sd: float = 0.0, td: float = 0.0, hold_h: float = 0.0, blocked: str = "") -> None:
        """Бумажная книга открыла позицию. Вызывается из тика сканера под его замком — только кладём в очередь.
        side, sd, td, hold_h — сторона, расстояния до стопа и цели (доли цены) и срок сделки; по умолчанию — шорт с уровнями
        из настроек блока (книги разгона). blocked — причина, по которой сканер этот сигнал на счёт не пускает (сторона
        выключена кнопкой, 07.12): входа не будет, в журнал блока уйдёт пропуск с этой причиной."""
        if self.p.mode not in ("dry", "live") or book not in self.p.books:
            return
        self.q.put({"book": book, "symbol": symbol, "venue": venue, "price": price, "ts": now, "shape": shape or "",
                    "funding": funding or 0.0, "next_funding": next_funding or 0.0, "side": 1 if side > 0 else -1,
                    "sd": sd or 0.0, "td": td or 0.0, "hold_h": hold_h or 0.0, "blocked": blocked or ""})

    def _open(self, job: dict) -> None:
        with ENTRY_LOCK:                                      # проверка «монета свободна» и вход — одним куском на все блоки
            self._open_locked(job)

    def _open_locked(self, job: dict) -> None:
        p, sym, book, mode = self.p, job["symbol"], job["book"], self.p.mode
        side = 1 if job.get("side", -1) > 0 else -1
        sd, td, hold_h = job.get("sd") or p.stop, job.get("td") or p.tp, job.get("hold_h") or p.hold_h
        skip = lambda why: self._event(sym, book, "skip", "не вхожу: " + why, mode)   # noqa: E731
        if job.get("blocked"):                                # сканер не пускает сигнал на счёт (сторона выключена кнопкой) — раньше всех проверок
            return skip(job["blocked"])
        if job["shape"] in p.skip_shapes:
            return skip(f"разгон {SHAPE_RU.get(job['shape'], job['shape'])} — такие не берём")
        if sym in self.positions:
            return skip("по монете уже есть позиция этого бота")
        if job["venue"] not in p.venues or job["venue"] not in self.real:
            return skip(f"биржа {VENUE_RU.get(job['venue'], job['venue'])} выключена в настройках")
        if sd <= 0:
            return skip("у сигнала нет расстояния до стопа")
        v = self._venue(mode, job["venue"])
        if mode == "live":
            if not self.armed:
                return skip("торговля выключена кнопкой")
            if self._sum_missing():
                return skip(f"не задана сумма сделки ({p.env}_{p.sum_env})")
            if not v.ready():
                return skip(f"нет ключей {VENUE_RU[job['venue']]} в .env")
            if not self.status.get(job["venue"], {}).get("ok"):
                self.preflight()                              # связь могла вернуться — проверяем ещё раз перед входом
                if not self.status.get(job["venue"], {}).get("ok"):
                    return skip(f"{VENUE_RU[job['venue']]} не прошёл проверку связи: {self.status.get(job['venue'], {}).get('error', '')}")
            if p.day_loss and self.loss_24h() <= -p.day_loss:
                return skip(f"убыток за 24 часа {self.loss_24h():+.2f}$ дошёл до лимита {p.day_loss:g}$")
        if p.max_positions and sum(1 for q in self.positions.values() if q.mode == mode) >= p.max_positions:
            return skip(f"уже открыто {p.max_positions} позиций — это лимит")
        now = time.time()
        left = job["next_funding"] - (now + getattr(v, "offset", 0.0)) if job["next_funding"] else 0.0
        if not job.get("waited") and 0 < left <= p.fund_guard_s and job["funding"] * side >= p.fund_guard_rate:   # шорт платит при минусовой ставке, лонг — при плюсовой
            job.update(waited=True, not_before=now + left + 5)
            self.delayed.append(job)
            return self._event(sym, book, "wait", f"до расчёта фандинга {left:.0f} с при ставке {job['funding'] * 100:+.2f}% — вхожу после него", mode)
        if now - job.get("not_before", job["ts"]) > p.max_delay:
            return skip(f"сигнал устарел на {now - job.get('not_before', job['ts']):.0f} с")
        venue, price = job["venue"], self.price_of(sym) or job["price"]
        why, taken, f, qty, notional = self._fit(venue, sym, side, sd, mode, price)
        if taken:                                             # монета на своей бирже занята — есть ли она на другой (автор 24.11)
            other = "bybit" if venue == "binance" else "binance"
            bad, alt_px = self._other_ok(other, sym, mode, price)
            if not bad:
                bad, _, f, qty, notional = self._fit(other, sym, side, sd, mode, alt_px)
            if bad:
                return skip(f"{why} ({VENUE_RU.get(venue, venue)}); на {VENUE_RU.get(other, other)} тоже не вхожу: {bad}")
            self._event(sym, book, "move", f"{why} ({VENUE_RU.get(venue, venue)}) — монета есть на {VENUE_RU.get(other, other)}, вхожу там", mode)
            venue, price, v = other, alt_px, self._venue(mode, other)
        elif why:
            return skip(why)
        lev = p.leverage                                      # −1 — наибольшее плечо монеты (его узнаёт биржевой адаптер)
        if lev and p.margin == "isolated":                    # изолированная позиция: ликвидация должна остаться за стопом
            cap = max_isolated_leverage(sd)
            lev = cap if lev < 0 else min(lev, cap)
        try:
            v.prepare(sym, lev, p.margin)
        except VenueError as e:
            return self._event(sym, book, "error", f"не вхожу: маржа или плечо {'наибольшее' if lev < 0 else str(lev) + 'x'} не выставились ({e})",
                               mode, tg=mode == "live")
        cid = "pa" + uuid.uuid4().hex[:18]
        pos = LivePos(sym, venue, book, mode, 0.0, 0.0, now, job["price"], notional, 0.0, 0.0, now + hold_h * HOUR,
                      shape=job["shape"], cid=cid, note="pending", side=side, sd=sd, td=td, risk=notional * sd)
        self._save(pos)                                       # след заявки до отправки: упадём посередине — найдём её по cid
        try:
            fill = v.open(sym, side, qty, f, cid, stop=price * (1 - side * sd), tp=price * (1 + side * td))
        except VenueError as e:
            self._drop(sym)
            return self._event(sym, book, "error", f"биржа не приняла заявку на вход: {e}", mode, tg=mode == "live")
        except Exception as e:                                # noqa: BLE001 — связь оборвалась: заявка могла дойти
            fill = self._lost_fill(v, sym, cid, side)
            if fill is None:
                self._drop(sym)
                return self._event(sym, book, "error", f"заявка на вход не дошла до биржи ({err_text(e)})", mode, tg=mode == "live")
        if not fill or fill["qty"] <= 0:
            self._drop(sym)
            return self._event(sym, book, "error", f"заявка на вход не исполнилась ({(fill or {}).get('status', '')})", mode, tg=mode == "live")
        self._adopt(pos, v, f, fill, price)

    def _taken(self, name: str, sym: str, side: int, mode: str) -> str:
        """Занята ли монета на этой бирже; пусто — свободна. Занята — позицией другого блока или чем-то на самом счёте (сделка
        руками, бот фандинга). Пробная позиция другого блока боевому входу не мешает; пробный вход считается с любыми."""
        for b in self.peers:
            q = b.positions.get(sym)
            if q is not None and q.venue == name and (q.mode == "live" or mode == "dry"):
                return "по монете есть позиция другого блока реального счёта"
        v = self._venue(mode, name)
        st = v.position(sym, side)
        if st["short"] or st["long"]:
            return "на счёте уже есть позиция по монете — её не трогаю"
        if v.open_orders(sym):
            return "на счёте есть ордера по монете — их не трогаю"
        return ""

    def _fit(self, name: str, sym: str, side: int, sd: float, mode: str, price: float) -> tuple:
        """Вход по монете на этой бирже: шаги, объём, сумма и свободна ли монета.
        → (причина отказа или «», отказ из-за занятой монеты?, шаги, объём, сумма)."""
        p, f = self.p, self.filters.get(name, sym)
        if not f or not price:
            return "биржа не отдала шаги цены и объёма монеты", False, None, 0.0, 0.0
        if p.risk_usd > 0:                                    # одинаковый риск: в стоп каждой сделки заложена одна сумма
            notional = p.risk_usd / sd
            if p.max_notional:
                notional = min(notional, p.max_notional)
        else:
            notional = p.notional if (mode == "live" or p.notional > 0) else p.dry_notional
        qty = round_step(notional / price, f.step)
        if f.max_qty and qty > f.max_qty:
            qty = round_step(f.max_qty, f.step)
        if qty < f.min_qty or qty * price < f.min_notional:
            return f"сумма ${qty * price:.2f} меньше минимальной для монеты (${f.min_notional:g}, объём от {f.min_qty:g})", False, None, 0.0, 0.0
        taken = self._taken(name, sym, side, mode)
        return taken, bool(taken), f, qty, notional

    def _other_ok(self, other: str, sym: str, mode: str, ref: float) -> tuple[str, float]:
        """Можно ли перенести вход на другую биржу: она включена и на связи, монета там торгуется, и цена там та же
        (расхождение больше 3% — под этим названием другая монета). → (причина отказа или «», цена там)."""
        if other not in self.p.venues or other not in self.real:
            return "биржа выключена в настройках", 0.0
        if mode == "live":
            if not self.real[other].ready():
                return "нет ключей в .env", 0.0
            if not self.status.get(other, {}).get("ok"):
                return "биржа не прошла проверку связи", 0.0
        if not self.filters.get(other, sym):
            return "монеты там нет", 0.0
        px = self.filters.price(other, sym) if hasattr(self.filters, "price") else ref
        if not px or not ref or abs(px / ref - 1) > 0.03:
            return f"цена там {px:.6g} при {ref:.6g} здесь — цены нет или это другая монета", 0.0
        return "", px

    def _lost_fill(self, v, symbol: str, cid: str, side: int = -1) -> dict | None:
        for _ in range(3):
            time.sleep(1.0)
            try:
                return v.find_order(symbol, cid, side)
            except Exception:                                 # noqa: BLE001
                continue
        raise RuntimeError("после обрыва связи биржа не ответила, дошла ли заявка на вход")

    def _adopt(self, pos: LivePos, v, f: Filters, fill: dict, price: float) -> None:
        """Заявка исполнилась: ставим стоп и цель от настоящей цены входа и записываем позицию."""
        p, sym, mode, s = self.p, pos.symbol, pos.mode, pos.side
        sd, td = pos.sd or p.stop, pos.td or p.tp
        pos.qty, pos.entry = fill["qty"], fill["avg"] or price
        pos.notional, pos.note = pos.qty * pos.entry, ""
        pos.risk = pos.notional * sd
        # уровни округляем в сторону входа: шорту стоп вниз и цель вверх, лонгу — наоборот
        pos.stop = round_step(pos.entry * (1 - s * sd), f.tick, up=s > 0)
        pos.tp = round_step(pos.entry * (1 + s * td), f.tick, up=s < 0)
        self._save(pos)
        prot = v.protect(sym, pos.qty, pos.stop, pos.tp, f, pos.cid, side=s)
        pos.stop_id, pos.tp_id = prot.get("stop_id") or "", prot.get("tp_id") or ""
        self._save(pos)
        if not pos.stop_id:                                   # без стопа на бирже позицию не держим
            self._event(sym, pos.book, "error", "стоп на бирже не встал (" + "; ".join(prot.get("errors") or ["?"]) + ") — закрываю позицию по рынку",
                        mode, tg=mode == "live")
            return self._exit(pos, v, f, "nostop")
        slip = s * (pos.entry - pos.signal_px) / pos.signal_px if pos.signal_px else 0.0      # плюс — вошли хуже цены сигнала
        tp_txt = "" if pos.tp_id else "; ⚠ цель на бирже не встала — закрою ботом по цене"
        risk_txt = f", риск ${pos.risk:.2f}" if p.risk_usd > 0 else ""
        self._event(sym, pos.book, "open",
                    f"{'LONG' if s > 0 else 'SHORT'} {VENUE_RU[pos.venue]} {pos.qty:g} @ {pos.entry:.6g} (${pos.notional:.2f}{risk_txt}; сигнал "
                    f"{pos.signal_px:.6g}, проскальзывание {slip * 100:+.2f}%) · {self._what(pos)} · "
                    f"стоп {pos.stop:.6g}{' на бирже' if mode == 'live' else ''} · цель {pos.tp:.6g}{tp_txt} · "
                    f"до {(pos.deadline - pos.entry_ts) / HOUR:g} ч", mode, tg=mode == "live")

    def _recover(self) -> None:
        """След заявки без исполнения (сканер упал между отправкой и записью): узнаём у биржи, дошла ли она."""
        for pos in [q for q in self.positions.values() if q.qty <= 0]:
            v = self._venue(pos.mode, pos.venue)
            fill = v.find_order(pos.symbol, pos.cid, pos.side) if pos.mode == "live" and v.ready() else None
            if fill and fill["qty"] > 0:
                f = self.filters.get(pos.venue, pos.symbol)
                self._event(pos.symbol, pos.book, "error", "нашёл на бирже вход, который не успел записать, — беру под сопровождение", pos.mode, tg=True)
                self._adopt(pos, v, f, fill, pos.signal_px)
            else:
                self._drop(pos.symbol)

    # ---------- сопровождение ----------
    def _manage(self) -> None:
        hint: dict[str, dict] = {}                            # размеры всех позиций счёта одним запросом — когда монет несколько
        live = [q for q in self.positions.values() if q.qty > 0 and q.mode == "live"]
        for name in {q.venue for q in live}:
            v = self.real.get(name)
            if v is not None and v.ready() and hasattr(v, "sizes") and sum(1 for q in live if q.venue == name) >= 3:
                try:
                    hint[name] = v.sizes()
                except Exception:                             # noqa: BLE001 — общего списка нет: спросим каждую монету отдельно
                    pass
        for pos in list(self.positions.values()):
            if pos.qty <= 0:
                continue
            v = self._venue(pos.mode, pos.venue)
            if pos.mode == "live" and not v.ready():
                continue
            try:
                self._manage_one(pos, v, (hint.get(pos.venue) or {}).get(pos.symbol) if pos.mode == "live" else None)
            except Exception as e:                            # noqa: BLE001 — одна монета не должна останавливать остальные
                if time.time() - self._err_ts.get(pos.symbol, 0.0) >= 300:
                    self._err_ts[pos.symbol] = time.time()
                    self._event(pos.symbol, pos.book, "error", f"сопровождение: {err_text(e)}", pos.mode)

    def _manage_one(self, pos: LivePos, v, hint: dict | None = None) -> None:
        key, now = ("long" if pos.side > 0 else "short"), time.time()
        if hint and abs((hint.get(key) or 0.0) - pos.qty) <= 1e-12:
            st = hint                                         # общий список подтвердил: позиция на месте и того же размера
        else:
            st = v.position(pos.symbol, pos.side)             # всё остальное (нет в списке, другой размер) решает запрос по монете
        if st[key] <= 0:                                      # закрылась на бирже: цель, стоп, вручную или ликвидация
            left = v.cancel(pos.symbol, pos.stop_id, pos.tp_id, pos.side)
            if left:
                self._event(pos.symbol, pos.book, "error", f"не снялись ордера {', '.join(left)} — проверьте открытые ордера по монете", pos.mode, tg=True)
            return self._closed(pos, v, "")
        if abs(st[key] - pos.qty) > 1e-12:                    # цель исполнилась частично
            pos.qty = st[key]
            self._save(pos)
        px = self.price_of(pos.symbol)
        reason = ("time" if now >= pos.deadline else "nostop" if not pos.stop_id      # стопа на бирже нет — позицию не держим
                  else "tp_bot" if (not pos.tp_id and px and (px - pos.tp) * pos.side >= 0) else "")
        if reason:
            f = self.filters.get(pos.venue, pos.symbol)
            if f:
                self._exit(pos, v, f, reason)

    def _exit(self, pos: LivePos, v, f: Filters, reason: str) -> None:
        """Закрыть позицию ботом по рынку: снять стоп и цель, закрыть то, что есть на бирже."""
        key = "long" if pos.side > 0 else "short"
        try:
            if reason == "nostop":
                v.cancel_all(pos.symbol, pos.side)
            else:
                v.cancel(pos.symbol, pos.stop_id, pos.tp_id, pos.side)
            st = v.position(pos.symbol, pos.side)
            if st[key] > 0:
                v.close_market(pos.symbol, st[key], f, pos.side)
        except Exception as e:                                # noqa: BLE001
            if time.time() - self._err_ts.get("exit:" + pos.symbol, 0.0) >= 300:      # попытки идут каждую сверку, пишем раз в 5 минут
                self._err_ts["exit:" + pos.symbol] = time.time()
                self._event(pos.symbol, pos.book, "error", f"🆘 не смог закрыть позицию ({REASON_RU.get(reason, reason)}): {err_text(e)} — закройте "
                            f"вручную; пробую снова каждые {self.p.poll_sec:g} с", pos.mode, tg=pos.mode == "live")
            return
        self._closed(pos, v, reason)

    def _closed(self, pos: LivePos, v, reason: str) -> None:
        now = time.time()
        try:
            info = v.exit_info(pos.symbol, pos.entry_ts, pos.stop_id, pos.tp_id, pos.side)
        except Exception:                                     # noqa: BLE001 — итог доберём при следующей сверке
            info = {}
        px = info.get("exit") or self.price_of(pos.symbol) or pos.entry
        if not reason:                                        # биржа не сказала, чем закрылась: судим по цене — дошла ли на 4/5 до стопа или цели
            gain, to_stop, to_tp = pos.side * (px - pos.entry), abs(pos.stop - pos.entry), abs(pos.tp - pos.entry)
            reason = info.get("reason") or ("stop" if to_stop and gain <= -0.8 * to_stop else "tp" if to_tp and gain >= 0.8 * to_tp else "exchange")
        fees = info.get("fees") if info.get("fees") is not None else (pos.entry + px) * pos.qty * TAKER
        pnl = info.get("pnl") if info.get("pnl") is not None else (px - pos.entry) * pos.qty * pos.side - fees
        t = {"symbol": pos.symbol, "venue": pos.venue, "book": pos.book, "mode": pos.mode, "qty": pos.qty, "entry": pos.entry,
             "entry_ts": pos.entry_ts, "signal_px": pos.signal_px, "exit": px, "exit_ts": now, "reason": reason, "notional": pos.notional,
             "pnl": pnl, "fees": fees, "funding": info.get("funding") or 0.0, "shape": pos.shape,
             "final": 1 if pos.mode == "dry" else 0, "note": info.get("note") or "", "side": pos.side, "risk": pos.risk}
        with self.lock:
            cur = self.db.execute(f"INSERT INTO {self.t_tr}({','.join(TRADE_FIELDS)}) VALUES ({','.join('?' * len(TRADE_FIELDS))})",
                                  [t[k] for k in TRADE_FIELDS])
            t["id"] = cur.lastrowid
            self.trades.append(t)
        self._drop(pos.symbol)
        ret = pnl / pos.notional * 100 if pos.notional else 0.0
        self._event(pos.symbol, pos.book, "close",
                    f"закрыт {'LONG' if pos.side > 0 else 'SHORT'} {pos.entry:.6g} → {px:.6g} ({REASON_RU.get(reason, reason)}): {pnl:+.2f}$ ({ret:+.2f}%), "
                    f"{(now - pos.entry_ts) / HOUR:.1f} ч" + ("" if pos.mode == "dry" else " — итог уточню по счёту через минуту"),
                    pos.mode, tg=pos.mode == "live")

    def _finalize(self) -> None:
        """Через минуту после закрытия добираем итог по данным счёта: комиссии и фандинг биржа отдаёт с задержкой."""
        now = time.time()
        for t in [x for x in self.trades if not x["final"] and now - x["exit_ts"] >= 60]:
            v = self.real.get(t["venue"])
            info = {}
            try:                                              # окно — до закрытия по часам биржи с запасом: следующая сделка по монете в итог не попадёт
                info = v.exit_info(t["symbol"], t["entry_ts"], side=t.get("side") or -1,
                                   until=t["exit_ts"] + getattr(v, "offset", 0.0) + 30) if v and v.ready() else {}
            except Exception:                                 # noqa: BLE001
                if now - t["exit_ts"] < HOUR:
                    continue                                  # попробуем ещё; через час оставляем оценку
            for k in ("exit", "pnl", "fees", "funding"):
                if info.get(k) is not None and (k != "exit" or info[k]):
                    t[k] = info[k]
            if not info and now - t["exit_ts"] < 600:
                continue                                      # записи о закрытии ещё нет (Bybit) — ждём до 10 минут
            t["final"] = 1
            with self.lock:
                self.db.execute(f"UPDATE {self.t_tr} SET exit=?, pnl=?, fees=?, funding=?, final=1 WHERE id=?",
                                (t["exit"], t["pnl"], t["fees"], t["funding"], t["id"]))
                self.db.commit()
            if info:
                self._event(t["symbol"], t["book"], "final", f"итог по счёту: {t['pnl']:+.2f}$ (комиссии {t['fees']:.2f}$, фандинг {t['funding']:+.2f}$)",
                            t["mode"], tg=True)

    # ---------- проверка связи ----------
    def preflight(self) -> None:
        for name, v in self.real.items():
            st = {"keys": v.ready(), "ok": False, "ts": time.time()}
            if v.ready():
                try:
                    st.update(v.check(), ok=True, offset=round(v.offset, 2))
                except Exception as e:                        # noqa: BLE001
                    st["error"] = err_text(e)
            else:
                st["error"] = "нет ключей в .env"
            with self.lock:
                prev, self.status[name] = self.status.get(name) or {}, st
            if prev.get("ok") != st["ok"] or not prev.get("ts"):
                if st["ok"]:
                    text = (f"связь есть, баланс {st['balance']:.2f} USDT (свободно {st['available']:.2f})"
                            + ("" if st.get("hedge") is None else f", режим позиций {'хедж' if st['hedge'] else 'односторонний'}")
                            + f", часы биржи {st['offset']:+.1f} с к часам компьютера")
                else:
                    text = "ключей в .env нет" if not st["keys"] else "проверка связи не прошла: " + st.get("error", "")
                self.log(f"{time.strftime('%H:%M:%S')} {self._tag('live')}: {VENUE_RU[name]} — {text}")

    # ---------- поток ----------
    def run(self, stop: threading.Event) -> None:
        self._safe(self.preflight)
        self._safe(self._recover)
        last_manage, last_check = 0.0, time.time()
        while not stop.is_set():
            try:
                job = self.q.get(timeout=1.0)
            except queue.Empty:
                job = None
            if job:
                self._safe(self._open, job)
            now = time.time()
            for j in [j for j in self.delayed if j["not_before"] <= now]:
                self.delayed.remove(j)
                self._safe(self._open, j)
            if now - last_manage >= self.p.poll_sec:
                last_manage = now
                self._safe(self._manage)
                self._safe(self._finalize)
            if now - last_check >= 1800:
                last_check = now
                self._safe(self.preflight)

    # ---------- сводка для дашборда ----------
    def summary(self) -> dict:
        with self.lock:
            now = time.time()
            open_rows = []
            for pos in self.positions.values():
                if pos.qty <= 0:
                    continue
                px = self.price_of(pos.symbol) or pos.entry
                open_rows.append({**asdict(pos), "price": px, "pnl": (px - pos.entry) * pos.qty * pos.side,
                                  "ret": (px - pos.entry) / pos.entry * pos.side if pos.entry else 0.0, "left_h": max(0.0, (pos.deadline - now) / HOUR)})

            def stats(mode: str) -> dict:
                g = [t for t in self.trades if t["mode"] == mode]
                pnl = sum(t["pnl"] or 0.0 for t in g)
                return {"n": len(g), "pnl": pnl, "avg": pnl / len(g) if g else 0.0, "wins": sum(1 for t in g if (t["pnl"] or 0.0) > 0),
                        "fees": sum(t["fees"] or 0.0 for t in g), "funding": sum(t["funding"] or 0.0 for t in g)}

            p = self.p
            return {"mode": p.mode, "armed": self.armed, "armed_ts": self.armed_ts or None, "title": p.title, "env": p.env,
                    "params": {"notional": p.notional, "dry_notional": p.dry_notional, "books": list(p.books), "skip_shapes": list(p.skip_shapes),
                               "venues": list(p.venues), "stop": p.stop, "tp": p.tp, "hold_h": p.hold_h, "leverage": p.leverage, "margin": p.margin,
                               "max_positions": p.max_positions, "day_loss": p.day_loss, "stop_by": p.stop_by,
                               "risk_usd": p.risk_usd, "max_notional": p.max_notional},
                    "venues": {n: dict(st) for n, st in self.status.items()}, "open": open_rows, "closed": self.trades[-40:][::-1],
                    "stats": {"live": stats("live"), "dry": stats("dry")}, "loss_24h": self.loss_24h(now),
                    "events": list(self.events)[-30:][::-1], "queue": self.q.qsize() + len(self.delayed)}


def tg_owner(text: str) -> None:
    """Сообщение о реальном счёте — только владельцу (первый чат из TELEGRAM_CHAT_ID), не друзьям: это его счёт."""
    from .. import config
    if not (config.TG_TOKEN and config.TG_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{config.TG_TOKEN}/sendMessage", timeout=10,
                      json={"chat_id": config.TG_CHAT, "text": text, "disable_web_page_preview": True})
    except requests.RequestException:
        pass
