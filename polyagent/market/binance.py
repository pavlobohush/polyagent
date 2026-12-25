"""Публичный REST Binance USDⓈ-M Futures (перпы к USDT) для истории озера: свечи, фандинг, OI, доля лонгов. Ключи не нужны.

Интерфейс тот же, что у `Bybit` (klines_range, funding_history, open_interest_range, account_ratio_range), поэтому
`KlineLake` качает с него без изменений. Единицы те же, что в озере Bybit: OI в контрактах (монетах), доля лонгов 0..1,
фандинг — ставка за период, время — unix-секунды на границе часа.

История позиционирования по REST (`/futures/data/*`) у Binance — только последние 30 дней, поэтому за старые дни берём
суточные выгрузки data.binance.vision (`metrics`: каждые 5 минут OI, доля лонгов по счетам, топ-трейдеры, тейкерский
buy/sell), а по REST — только хвост. Из тех же выгрузок бесплатно достаются два ряда, которых у Bybit нет: доля
тейкерских покупок (`taker`) и доля лонгов у топ-трейдеров по позициям (`toplsr`) — озеро хранит их как доп. ряды.
Лимит Binance — 2400 единиц веса в минуту на IP; общий на процесс ограничитель держит расход ниже
`LEARN_BINANCE_WEIGHT_PER_MIN`, чтобы параллельная докачка не упиралась в 429.
"""
import concurrent.futures as cf
import csv
import io
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timezone

import requests

from ..config import LEARN_BINANCE_DATA_PER_MIN, LEARN_BINANCE_FUT_REST, LEARN_BINANCE_WEIGHT_PER_MIN, USER_AGENT
from .bybit import Bar, _f

BASE = LEARN_BINANCE_FUT_REST
VISION = "https://data.binance.vision/data/futures/um/daily/metrics"
IV = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "120": "2h", "240": "4h", "D": "1d"}
HOUR = 3600
DAY = 86400
REST_DAYS = 29          # /futures/data/* отдают только последние 30 дней
PAGE = 1000             # свечей и ставок фандинга за запрос
AUX_PAGE = 500          # точек OI / долей за запрос
METRIC_COLS = {"oi": "sum_open_interest", "lsr": "count_long_short_ratio", "toplsr": "sum_toptrader_long_short_ratio",
               "taker": "sum_taker_long_short_vol_ratio"}
REST_AUX = {"oi": ("/futures/data/openInterestHist", lambda r: _f(r["sumOpenInterest"])),
            "lsr": ("/futures/data/globalLongShortAccountRatio", lambda r: _f(r["longAccount"])),
            "toplsr": ("/futures/data/topLongShortPositionRatio", lambda r: _f(r["longAccount"])),
            "taker": ("/futures/data/takerlongshortRatio", lambda r: _share(_f(r["buySellRatio"])))}


def _share(ratio: float) -> float:
    """Отношение long/short (или buy/sell) → доля 0..1, как buyRatio у Bybit."""
    return ratio / (1 + ratio) if ratio > 0 else 0.0


def _bar(r) -> Bar:
    """Строка klines: [openTime, o, h, l, c, объём в монетах, closeTime, оборот в USDT, сделок, ...]."""
    return Bar(int(r[0]) / 1000, _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5]), _f(r[7]))


