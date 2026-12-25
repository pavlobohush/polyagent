"""Данные по монетам с двух бирж: Binance Futures — основная (выбор автора 08.11.2026), Bybit — только для
монет, которых на Binance нет (акции, золото, мелкие альты). Интерфейс тот же, что у `Bybit`, поэтому сканер и боты разницы
не видят: tickers(), klines(), open_interest_hist(), account_ratio(), recent_trades(), usdt_perps(). Имена перпов на двух
биржах совпадают (1000PEPEUSDT и т.п.), поэтому монета — это просто имя, а биржа — где оно торгуется.

Чего у Binance нет одним запросом: OI по всем монетам (у Bybit он лежит в тикерах) — его держит опрос по кругу
(/fapi/v1/openInterest, ~oi_rps запросов в секунду, каждая монета раз в несколько минут) и цена час назад (prevPrice1h) —
сканер считает ход за час по своей поминутной истории, первый час после рестарта это поле пустое. Если Binance не ответил,
тикеры на этот тик берутся с Bybit по всем монетам, а OI — последний известный с Binance, чтобы не было ложных всплесков OI.
"""
import threading
import time

from .binance import BinanceFut, _f
from .bybit import Bybit, Ticker


class Market:
    FALLBACK_MAX_DEV = 0.15   # цена Bybit вместо молчащего Binance — не дальше 15% от последней цены Binance (иначе это другой актив)

    def __init__(self, binance: BinanceFut | None = None, bybit: Bybit | None = None, oi_rps: float = 2.0, log=print, start: bool = True):
        self.binance = binance or BinanceFut()
        self.bybit = bybit or Bybit()
        self.oi_rps, self.log = oi_rps, log
        self.universe_b: set[str] = set()      # перпы Binance
        self.universe_y: set[str] = set()      # перпы Bybit
        self.extra_y: set[str] = set()         # только на Bybit — их берём оттуда
        self.oi: dict[str, tuple[float, float]] = {}   # Binance: монета → (OI в контрактах, когда опросили)
        self.last_b: dict[str, float] = {}             # последняя цена Binance по монете — ориентир для запасных цен Bybit
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"binance_fail": 0, "oi_polls": 0, "oi_errors": 0, "universe_ts": 0.0}
        self.clock_offset: float | None = None   # часы биржи минус часы компьютера, секунды (плюс — компьютер отстаёт)
        self._clock_ts, self._clock_warned = 0.0, 0.0
        if start:
            self.refresh_universe()
            self.start()

    # ---------- вселенная ----------
    def refresh_universe(self) -> None:
        b, y = self.universe_b, self.universe_y
        try:
            b = set(self.binance.exchange_info())
        except Exception as e:
            self.log(f"! список перпов Binance: {type(e).__name__}: {str(e)[:80]}")
        try:
            y = set(self.bybit.usdt_perps())
        except Exception as e:
            self.log(f"! список перпов Bybit: {type(e).__name__}: {str(e)[:80]}")
        with self.lock:
            self.universe_b, self.universe_y, self.extra_y = b, y, y - b
            self.stats["universe_ts"] = time.time()

    def venue(self, symbol: str) -> str:
        return "binance_fut" if symbol in self.universe_b else "bybit"

    def usdt_perps(self) -> list[str]:
        return sorted(self.universe_b | self.extra_y)

    def _client(self, symbol: str):
        return self.binance if symbol in self.universe_b else self.bybit

    # ---------- часы ----------
    def check_clock(self, every: float = 600.0) -> float | None:
        """Расхождение часов компьютера с биржей (раз в 10 минут, один запрос весом 1). 22.11.2026 часы ноутбука отставали на
        5.8 с — из-за этого терялись выплаты фандинга; расхождение от 2 с пишется в журнал и видно в шапке дашборда."""
        t = time.time()
        if t - self._clock_ts < every:
            return self.clock_offset
        self._clock_ts = t
        try:
            t0 = time.time()
            srv = _f(self.binance._get("/fapi/v1/time").get("serverTime")) / 1000
            t1 = time.time()
        except Exception:
            return self.clock_offset
        if not srv:
            return self.clock_offset
        off = self.clock_offset = srv - (t0 + t1) / 2
        if abs(off) >= 2.0 and abs(off - self._clock_warned) >= 1.0:
            self._clock_warned = off
            self.log(f"! часы компьютера {'отстают от биржи' if off > 0 else 'спешат относительно биржи'} на {abs(off):.1f} с — проверьте "
                     f"синхронизацию времени Windows (фандинг книги учитывают и так, но время сделок и свечей сдвинуто)")
        return off

    # ---------- тикеры ----------
    def tickers(self) -> dict[str, Ticker]:
        """Снимок по всем монетам: Binance (ticker/24hr + premiumIndex, OI из опроса) и Bybit для остальных."""
        now = time.time()
        out: dict[str, Ticker] = {}
        with self.lock:
            oi, uni, extra = dict(self.oi), set(self.universe_b), set(self.extra_y)
        ok = False
        try:
            rows = self.binance._get("/fapi/v1/ticker/24hr", weight=40)
            prem = {p.get("symbol"): (_f(p.get("lastFundingRate")), _f(p.get("nextFundingTime")) / 1000)
                    for p in self.binance._get("/fapi/v1/premiumIndex", weight=10)}
            for r in rows:
                sym = r.get("symbol", "")
                if sym not in uni:
                    continue                                   # поставочные контракты и прочее
                last = _f(r.get("lastPrice"))
                o = oi.get(sym, (0.0, 0.0))[0]
                out[sym] = Ticker(sym, now, last, 0.0, _f(r.get("priceChangePercent")) / 100, _f(r.get("highPrice")), _f(r.get("lowPrice")),
                                  o, o * last, _f(r.get("quoteVolume")), *prem.get(sym, (0.0, 0.0)))
            ok = True
        except Exception as e:
            self.stats["binance_fail"] += 1
            self.log(f"! тикеры Binance: {type(e).__name__}: {str(e)[:80]} — этот тик с Bybit")
        if extra or not ok:
            try:
                for sym, t in self.bybit.tickers().items():
                    if sym in extra:
                        out[sym] = t
                    elif not ok and sym in uni and sym not in out:   # Binance молчит: цена с Bybit, OI — последний известный с Binance
                        ref = self.last_b.get(sym, 0.0)
                        # Одно имя — не обязательно один актив: ONUSDT на Bybit — акция ON Semi ($63), на Binance — токен ON ($0.2).
                        # 09.11 такой тик выбил шорт по сетапу по 63.01 вместо 0.237 (−26 478$). Берём цену Bybit, только
                        # если она рядом с последней ценой Binance; нет ориентира или далеко — монету на этот тик пропускаем.
                        if not ref or not t.last or abs(t.last / ref - 1) > self.FALLBACK_MAX_DEV:
                            continue
                        o = oi.get(sym, (0.0, 0.0))[0]
                        out[sym] = Ticker(sym, t.ts, t.last, t.prev1h, t.pct24h, t.high24h, t.low24h, o, o * t.last, t.turnover24h, t.funding,
                                          t.next_funding)
            except Exception as e:
                self.log(f"! тикеры Bybit: {type(e).__name__}: {str(e)[:80]}")
        if ok:
            self.last_b = {s: t.last for s, t in out.items() if s in uni and t.last}
        return out

    # ---------- OI Binance по кругу ----------
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._poll_oi, daemon=True, name="market-oi")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _poll_round(self) -> None:
        """Один круг по всем перпам Binance: OI каждой монеты (вес 1), пауза 1/oi_rps между запросами."""
        with self.lock:
            syms = sorted(self.universe_b)
        for sym in syms:
            if self._stop.is_set():
                return
            try:
                v = self.binance.open_interest_now(sym)
                with self.lock:
                    self.oi[sym] = (v, time.time())
                self.stats["oi_polls"] += 1
            except Exception as e:
                self.stats["oi_errors"] += 1
                if self.stats["oi_errors"] % 50 == 1:
                    self.log(f"! OI Binance {sym}: {type(e).__name__}: {str(e)[:80]}")
                self._stop.wait(2)
            self._stop.wait(1 / self.oi_rps)

    def _poll_oi(self) -> None:
        while not self._stop.is_set():
            if not self.universe_b:
                self._stop.wait(5)
                self.refresh_universe()
                continue
            self._poll_round()
            if time.time() - self.stats["universe_ts"] > 6 * 3600:   # новые листинги
                self.refresh_universe()

    # ---------- остальное — по бирже монеты ----------
    def klines(self, symbol: str, interval: str = "60", limit: int = 336):
        return self._client(symbol).klines(symbol, interval, limit)

    def klines_range(self, symbol: str, interval: str, start_ts: float, end_ts: float | None = None):
        return self._client(symbol).klines_range(symbol, interval, start_ts, end_ts)

    def open_interest_hist(self, symbol: str, interval: str = "1h", limit: int = 48):
        return self._client(symbol).open_interest_hist(symbol, interval, limit)

    def account_ratio(self, symbol: str, period: str = "1h"):
        return self._client(symbol).account_ratio(symbol, period)

    def recent_trades(self, symbol: str, limit: int = 1000):
        return self._client(symbol).recent_trades(symbol, limit)

    def funding_history(self, symbol: str, start_ts: float, end_ts: float | None = None):
        return self._client(symbol).funding_history(symbol, start_ts, end_ts)
