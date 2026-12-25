"""Публичный REST Bybit v5, linear USDT-перпы. Ключи не нужны."""
import time
from dataclasses import dataclass

import requests

from ..config import USER_AGENT

BASE = "https://api.bybit.com"


@dataclass
class Ticker:
    symbol: str
    ts: float
    last: float
    prev1h: float
    pct24h: float
    high24h: float
    low24h: float
    oi: float            # открытый интерес в контрактах
    oi_value: float      # в USDT
    turnover24h: float   # оборот за сутки, USDT
    funding: float
    next_funding: float = 0.0   # unix-время ближайшей выплаты фандинга (биржа сама задаёт интервал: 1, 2, 4 или 8 ч)


@dataclass
class Bar:
    ts: float   # начало свечи, unix-секунды
    o: float
    h: float
    l: float
    c: float
    v: float
    turnover: float


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


class Bybit:
    def __init__(self, timeout: float = 15):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.timeout = timeout

    def _get(self, path: str, **params) -> dict:
        for attempt in range(3):
            r = self.s.get(BASE + path, params=params, timeout=self.timeout)
            if r.status_code in (403, 429) and attempt < 2:            # лимит запросов с IP — подождать и повторить
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            d = r.json()
            if d.get("retCode") == 10006 and attempt < 2:              # «Too many visits»: за день 08.11 так 27 раз терялись свечи монет Bybit
                time.sleep(1.5 * (attempt + 1))
                continue
            if d.get("retCode") != 0:
                raise RuntimeError(f"bybit {path}: {d.get('retCode')} {d.get('retMsg')}")
            return d["result"]
        raise RuntimeError(f"bybit {path}: лимит запросов")            # сюда не доходим: последняя попытка выше либо вернула, либо подняла

    def usdt_perps(self) -> list[str]:
        """Все торгуемые бессрочные контракты к USDT."""
        res = self._get("/v5/market/instruments-info", category="linear", limit=1000)
        return sorted(i["symbol"] for i in res["list"]
                      if i.get("quoteCoin") == "USDT" and i.get("status") == "Trading"
                      and i.get("contractType") == "LinearPerpetual")

    def symbol_types(self) -> dict[str, str]:
        """Тип каждого линейного контракта по разметке биржи: '' или 'innovation' — крипта, 'stock', 'ETF', 'commodity',
        'forex' — токены акций и сырья (книга «разгон тихой монеты» их не берёт: бэктест был на крипте)."""
        out: dict[str, str] = {}
        cursor = ""
        for _ in range(10):
            res = self._get("/v5/market/instruments-info", category="linear", limit=1000, **({"cursor": cursor} if cursor else {}))
            for i in res.get("list", []):
                out[i.get("symbol", "")] = i.get("symbolType") or ""
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        return out

    def tickers(self) -> dict[str, Ticker]:
        """Снимок всех тикеров одним запросом (~0.6 с, ~750 КБ)."""
        res = self._get("/v5/market/tickers", category="linear")
        now = time.time()
        out = {}
        for t in res["list"]:
            sym = t.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            out[sym] = Ticker(sym, now, _f(t.get("lastPrice")), _f(t.get("prevPrice1h")), _f(t.get("price24hPcnt")),
                              _f(t.get("highPrice24h")), _f(t.get("lowPrice24h")), _f(t.get("openInterest")),
                              _f(t.get("openInterestValue")), _f(t.get("turnover24h")), _f(t.get("fundingRate")),
                              _f(t.get("nextFundingTime")) / 1000)
        return out

    def klines(self, symbol: str, interval: str = "60", limit: int = 336) -> list[Bar]:
        """Свечи по возрастанию времени (последняя — текущая, незакрытая). interval: 1, 5, 15, 60, 240, D."""
        res = self._get("/v5/market/kline", category="linear", symbol=symbol, interval=interval, limit=limit)
        bars = [_bar(r) for r in res["list"]]
        bars.sort(key=lambda b: b.ts)
        return bars

    def klines_range(self, symbol: str, interval: str, start_ts: float, end_ts: float | None = None) -> list[Bar]:
        """Свечи за период с пагинацией (Bybit отдаёт не больше 1000 за запрос, новые первыми)."""
        out: dict[int, Bar] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(60):
            res = self._get("/v5/market/kline", category="linear", symbol=symbol, interval=interval,
                            start=start, end=end, limit=1000)
            rows = res["list"]
            if not rows:
                break
            for r in rows:
                out[int(r[0])] = _bar(r)
            oldest = min(int(r[0]) for r in rows)
            if oldest <= start or len(rows) < 1000:
                break
            end = oldest - 1
        return sorted(out.values(), key=lambda b: b.ts)

    def funding_history(self, symbol: str, start_ts: float, end_ts: float | None = None) -> dict[int, float]:
        """Ставки фандинга {unix-секунды выплаты: ставка} за период (по 200 за запрос)."""
        out: dict[int, float] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(60):
            res = self._get("/v5/market/funding/history", category="linear", symbol=symbol,
                            startTime=start, endTime=end, limit=200)
            rows = res["list"]
            if not rows:
                break
            for r in rows:
                out[int(r["fundingRateTimestamp"]) // 1000] = _f(r["fundingRate"])
            oldest = min(int(r["fundingRateTimestamp"]) for r in rows)
            if oldest <= start or len(rows) < 200:
                break
            end = oldest - 1
        return out


    def open_interest_hist(self, symbol: str, interval: str = "1h", limit: int = 48) -> list[tuple[float, float]]:
        """История открытого интереса [(unix-секунды, OI в контрактах)] по возрастанию."""
        res = self._get("/v5/market/open-interest", category="linear", symbol=symbol, intervalTime=interval, limit=limit)
        rows = [(int(r["timestamp"]) / 1000, _f(r["openInterest"])) for r in res["list"]]
        rows.sort()
        return rows

    def open_interest_range(self, symbol: str, start_ts: float, end_ts: float | None = None,
                            interval: str = "1h") -> dict[int, float]:
        """История OI {unix-секунды: OI} за период, по 200 точек за запрос."""
        out: dict[int, float] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(80):
            res = self._get("/v5/market/open-interest", category="linear", symbol=symbol, intervalTime=interval,
                            startTime=start, endTime=end, limit=200)
            rows = res["list"]
            if not rows:
                break
            for r in rows:
                out[int(r["timestamp"]) // 1000] = _f(r["openInterest"])
            oldest = min(int(r["timestamp"]) for r in rows)
            if oldest <= start or len(rows) < 200:
                break
            end = oldest - 1
        return out

    def account_ratio_range(self, symbol: str, start_ts: float, end_ts: float | None = None,
                            period: str = "1h") -> dict[int, float]:
        """История доли счетов в лонге {unix-секунды: buyRatio}, по 500 точек за запрос."""
        out: dict[int, float] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(40):
            res = self._get("/v5/market/account-ratio", category="linear", symbol=symbol, period=period,
                            startTime=start, endTime=end, limit=500)
            rows = res.get("list") or []
            if not rows:
                break
            for r in rows:
                out[int(r["timestamp"]) // 1000] = _f(r["buyRatio"])
            oldest = min(int(r["timestamp"]) for r in rows)
            if oldest <= start or len(rows) < 500:
                break
            end = oldest - 1
        return out

    def account_ratio(self, symbol: str, period: str = "1h") -> float | None:
        """Доля счетов в лонге (buyRatio) по данным Bybit, 0..1."""
        res = self._get("/v5/market/account-ratio", category="linear", symbol=symbol, period=period, limit=1)
        lst = res.get("list") or []
        return _f(lst[0]["buyRatio"]) if lst else None

    def recent_trades(self, symbol: str, limit: int = 1000) -> tuple[float, float, float]:
        """Последние сделки → (покупки $, продажи $, охват в секундах)."""
        res = self._get("/v5/market/recent-trade", category="linear", symbol=symbol, limit=limit)
        buy = sell = 0.0
        ts: list[int] = []
        for r in res["list"]:
            v = _f(r.get("size")) * _f(r.get("price"))
            ts.append(int(r.get("time", 0)))
            if r.get("side") == "Buy":
                buy += v
            else:
                sell += v
        span = (max(ts) - min(ts)) / 1000 if ts else 0.0
        return buy, sell, span


def _bar(r) -> Bar:
    return Bar(int(r[0]) / 1000, _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5]), _f(r[6]))