def parse_metrics(text: str) -> dict[int, dict[str, float]]:
    """CSV суточной выгрузки metrics → {unix-секунды границы часа: {oi, lsr, toplsr, taker}}.
    Строки идут каждые 5 минут; на час берём ближайшую к его началу. Доли — из отношений long/short."""
    best: dict[int, tuple[float, dict[str, float]]] = {}
    days: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(text)):
        ct = (row.get("create_time") or "")[:19]
        if len(ct) < 19:
            continue
        day = days.get(ct[:10])
        if day is None:
            try:
                day = days[ct[:10]] = int(datetime.strptime(ct[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                continue
        try:
            t = day + int(ct[11:13]) * 3600 + int(ct[14:16]) * 60 + int(ct[17:19])
        except ValueError:
            continue
        hour = t // HOUR * HOUR
        dist = t - hour
        if hour not in best or dist < best[hour][0]:
            best[hour] = (dist, {"oi": _f(row.get(METRIC_COLS["oi"])),
                                 "lsr": _share(_f(row.get(METRIC_COLS["lsr"]))),
                                 "toplsr": _share(_f(row.get(METRIC_COLS["toplsr"]))),
                                 "taker": _share(_f(row.get(METRIC_COLS["taker"])))})
    return {h: v for h, (_, v) in best.items()}


class _Limiter:
    """Скользящий бюджет веса запросов за минуту, общий на все клиенты процесса (потоки докачки)."""

    def __init__(self, budget: int, clock=time.monotonic, sleep=time.sleep):
        self.budget = budget
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.q: deque[tuple[float, int]] = deque()

    def take(self, weight: int) -> None:
        while True:
            with self.lock:
                now = self.clock()
                while self.q and now - self.q[0][0] > 60:
                    self.q.popleft()
                if sum(w for _, w in self.q) + weight <= self.budget or not self.q:
                    self.q.append((now, weight))
                    return
                wait = 60 - (now - self.q[0][0]) + 0.05
            self.sleep(min(max(wait, 0.05), 5))


class BinanceFut:
    EXTRA_AUX = ("taker", "toplsr")      # доп. ряды для озера из тех же выгрузок
    limiter = _Limiter(LEARN_BINANCE_WEIGHT_PER_MIN)
    data_limiter = _Limiter(LEARN_BINANCE_DATA_PER_MIN)   # /futures/data/* считаются отдельно и жёстче

    def __init__(self, timeout: float = 15):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.timeout = timeout
        self._onboard: dict[str, float] | None = None
        self._metrics: tuple[str, dict[int, dict | None]] = ("", {})   # (монета, {день: часовые строки | None если файла нет})

    # ---------- REST ----------
    def _get(self, path: str, weight: int = 1, **params):
        (self.data_limiter if path.startswith("/futures/data") else self.limiter).take(weight)
        r = self.s.get(BASE + path, params=params, timeout=self.timeout)
        if r.status_code in (429, 418):
            raise RuntimeError(f"binance {path}: HTTP {r.status_code} Too Many Requests, Retry-After {r.headers.get('Retry-After')}")
        r.raise_for_status()
        d = r.json()
        if isinstance(d, dict) and "code" in d and "msg" in d:
            raise RuntimeError(f"binance {path}: {d['code']} {d['msg']}")
        return d

    def exchange_info(self) -> dict[str, float]:
        """Торгуемые перпы к USDT → дата листинга (unix-секунды)."""
        if self._onboard is None:
            info = self._get("/fapi/v1/exchangeInfo")
            self._onboard = {s["symbol"]: _f(s.get("onboardDate", 0)) / 1000 for s in info.get("symbols", [])
                             if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT"}
        return self._onboard

    def usdt_perps(self) -> list[str]:
        return sorted(self.exchange_info())

    def onboard(self, symbol: str) -> float | None:
        return self.exchange_info().get(symbol)

    def turnover24h(self) -> dict[str, float]:
        """Оборот за сутки в USDT по всем перпам к USDT."""
        perps = self.exchange_info()
        rows = self._get("/fapi/v1/ticker/24hr", weight=40)
        return {r["symbol"]: _f(r.get("quoteVolume")) for r in rows if r.get("symbol") in perps}

    def klines(self, symbol: str, interval: str = "60", limit: int = 400) -> list[Bar]:
        """Последние свечи по возрастанию (последняя — незакрытая), как у Bybit.klines — для графика в дашборде."""
        rows = self._get("/fapi/v1/klines", weight=1 if limit < 100 else 2 if limit <= 500 else 5, symbol=symbol, interval=IV[interval],
                         limit=min(limit, 1500))   # до 100 свечей биржа считает за вес 1 — так ходит проверка фитилей по открытым позициям
        return sorted((_bar(r) for r in rows), key=lambda b: b.ts)

    def open_interest_now(self, symbol: str) -> float:
        """Текущий OI в контрактах (вес 1) — Market опрашивает им все перпы по кругу."""
        return _f(self._get("/fapi/v1/openInterest", symbol=symbol).get("openInterest"))

    def account_ratio(self, symbol: str, period: str = "1h") -> float | None:
        """Доля счетов в лонге 0..1 (globalLongShortAccountRatio), как buyRatio у Bybit."""
        rows = self._get("/futures/data/globalLongShortAccountRatio", symbol=symbol, period=period, limit=1)
        return _f(rows[-1].get("longAccount")) if rows else None

    def recent_trades(self, symbol: str, limit: int = 1000) -> tuple[float, float, float]:
        """Последние сделки (aggTrades, вес 20) → (покупки $, продажи $, охват в секундах); m — покупатель-мейкер ⇒ продали по рынку."""
        rows = self._get("/fapi/v1/aggTrades", weight=20, symbol=symbol, limit=min(limit, 1000))
        buy = sell = 0.0
        ts: list[int] = []
        for r in rows:
            v = _f(r.get("p")) * _f(r.get("q"))
            ts.append(int(r.get("T") or 0))
            if r.get("m"):
                sell += v
            else:
                buy += v
        return buy, sell, (max(ts) - min(ts)) / 1000 if ts else 0.0

    def open_interest_hist(self, symbol: str, interval: str = "1h", limit: int = 200) -> list[tuple[float, float]]:
        """История OI [(unix-секунды, контракты)] по возрастанию, как у Bybit.open_interest_hist (у Binance не глубже 30 дней)."""
        rows = self._get("/futures/data/openInterestHist", symbol=symbol, period=interval, limit=min(limit, AUX_PAGE))
        return sorted((int(r["timestamp"]) / 1000, _f(r["sumOpenInterest"])) for r in rows)

    def klines_range(self, symbol: str, interval: str, start_ts: float, end_ts: float | None = None) -> list[Bar]:
        """Свечи за период по возрастанию, с пагинацией вперёд (до 1000 за запрос). interval как у Bybit: 1, 5, 15, 60, 240, D."""
        out: dict[int, Bar] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(80):
            rows = self._get("/fapi/v1/klines", weight=5, symbol=symbol, interval=IV[interval], startTime=start, endTime=end, limit=PAGE)
            if not rows:
                break
            for r in rows:
                out[int(r[0])] = _bar(r)
            last = max(int(r[0]) for r in rows)
            if len(rows) < PAGE or last >= end:
                break
            start = last + 1
        return sorted(out.values(), key=lambda b: b.ts)

    def funding_history(self, symbol: str, start_ts: float, end_ts: float | None = None) -> dict[int, float]:
        """Ставки фандинга {unix-секунды выплаты: ставка} за период."""
        out: dict[int, float] = {}
        start = int(start_ts * 1000)
        end = int((end_ts or time.time()) * 1000)
        for _ in range(40):
            rows = self._get("/fapi/v1/fundingRate", symbol=symbol, startTime=start, endTime=end, limit=PAGE)
            if not rows:
                break
            for r in rows:
                out[int(r["fundingTime"]) // 1000] = _f(r["fundingRate"])
            last = max(int(r["fundingTime"]) for r in rows)
            if len(rows) < PAGE or last >= end:
                break
            start = last + 1
        return out

    # ---------- OI и позиционирование ----------
    def open_interest_range(self, symbol: str, start_ts: float, end_ts: float | None = None, interval: str = "1h") -> dict[int, float]:
        return self._aux(symbol, "oi", start_ts, end_ts)

    def account_ratio_range(self, symbol: str, start_ts: float, end_ts: float | None = None, period: str = "1h") -> dict[int, float]:
        return self._aux(symbol, "lsr", start_ts, end_ts)

    def extra_aux_range(self, symbol: str, kind: str, start_ts: float, end_ts: float | None = None) -> dict[int, float]:
        return self._aux(symbol, kind, start_ts, end_ts)

    def _aux(self, symbol: str, kind: str, start_ts: float, end_ts: float | None) -> dict[int, float]:
        """Часовой ряд {unix-секунды: значение}: старые дни — из суточных выгрузок, хвост (сегодня и чего в выгрузках ещё нет) — по REST."""
        now = end_ts or time.time()
        listed = self.onboard(symbol)
        start = max(start_ts, listed) if listed else start_ts
        out: dict[int, float] = {}
        today = int(now // DAY) * DAY
        days = list(range(int(start // DAY) * DAY, today, DAY))
        for day, rows in self._metrics_days(symbol, days).items():
            for ts, vals in (rows or {}).items():
                if start <= ts <= now:
                    out[ts] = vals[kind]
        tail = max(start, now - REST_DAYS * DAY, (max(out) + HOUR) if out else start)
        if tail <= now - HOUR:
            out.update(self._rest_aux(symbol, kind, tail, now))
        return out

    def _metrics_days(self, symbol: str, days: list[int], workers: int = 8) -> dict[int, dict | None]:
        """Выгрузки по дням с кешем на монету: второй ряд (доля лонгов) берётся из тех же файлов без новых скачиваний."""
        if self._metrics[0] != symbol:
            self._metrics = (symbol, {})
        cache = self._metrics[1]
        missing = [d for d in days if d not in cache]
        if missing:
            if len(missing) == 1 or workers <= 1:
                for d in missing:
                    cache[d] = self._download_day(symbol, d)
            else:
                with cf.ThreadPoolExecutor(max_workers=workers) as ex:
                    for d, rows in zip(missing, ex.map(lambda d: self._download_day(symbol, d), missing)):
                        cache[d] = rows
        return {d: cache.get(d) for d in days}

    def _download_day(self, symbol: str, day: int) -> dict | None:
        """Один суточный zip с data.binance.vision → часовые строки; None, если файла нет (монета ещё не торговалась / день не выложен)."""
        date = time.strftime("%Y-%m-%d", time.gmtime(day))
        r = requests.get(f"{VISION}/{symbol}/{symbol}-metrics-{date}.zip", headers={"User-Agent": USER_AGENT}, timeout=30)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError(f"binance vision {symbol} {date}: HTTP {r.status_code}")
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            name = next((n for n in z.namelist() if n.endswith(".csv")), None)
            if not name:
                return None
            return parse_metrics(z.read(name).decode("utf-8", "replace"))

    def _rest_aux(self, symbol: str, kind: str, start_ts: float, end_ts: float) -> dict[int, float]:
        """Хвост ряда по REST (не старше 30 дней), по 500 точек за запрос, период 1 час."""
        path, pick = REST_AUX[kind]
        out: dict[int, float] = {}
        start = int(start_ts * 1000)
        end = int(end_ts * 1000)
        for _ in range(10):
            rows = self._get(path, symbol=symbol, period="1h", startTime=start, endTime=end, limit=AUX_PAGE)
            if not rows:
                break
            for r in rows:
                out[int(r["timestamp"]) // 1000] = pick(r)
            last = max(int(r["timestamp"]) for r in rows)
            if len(rows) < AUX_PAGE or last >= end:
                break
            start = last + 1
        return out
