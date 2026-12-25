"""Коллектор ленты и стакана по WebSocket → data/learn/flow*.db. Источники: Binance Spot (основной), Binance Futures
(по флагу LEARN_BINANCE_FUT) и Bybit perp.

Один класс FlowCollector на источник; протокол биржи вынесен в адаптер (BybitWS / BinanceSpotWS / BinanceFuturesWS), а вся
логика — агрегаты, стены, выносы, перетягивание, сигналы — общая (см. book.py). Набор монет живой: ядро по обороту плюс
«проснувшиеся» монеты, которые сканер подкидывает через set_symbols(). Сырой поток не хранится — только агрегаты и события.
Переподключается сам, раз в час чистит старое (ретеншн). Адаптер может держать несколько соединений на слот (urls: роль →
адрес) — фьючерсам Binance нужны два.

Про «фьючерсы Binance по WebSocket не отвечают»: это не гео-блок. С апреля 2026 Binance развёл потоки фьючерсов по путям
(/market — aggTrade, markPrice, kline, ticker; /public — depth, bookTicker); старый wss://fstream.binance.com/stream отдаёт
только public-потоки, поэтому подписка на aggTrade там молчит при успешном рукопожатии. Проверено 08.11.2026 из 16 регионов
Fly и из Норвегии: с правильными путями фьючерсы отвечают отовсюду, из Амстердама тоже (из США у Binance 451 на REST).
"""
import asyncio
import json
import math
import sqlite3
import threading
import time
from array import array
from pathlib import Path

from ..lockdb import LockedDB
from .book import Book, LiqTracker, TradeAgg, WallTracker

BYBIT_WS = "wss://stream.bybit.com/v5/public/linear"
BINANCE_WS = "wss://stream.binance.com:443/stream"
BINANCE_WS_ALT = "wss://data-stream.binance.vision/stream"
BINANCE_REST = "https://api.binance.com"
BINANCE_FUT_WS = "wss://fstream.binance.com"        # база; адаптер сам добавляет /market/stream (лента) и /public/stream (стакан)
BINANCE_FUT_REST = "https://fapi.binance.com"
SCHEMA = """
CREATE TABLE IF NOT EXISTS flow_1m (symbol TEXT, ts INTEGER, buy_usd REAL, sell_usd REAL, n INTEGER, big_n INTEGER,
  max_usd REAL, vwap REAL, PRIMARY KEY (symbol, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS big_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, side TEXT, price REAL, usd REAL);
CREATE TABLE IF NOT EXISTS bursts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, side TEXT, usd REAL, ratio REAL, price REAL);
CREATE TABLE IF NOT EXISTS book_snap (symbol TEXT, ts INTEGER, mid REAL, spread_bps REAL, bid_1pct REAL, ask_1pct REAL,
  bid_2pct REAL, ask_2pct REAL, imb_1pct REAL, walls_bid INTEGER, walls_ask INTEGER, PRIMARY KEY (symbol, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS walls (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, price REAL, usd_max REAL,
  first_ts REAL, last_ts REAL, life_s REAL, outcome TEXT, mid_first REAL, mid_end REAL, seen INTEGER, buy_usd REAL, sell_usd REAL);
CREATE TABLE IF NOT EXISTS subs (ts REAL, symbol TEXT, op TEXT, why TEXT);
CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, kind TEXT, strength INTEGER, price REAL,
  text TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS big_trades_ts ON big_trades(symbol, ts);
CREATE INDEX IF NOT EXISTS bursts_sym_ts ON bursts(symbol, ts);
CREATE INDEX IF NOT EXISTS flow_1m_ts ON flow_1m(ts);
CREATE TABLE IF NOT EXISTS liqs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, side TEXT, price REAL, usd REAL);
CREATE INDEX IF NOT EXISTS liqs_ts ON liqs(symbol, ts);
CREATE INDEX IF NOT EXISTS walls_ts ON walls(symbol, first_ts);
CREATE TABLE IF NOT EXISTS book_levels (symbol TEXT, ts INTEGER, mid REAL, bid REAL, bid_usd REAL, ask REAL, ask_usd REAL, bids BLOB, asks BLOB,
  PRIMARY KEY (symbol, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS keep (symbol TEXT, t0 REAL, t1 REAL, why TEXT, PRIMARY KEY (symbol, t0)) WITHOUT ROWID;
"""
# book_levels — лестница стакана монет под подробной записью (set_detail): bids и asks — float32 по полосам book.LADDER_EDGES, $.
# keep — «дело» монеты: строки этой монеты с ts между t0 и t1 ретеншн не трогает (разгон должен пережить чистку ленты и срезов).
KEEP_TABLES = ("flow_1m", "book_snap", "book_levels")


def pack_levels(vals) -> bytes:
    return array("f", vals).tobytes()


def unpack_levels(blob: bytes) -> list[float]:
    a = array("f")
    a.frombytes(blob)
    return list(a)
LABELS = {"bybit": "Bybit", "binance_spot": "Binance", "binance_fut": "Binance Fut"}


# ================= адаптеры бирж =================

class BybitWS:
    """Bybit v5 public linear: publicTrade.<sym>, orderbook.<depth>.<sym>; подписка ≤ 10 тем за сообщение, ping раз в 20 с."""
    name = "bybit"
    needs_ping = True

    def __init__(self, collector, depth: int = 200):
        self.c, self.depth, self.url = collector, depth, BYBIT_WS
        self.refused: set[str] = set()      # какие отказы в подписке уже записаны в лог (по одному разу)

    def topics(self, sym: str, trades_only: bool = False) -> list[str]:
        """Лента и ликвидации всегда, стакан — если не trades_only."""
        base = [f"publicTrade.{sym}", f"allLiquidation.{sym}"]
        return base if trades_only else base + [f"orderbook.{self.depth}.{sym}"]

    async def subscribe(self, ws, syms: list[str], role: str = "", trades_only: bool = False) -> None:
        """Одно сообщение на монету. Bybit отклоняет подписку целиком, если в ней есть хоть одна неизвестная ему тема
        (`handler not found`), а в наборе бывают монеты, которых на Bybit нет (ядро набирается и по Binance). Пока темы шли
        пачками по десять вперемешку, такая монета молча оставляла без стакана или ленты соседей по пачке (12.11: после
        перезапуска у пяти монет, включая сделку книги разгона KGEN, с Bybit шла лента, но не стакан)."""
        for k, s in enumerate(syms):
            await ws.send(json.dumps({"op": "subscribe", "args": self.topics(s, trades_only)}))
            if len(syms) > 15 and k % 5 == 4:          # сотни монет: не выстреливать все сообщения разом
                await asyncio.sleep(0.05)

    async def unsubscribe(self, ws, syms: list[str], role: str = "", trades_only: bool = False) -> None:
        for s in syms:
            await ws.send(json.dumps({"op": "unsubscribe", "args": self.topics(s, trades_only)}))

    async def ping(self, ws) -> None:
        await ws.send(json.dumps({"op": "ping"}))

    def forget(self, sym: str) -> None:
        pass

    def supports(self, sym: str) -> bool:
        return True

    async def handle(self, ws, raw) -> None:
        msg = json.loads(raw)
        topic = msg.get("topic")
        if not topic:
            if msg.get("op") == "subscribe" and msg.get("success") is False:   # отказ в подписке: раньше терялся молча
                why = str(msg.get("ret_msg") or "")[:120]
                if why not in self.refused:
                    self.refused.add(why)
                    self.c.log(f"{time.strftime('%H:%M:%S')} {self.c.label}: подписка отклонена — {why}")
            return   # pong / подтверждение подписки
        self.c.stats["msgs"] += 1
        kind, _, sym = topic.partition(".")
        if kind == "publicTrade":
            for t in msg.get("data") or []:
                self.c.on_trade(sym, int(t["T"]) / 1000, t["S"], float(t["p"]), float(t["v"]))
            self.c.after_trades(sym)
        elif kind == "orderbook":
            sym = topic.rsplit(".", 1)[-1]
            ts = int(msg.get("ts") or 0) / 1000 or time.time()
            self.c.on_book(sym, msg.get("type", "delta"), msg.get("data") or {}, ts)
        elif kind == "allLiquidation":                      # S — сторона позиции: Buy = ликвидирован лонг
            for t in msg.get("data") or []:
                self.c.on_liq(sym, int(t["T"]) / 1000, "long" if t.get("S") == "Buy" else "short", float(t["p"]), float(t["v"]))


class BinanceSpotWS:
    """Binance Spot combined stream: <sym>@aggTrade и <sym>@depth (раз в секунду) или @depth@100ms. Стакан собирается по
    официальному алгоритму: REST-снимок + буфер дельт, дальше дельты по номерам U/u, разрыв → пересинхронизация.
    База для BinanceFuturesWS: отличия вынесены в urls / book_role / depth_stream / streams / depth_path / _breaks."""
    name = "binance_spot"
    needs_ping = False   # Binance сам шлёт ping-кадры, websockets отвечает на них автоматически
    depth_path = "/api/v3/depth"
    ticker_path = "/api/v3/ticker/24hr"

    def __init__(self, collector, url: str = BINANCE_WS, rest: str = BINANCE_REST, universe: set[str] | None = None, depth_ms: int = 1000):
        self.c, self.url, self.rest = collector, url, rest
        self.universe = set(universe) if universe is not None else None
        self.depth_ms = depth_ms
        self.sync: dict[str, dict] = {}
        self.alias: dict[str, tuple[str, float]] = {}   # наше имя (как у Bybit) → (имя на Binance, множитель цены): 1000PEPEUSDT → PEPEUSDT ×1000
        self._rev: dict[str, str] = {}                  # имя на Binance → наше
        self._id = 0
        self._sem = asyncio.Semaphore(3)

    @property
    def urls(self) -> dict[str, str]:
        """Соединения на слот: роль → адрес. У спота одно соединение несёт и ленту, и стакан."""
        return {"": self.url}

    def book_role(self, role: str) -> bool:
        """Идёт ли по соединению этой роли стакан (тогда при (пере)подписке собираем его заново)."""
        return True

    def supports(self, sym: str) -> bool:
        if self.universe is None or sym in self.universe:
            return True
        return sym.startswith("1000") and sym[4:] in self.universe

    def ex_name(self, sym: str) -> str:
        """Имя пары на Binance. Контракты Bybit вида 1000PEPEUSDT — это PEPEUSDT на споте, цена там в 1000 раз меньше."""
        if sym not in self.alias:
            direct = self.universe is None or sym in self.universe
            self.alias[sym] = (sym, 1.0) if direct else (sym[4:], 1000.0)
            self._rev[self.alias[sym][0]] = sym
        return self.alias[sym][0]

    def our_name(self, exsym: str) -> tuple[str, float]:
        sym = self._rev.get(exsym, exsym)
        return sym, self.alias.get(sym, (exsym, 1.0))[1]

    @staticmethod
    def scaled(levels, k: float) -> list:
        """Уровни стакана в ценах контракта Bybit (×k) и его штуках (/k): доллары не меняются, график совпадает."""
        return [[float(p) * k, float(q) / k] for p, q in levels] if k != 1.0 else levels

    @staticmethod
    def load_universe(rest: str = BINANCE_REST, timeout: float = 15) -> set[str]:
        """Торгуемые спот-пары к USDT (имена совпадают с перпами Bybit почти всегда)."""
        import requests
        r = requests.get(f"{rest}/api/v3/exchangeInfo", timeout=timeout)
        r.raise_for_status()
        return {s["symbol"] for s in r.json().get("symbols", []) if s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"}

    def depth_stream(self) -> str:
        return "@depth@100ms" if self.depth_ms == 100 else "@depth"          # @depth = раз в секунду, в 10 раз дешевле по CPU

    def streams(self, syms: list[str], role: str = "", trades_only: bool = False) -> list[str]:
        ex = [self.ex_name(s).lower() for s in syms]
        agg = [f"{s}@aggTrade" for s in ex]
        return agg if trades_only else agg + [f"{s}{self.depth_stream()}" for s in ex]

    async def _send(self, ws, method: str, params: list[str]) -> None:
        for i in range(0, len(params), 100):          # ≤ 5 сообщений в секунду на соединение
            self._id += 1
            await ws.send(json.dumps({"method": method, "params": params[i:i + 100], "id": self._id}))
            await asyncio.sleep(0.25)

    async def subscribe(self, ws, syms: list[str], role: str = "", trades_only: bool = False) -> None:
        if self.book_role(role) and not trades_only:
            for s in syms:
                self.sync.pop(s, None)                 # после (пере)подключения стакан собираем заново
        await self._send(ws, "SUBSCRIBE", self.streams(syms, role, trades_only))

    async def unsubscribe(self, ws, syms: list[str], role: str = "", trades_only: bool = False) -> None:
        if self.book_role(role) and not trades_only:
            for s in syms:
                self.sync.pop(s, None)
        await self._send(ws, "UNSUBSCRIBE", self.streams(syms, role, trades_only))

    async def ping(self, ws) -> None:
        pass

    def forget(self, sym: str) -> None:
        self.sync.pop(sym, None)

    async def handle(self, ws, raw) -> None:
        msg = json.loads(raw)
        d = msg.get("data")
        if not d:
            return   # ответ на SUBSCRIBE
        self.c.stats["msgs"] += 1
        e = d.get("e")
        if e == "aggTrade":
            sym, k = self.our_name(d["s"])
            self.c.on_trade(sym, int(d["T"]) / 1000, "Sell" if d.get("m") else "Buy", float(d["p"]) * k, float(d["q"]) / k)   # m: покупатель — мейкер ⇒ агрессор продавал
            self.c.after_trades(sym)
        elif e == "depthUpdate":
            await self._depth(d)
        elif e == "forceOrder":                             # ордер ликвидации: SELL = ликвидирован лонг
            o = d.get("o") or {}
            sym, k = self.our_name(o.get("s", ""))
            self.c.on_liq(sym, int(o.get("T") or 0) / 1000, "long" if o.get("S") == "SELL" else "short",
                          float(o.get("ap") or o.get("p") or 0) * k, float(o.get("q") or 0) / k)

    # ---- стакан: нумерация обновлений ----
    @staticmethod
    def _stale(ev: dict, last: int) -> bool:
        """Всё из события уже учтено (u не вырос)."""
        return int(ev["u"]) <= last

    @staticmethod
    def _breaks(ev: dict, prev: int, first: bool = False) -> bool:
        """Порвалась ли нумерация. Спот: событие должно начинаться не дальше prev+1 (пересечения диапазонов — норма);
        first — первое событие после снимка (у спота правило то же)."""
        return int(ev["U"]) > prev + 1

    async def _depth(self, d: dict) -> None:
        sym, k = self.our_name(d["s"])
        st = self.sync.get(sym)
        now = time.time()
        if st is None or st["state"] == "none":
            if st and now < st.get("retry_after", 0):
                return
            st = self.sync[sym] = {"state": "buffering", "buffer": [d], "last_u": None, "retry_after": 0.0}
            asyncio.create_task(self._snapshot(sym))
            return
        if st["state"] == "buffering":
            if len(st["buffer"]) < 3000:
                st["buffer"].append(d)
            return
        if self._stale(d, st["last_u"]):
            return
        if self._breaks(d, st["last_u"], st.get("first", False)):    # пропущены обновления — стакан недостоверен
            self.c.log(f"! {self.name} {sym}: разрыв стакана (U={d['U']}, u={d['u']}, pu={d.get('pu', '-')}, было {st['last_u']}), пересинхронизация")
            st["state"] = "none"
            st["retry_after"] = now + 2
            return
        st["last_u"], st["first"] = int(d["u"]), False
        self.c.on_book(sym, "delta", {"b": self.scaled(d["b"], k), "a": self.scaled(d["a"], k)}, int(d["E"]) / 1000)

    def load_turnover(self, timeout: float = 20) -> dict[str, float]:
        """Оборот за сутки в USDT по всем парам биржи (имена биржи): сиды «обычной минуты», пока своей ленты мало.
        Оборот Bybit для Binance не годится: на фьючерсах Binance он в разы больше, на споте — меньше."""
        import requests
        r = requests.get(f"{self.rest}{self.ticker_path}", timeout=timeout)
        r.raise_for_status()
        return {t["symbol"]: float(t.get("quoteVolume") or 0.0) for t in r.json() if isinstance(t, dict) and "symbol" in t}

    def _fetch(self, sym: str) -> dict:
        import requests                                   # 500 уровней на сторону, дальше стакан дорисуют дельты
        r = requests.get(f"{self.rest}{self.depth_path}", params={"symbol": self.ex_name(sym), "limit": 500}, timeout=10)
        r.raise_for_status()
        return r.json()

    async def _snapshot(self, sym: str) -> None:
        async with self._sem:
            try:
                snap = await asyncio.to_thread(self._fetch, sym)
            except Exception as e:
                self.c.log(f"! {self.name} {sym}: снимок стакана не получен: {type(e).__name__}: {str(e)[:60]}")
                self.sync[sym] = {"state": "none", "buffer": [], "last_u": None, "retry_after": time.time() + 15}
                return
        st = self.sync.get(sym)
        if not st or st["state"] != "buffering":
            return
        last_id = int(snap["lastUpdateId"])
        k = self.alias.get(sym, (sym, 1.0))[1]
        self.c.on_book(sym, "snapshot", {"b": self.scaled(snap["bids"], k), "a": self.scaled(snap["asks"], k)}, time.time())
        prev, first = last_id, True                       # first: ни одной дельты после снимка ещё не применили
        for ev in st["buffer"]:
            if self._stale(ev, last_id):
                continue
            if self._breaks(ev, prev, first):             # буфер начался позже снимка — переснимем
                self.c.log(f"! {self.name} {sym}: буфер дельт не стыкуется со снимком, повтор")
                self.sync[sym] = {"state": "none", "buffer": [], "last_u": None, "retry_after": time.time() + 2}
                return
            prev, first = int(ev["u"]), False
            self.c.on_book(sym, "delta", {"b": self.scaled(ev["b"], k), "a": self.scaled(ev["a"], k)}, int(ev["E"]) / 1000)
        st.update(state="synced", last_u=prev, buffer=[], first=first)


class BinanceFuturesWS(BinanceSpotWS):
    """Binance USDⓈ-M Futures (перпы). С апреля 2026 поток разведён по путям: лента <sym>@aggTrade идёт только с
    wss://fstream.binance.com/market/stream, стакан <sym>@depth@500ms (или @100ms) — только с /public/stream, а старый
    /stream отдаёт лишь public-потоки (aggTrade на нём молчит при успешном рукопожатии). Поэтому на слот два соединения —
    роли market и public. Стакан: REST-снимок /fapi/v1/depth, дальше дельты, непрерывность по pu (= u предыдущего события).
    Имена контрактов совпадают с Bybit (1000PEPEUSDT и т.п.), цены те же; алиас 1000X → X остаётся на редкий случай."""
    name = "binance_fut"
    depth_path = "/fapi/v1/depth"
    ticker_path = "/fapi/v1/ticker/24hr"

    def __init__(self, collector, url: str = BINANCE_FUT_WS, rest: str = BINANCE_FUT_REST, universe: set[str] | None = None, depth_ms: int = 500):
        base = url.rstrip("/")
        for tail in ("/stream", "/ws"):                   # в LEARN_BINANCE_FUT_WS можно дать и полный адрес старого вида
            if base.endswith(tail):
                base = base[: -len(tail)]
        super().__init__(collector, base, rest, universe=universe, depth_ms=depth_ms)

    @property
    def urls(self) -> dict[str, str]:
        return {"market": f"{self.url}/market/stream", "public": f"{self.url}/public/stream"}

    def book_role(self, role: str) -> bool:
        return role != "market"                           # переподключение ленты стакан не трогает

    @staticmethod
    def load_universe(rest: str = BINANCE_FUT_REST, timeout: float = 15) -> set[str]:
        """Торгуемые бессрочные контракты к USDT (имена те же, что у Bybit)."""
        import requests
        r = requests.get(f"{rest}/fapi/v1/exchangeInfo", timeout=timeout)
        r.raise_for_status()
        return {s["symbol"] for s in r.json().get("symbols", [])
                if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT"}

    def depth_stream(self) -> str:
        if self.depth_ms == 100:
            return "@depth@100ms"
        return "@depth" if self.depth_ms == 250 else "@depth@500ms"   # @depth без суффикса у фьючерсов = 250 мс

    def streams(self, syms: list[str], role: str = "", trades_only: bool = False) -> list[str]:
        ex = [self.ex_name(s).lower() for s in syms]
        agg = [f"{s}@aggTrade" for s in ex] + [f"{s}@forceOrder" for s in ex]   # ликвидации идут тем же соединением, что лента
        depth = [] if trades_only else [f"{s}{self.depth_stream()}" for s in ex]
        return agg if role == "market" else depth if role == "public" else agg + depth

    @staticmethod
    def _breaks(ev: dict, prev: int, first: bool = False) -> bool:
        """Первое событие после снимка должно его накрывать (U ≤ lastUpdateId ≤ u), дальше pu каждого = u предыдущего."""
        if int(ev.get("pu", -1)) == prev:                 # ровное продолжение (в т.ч. снимок совпал с u события)
            return False
        return int(ev["U"]) > prev if first else True


# ================= коллектор =================

class FlowCollector:
    def __init__(self, db_path: Path | str, symbols: list[str], depth: int = 200, big_usd: float = 1e4,
                 wall_usd: float = 2e4, wall_ratio: float = 8.0, burst_usd: float = 3e4, burst_ratio: float = 8.0,
                 snap_every: float = 10.0, per_conn: int = 40, log=print,
                 keep_snap_days: int = 30, keep_events_days: int = 120, keep_minutes_days: int = 365, max_symbols: int = 80,
                 on_event=None, big_mult: float = 15.0, wall_minutes: float = 20.0, burst_mult: float = 5.0,
                 camp_usd: float = 5e4, camp_mult: float = 10.0, seeds: dict[str, float] | None = None,
                 wall_depth_frac: float = 0.03, big_tg: float = 2e5, burst_tg: float = 2e5, camp_big: float = 3e5, wall_quiet_s: float = 90.0,
                 exchange: str = "bybit", universe: set[str] | None = None, ws_url: str | None = None, depth_ms: int = 1000,
                 tape: list[str] | None = None, tape_per_conn: int = 200, max_tape: int = 1000, keep_tape_minutes_days: int = 3,
                 burst_floor_min: float = 0.0, burst_floor_frac: float = 0.0):
        """Пороги относительные: big_usd/wall_usd/burst_usd — нижние планки в $, big_mult — крупная сделка в медианных сделках
        монеты, wall_minutes и burst_mult — в обычных минутах её оборота, camp_* — перетягивание. seeds: монета → оборот/сутки
        (ориентир, пока своей ленты мало). exchange: bybit | binance_spot | binance_fut; universe — какие монеты биржа вообще торгует.
        symbols — стакан и лента (ядро и проснувшиеся), tape — только лента (без стакана): крупные сделки, выносы и перетягивания
        видны на любом графике; таких монет сотни, поэтому у них своих соединений по tape_per_conn монет и минуты живут
        keep_tape_minutes_days дней. burst_floor_frac / burst_floor_min — планка выноса у тихой монеты: доля её суточного
        оборота, но не меньше минимума и не больше burst_usd (0 — планка общая для всех)."""
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.exchange = exchange
        self.label = LABELS.get(exchange, exchange)
        self.universe = set(universe) if universe is not None else None
        self.depth, self.snap_every, self.per_conn, self.log = depth, snap_every, per_conn, log
        self.big_usd, self.wall_usd, self.wall_ratio, self.burst_usd, self.burst_ratio = big_usd, wall_usd, wall_ratio, burst_usd, burst_ratio
        self.big_mult, self.wall_minutes, self.burst_mult, self.camp_usd, self.camp_mult = big_mult, wall_minutes, burst_mult, camp_usd, camp_mult
        self.wall_depth_frac, self.big_tg, self.burst_tg, self.camp_big, self.wall_quiet_s = wall_depth_frac, big_tg, burst_tg, camp_big, wall_quiet_s
        self.burst_floor_min, self.burst_floor_frac = burst_floor_min, burst_floor_frac
        self.own_turnover: dict[str, float] = {}        # оборот/сутки с самой биржи (наше имя монеты) — приоритетнее сидов сканера
        self._exchange_turnover: dict[str, float] = {}  # то же по всем парам биржи (её имена) — для монет, которые подключат позже
        self._last_turnover = 0.0
        self.first_snap_ts: dict[str, float] = {}       # первый срез стакана по монете: стены, что уже стояли, не «новые»
        self.seeds: dict[str, float] = dict(seeds or {})
        self.max_symbols, self.max_tape = max_symbols, max_tape
        self.tape: set[str] = set()                     # монеты, у которых слушаем только ленту (без стакана)
        self.detail: set[str] = set()                   # монеты под подробной записью: к срезу стакана пишется лестница уровней
        self.keep_tape_minutes = keep_tape_minutes_days
        self.books: dict[str, Book] = {}
        self.walls: dict[str, WallTracker] = {}
        self.trades: dict[str, TradeAgg] = {}
        self.liqs: dict[str, LiqTracker] = {}          # ликвидации по монете (создаётся с первой ликвидацией)
        self.last_snap: dict[str, float] = {}
        self.symbols: list[str] = []
        n_slots = max(1, math.ceil(max_symbols / per_conn))
        self.slots: list[dict] = [{"symbols": set(), "queues": {}, "tape": False} for _ in range(n_slots)]   # queues: роль → очередь команд соединению
        self.tape_slots: list[dict] = [{"symbols": set(), "queues": {}, "tape": True}
                                       for _ in range(max(1, math.ceil(max_tape / tape_per_conn)))]   # только лента: монет на соединение больше
        self.stats = {"msgs": 0, "trades": 0, "reconnects": 0, "started": time.time(), "last_msg": 0.0,
                      "big": 0, "bursts": 0, "walls": 0, "walls_flicker": 0, "snaps": 0, "subs_added": 0, "subs_removed": 0, "liqs": 0}
        self.on_event = on_event              # сканер: алерт в дашборд/Telegram
        self._events: list[dict] = []
        self._cooldown: dict[tuple[str, str], float] = {}
        self.min_wall_life = 2 * snap_every   # стена должна пережить хотя бы два среза, иначе это мигающая котировка
        self.keep = (keep_snap_days, keep_events_days, keep_minutes_days)
        self._last_prune = 0.0
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.db: sqlite3.Connection | None = None
        if exchange == "bybit":
            self.adapter = BybitWS(self, depth)
        elif exchange == "binance_fut":
            self.adapter = BinanceFuturesWS(self, ws_url or BINANCE_FUT_WS, universe=universe, depth_ms=depth_ms)
        else:
            self.adapter = BinanceSpotWS(self, ws_url or BINANCE_WS, universe=universe, depth_ms=depth_ms)
        self.roles: dict[str, str] = getattr(self.adapter, "urls", None) or {"": self.adapter.url}   # соединения на слот: роль → адрес
        self.tape_roles = {r: u for r, u in self.roles.items() if r in ("", "market")}            # ленте нужно только соединение с лентой
        for i, s in enumerate(self._filter(list(dict.fromkeys(symbols)))[:max_symbols]):
            self._add_symbol(s, self.slots[i % n_slots])
        for i, s in enumerate([s for s in self._filter(list(dict.fromkeys(tape or []))) if s not in self.trades][:max_tape]):
            self._add_symbol(s, self.tape_slots[i % len(self.tape_slots)], tape=True)

    def _filter(self, syms: list[str]) -> list[str]:
        return [s for s in syms if self.adapter.supports(s)]

    # ---------- набор монет ----------
    def _add_symbol(self, sym: str, slot: dict, tape: bool = False) -> None:
        """tape=True — только лента (без стакана). Если лента монеты уже идёт, её статистика (обычная минута, перетягивание) остаётся."""
        slot["symbols"].add(sym)
        if not tape:
            self.books[sym] = Book(sym)
            self.walls[sym] = WallTracker(self.wall_usd, self.wall_ratio, depth_frac=self.wall_depth_frac)
            self.first_snap_ts.pop(sym, None)
        if sym not in self.trades:
            own = self._exchange_turnover.get(self.adapter.ex_name(sym)) if hasattr(self.adapter, "ex_name") else None
            if own:
                self.own_turnover[sym] = own
            self.trades[sym] = TradeAgg(sym, self.big_usd, self.burst_usd, self.burst_ratio, turnover_per_min=(own or self.seeds.get(sym, 0.0)) / 1440,
                                        big_mult=self.big_mult, burst_mult=self.burst_mult, camp_floor=self.camp_usd, camp_mult=self.camp_mult,
                                        big_tg=self.big_tg, burst_tg=self.burst_tg, camp_big=self.camp_big,
                                        burst_floor_min=self.burst_floor_min, burst_floor_frac=self.burst_floor_frac,
                                        day_turnover=self._day_turnover(sym))
        if tape:
            self.tape.add(sym)
        else:
            self.symbols.append(sym)

    def _day_turnover(self, sym: str) -> float:
        """Оборот монеты за сутки для планки выноса: наибольший из известных — со своей биржи и с основной биржи сканера.
        Монета, тонкая здесь, но ликвидная на основной бирже, остаётся с общей планкой."""
        return max(self.own_turnover.get(sym) or 0.0, self.seeds.get(sym) or 0.0)

    def refresh_turnover(self) -> None:
        """Суточный оборот с самой биржи → сиды «обычной минуты» (Binance). У Bybit сиды приходят от сканера: его тикеры и так с Bybit."""
        load = getattr(self.adapter, "load_turnover", None)
        if load is None:
            return
        try:
            turn = load()
        except Exception as e:
            self.log(f"! {self.label}: оборот с биржи не получен: {type(e).__name__}: {str(e)[:80]}")
            return
        with self.lock:
            self._exchange_turnover = turn
            for sym, agg in self.trades.items():
                v = turn.get(self.adapter.ex_name(sym))
                if v:
                    self.own_turnover[sym] = v
                    agg.turnover_per_min = v / 1440
                    agg.day_turnover = self._day_turnover(sym)
        self.log(f"{time.strftime('%H:%M:%S')} {self.label}: оборот с биржи по {len(turn)} парам, сиды обновлены у "
                 f"{sum(1 for s_ in self.trades if s_ in self.own_turnover)} из {len(self.trades)} монет (стакан и лента)")

    def _slot_of(self, sym: str) -> dict | None:
        return next((sl for sl in self.slots + self.tape_slots if sym in sl["symbols"]), None)

    def _drop_symbol(self, sym: str, keep_agg: bool = False) -> None:
        """keep_agg — лента монеты остаётся (переход стакан ↔ лента): минуты не дописываем, статистику не теряем."""
        if not keep_agg:
            self._flush_symbol(sym, time.time(), force=True)
        slot = self._slot_of(sym)
        if slot:
            slot["symbols"].discard(sym)
        for d in (self.books, self.walls, self.last_snap):
            d.pop(sym, None)
        if not keep_agg:
            self.trades.pop(sym, None)
            self.liqs.pop(sym, None)
        if sym in self.symbols:
            self.symbols.remove(sym)
        self.tape.discard(sym)
        self.adapter.forget(sym)

    def _send_cmd(self, slot: dict, op: str, sym: str) -> None:
        """Команда подписки в поток asyncio — каждому соединению слота. До подключения не нужна: слот подпишется на свой набор при коннекте."""
        if self.loop is None or not slot.get("queues"):
            return
        for q in slot["queues"].values():
            self.loop.call_soon_threadsafe(q.put_nowait, (op, sym))

    def set_symbols(self, desired: list[str], why: dict[str, str] | None = None, seeds: dict[str, float] | None = None,
                    tape: list[str] | None = None) -> tuple[list[str], list[str]]:
        """Потокобезопасно меняет набор: лишние отписываются (их минуты дописываются в базу), новые подписываются.
        Монеты, которых нет на этой бирже, пропускаются. seeds — оборот/сутки по монетам. tape — монеты только с лентой (без
        стакана); стакан главнее: монета из desired в ленту не дублируется, проснувшаяся переходит из ленты в стакан со своей
        статистикой, уснувшая — обратно; None — набор ленты не трогаем. Возвращает (added, removed) по стакану."""
        desired = self._filter(list(dict.fromkeys(desired)))[: self.max_symbols]
        want = set(desired)
        tape_want = None if tape is None else [s for s in self._filter(list(dict.fromkeys(tape))) if s not in want][: self.max_tape]
        with self.lock:
            if seeds:
                self.seeds.update(seeds)
                for s_, agg in self.trades.items():
                    if s_ in seeds and s_ not in self.own_turnover:   # оборот с самой биржи точнее сидов сканера
                        agg.turnover_per_min = seeds[s_] / 1440
                    if s_ in seeds:
                        agg.day_turnover = self._day_turnover(s_)
            current = set(self.symbols)
            added = [s for s in desired if s not in current]
            removed = [s for s in self.symbols if s not in want]
            for s in removed:
                slot = self._slot_of(s)
                self._drop_symbol(s, keep_agg=tape_want is not None and s in tape_want)   # уснула, но лента остаётся
                if slot:
                    self._send_cmd(slot, "unsubscribe", s)
            for s in added:
                if s in self.tape:                                             # проснулась: из ленты в стакан, статистика с собой
                    tslot = self._slot_of(s)
                    self._drop_symbol(s, keep_agg=True)
                    if tslot:
                        self._send_cmd(tslot, "unsubscribe", s)
                slot = min(self.slots, key=lambda sl: len(sl["symbols"]))
                self._add_symbol(s, slot)
                self._send_cmd(slot, "subscribe", s)
            if tape_want is not None:
                tw = set(tape_want)
                for s in [s for s in self.tape if s not in tw]:
                    slot = self._slot_of(s)
                    self._drop_symbol(s)
                    if slot:
                        self._send_cmd(slot, "unsubscribe", s)
                for s in [s for s in tape_want if s not in self.tape]:
                    slot = min(self.tape_slots, key=lambda sl: len(sl["symbols"]))
                    self._add_symbol(s, slot, tape=True)
                    self._send_cmd(slot, "subscribe", s)
            self.stats["subs_added"] += len(added)
            self.stats["subs_removed"] += len(removed)
            if self.db is not None and (added or removed):
                now = time.time()
                self.db.executemany("INSERT INTO subs(ts, symbol, op, why) VALUES (?,?,?,?)",
                                    [(now, s, "add", (why or {}).get(s, "")) for s in added] + [(now, s, "remove", "") for s in removed])
                self.db.commit()
        return added, removed

    def set_detail(self, symbols) -> None:
        """Монеты под подробной записью стакана (кандидаты в разгон и открытые сделки книги разгона): у них к каждому срезу
        пишется лестница уровней в book_levels. Потокобезопасно; монета без подписки на стакан просто ничего не пишет."""
        with self.lock:
            self.detail = set(symbols)

    def keep_range(self, symbol: str, t0: float, t1: float, why: str = "") -> bool:
        """«Дело» монеты: её минуты ленты, срезы и лестницы стакана с t0 по t1 ретеншн не трогает. Повторный вызов с тем же
        началом продлевает дело. False — база ещё не открыта (коллектор не стартовал)."""
        with self.lock:
            if self.db is None:
                return False
            row = self.db.execute("SELECT t0, t1 FROM keep WHERE symbol=? AND t0<=? AND t1>=? ORDER BY t0 LIMIT 1", (symbol, t1, t0)).fetchone()
            if row:                                                             # пересекается с уже заведённым делом — расширяем его
                self.db.execute("UPDATE keep SET t1=?, why=? WHERE symbol=? AND t0=?", (max(row[1], t1), why, symbol, row[0]))
            else:
                self.db.execute("INSERT OR REPLACE INTO keep(symbol, t0, t1, why) VALUES (?,?,?,?)", (symbol, t0, t1, why))
            self.db.commit()
        return True

    # ---------- жизненный цикл ----------
    def start_thread(self) -> threading.Thread:
        self._thread = threading.Thread(target=self.run_forever, daemon=True, name=f"flow-{self.exchange}")
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()

    def run_forever(self) -> None:
        self.db = LockedDB(sqlite3.connect(str(self.db_path), check_same_thread=False))   # пишут поток коллектора и сканер (set_symbols → _flush_symbol)
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + SCHEMA)
        cols = {c[1] for c in self.db.execute("PRAGMA table_info(walls)")}
        for col in ("buy_usd", "sell_usd"):                 # база со старой схемы
            if col not in cols:
                self.db.execute(f"ALTER TABLE walls ADD COLUMN {col} REAL")
        try:
            asyncio.run(self._main())
        finally:
            self._flush(time.time(), force=True)
            self.db.close()

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        await asyncio.to_thread(self.refresh_turnover)      # сиды с самой биржи до первых сделок
        self._last_turnover = time.time()
        tasks = []
        for n, slot in enumerate(self.slots):
            for role in self.roles:                       # у спота и Bybit одна роль "", у фьючерсов Binance — market и public
                slot["queues"][role] = asyncio.Queue()
                tasks.append(asyncio.create_task(self._connection(slot, n, role)))
        for n, slot in enumerate(self.tape_slots):        # лента без стакана: одно соединение на слот (у фьючерсов Binance — роль market)
            for role in self.tape_roles:
                slot["queues"][role] = asyncio.Queue()
                tasks.append(asyncio.create_task(self._connection(slot, n, role)))
        tasks.append(asyncio.create_task(self._flusher()))
        while not self._stop.is_set():
            await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()

    async def _connection(self, slot: dict, n: int, role: str = "") -> None:
        import websockets
        url, queue = self.roles[role], slot["queues"][role]
        tape = bool(slot.get("tape"))
        tag = f"{self.label}#{n}" + (f"/{role}" if role else "") + ("/лента" if tape else "")
        backoff = 1.0
        while not self._stop.is_set():
            with self.lock:
                syms = sorted(slot["symbols"])
            if not syms:   # пустой слот ждёт, пока ему дадут монеты
                await asyncio.sleep(2)
                continue
            try:
                async with websockets.connect(url, ping_interval=None, max_size=2 ** 23, open_timeout=20) as ws:
                    await self.adapter.subscribe(ws, syms, role, trades_only=tape)
                    self.log(f"{time.strftime('%H:%M:%S')} {tag}: подключён, {len(syms)} монет")
                    backoff = 1.0
                    pinger = asyncio.create_task(self._pinger(ws)) if self.adapter.needs_ping else None
                    # Очередь не сбрасываем: команда могла прийти, пока соединение устанавливалось, то есть уже после того, как
                    # набор слота прочитан (12.11: монеты книги разгона закрепляются на первом тике и терялись именно так).
                    # Команды, уже учтённые в наборе, _commands пропустит сам.
                    cmds = asyncio.create_task(self._commands(ws, queue, role, tape, set(syms)))
                    try:
                        async for raw in ws:
                            await self.adapter.handle(ws, raw)
                            self.stats["last_msg"] = time.time()
                            if self._stop.is_set():
                                break
                    finally:
                        if pinger:
                            pinger.cancel()
                        cmds.cancel()
            except asyncio.CancelledError:
                return
            except Exception as e:
                self.stats["reconnects"] += 1
                self.log(f"! {tag}: {type(e).__name__}: {str(e)[:100]} — переподключаюсь через {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _commands(self, ws, queue: asyncio.Queue, role: str = "", tape: bool = False, subscribed: set | None = None) -> None:
        """Команды подписки этому соединению. subscribed — на что оно уже подписано: повтор подписки и отписка от того, на что
        не подписывались, пропускаются (так безопасно доигрываются команды, пришедшие во время подключения)."""
        subscribed = set() if subscribed is None else subscribed
        while True:
            op, sym = await queue.get()
            if (op == "subscribe") == (sym in subscribed):
                continue
            try:
                if op == "subscribe":
                    await self.adapter.subscribe(ws, [sym], role, trades_only=tape)
                    subscribed.add(sym)
                else:
                    await self.adapter.unsubscribe(ws, [sym], role, trades_only=tape)
                    subscribed.discard(sym)
                if not tape:                              # перестановки ленты по сотням монет в лог не пишем
                    self.log(f"{time.strftime('%H:%M:%S')} {self.label}{'/' + role if role else ''}: {'+' if op == 'subscribe' else '−'}{sym}")
            except Exception:
                return

    async def _pinger(self, ws) -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await self.adapter.ping(ws)
            except Exception:
                return

    async def _flusher(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(5)
            try:
                now = time.time()
                self._flush(now)
                with self.lock:                                               # перетягивание: затухание/конец видны и без сделок
                    for agg in self.trades.values():
                        agg.tick(now)
                        self._events.extend(agg.take_events())
                self._emit_events()
                if now - self._last_turnover > 1800:                          # раз в полчаса обновляем оборот с биржи
                    self._last_turnover = now
                    await asyncio.to_thread(self.refresh_turnover)
                if now - self._last_prune > 3600 and self.db is not None:   # раз в час чистим старое, чтобы диск не кончился
                    self._last_prune = now
                    with self.lock:
                        book_syms = list(self.symbols)
                    n = prune(self.db, now, *self.keep, keep_tape_minutes_days=self.keep_tape_minutes, book_symbols=book_syms)
                    if n:
                        self.log(f"{time.strftime('%H:%M:%S')} {self.label}: удалено {n} старых строк")
            except Exception as e:
                self.log(f"! {self.label} flush: {type(e).__name__}: {str(e)[:100]}")

    # ---------- нормализованные события от адаптера ----------
    def on_trade(self, sym: str, ts: float, side: str, price: float, size: float) -> None:
        with self.lock:
            agg = self.trades.get(sym)
            if agg is None:
                return
            agg.add(ts, side, price, size)
            self.stats["trades"] += 1

    def after_trades(self, sym: str) -> None:
        agg = self.trades.get(sym)
        if agg is None or not agg.events:              # обычная сделка без событий (сотни в секунду): ни блокировки, ни вызовов
            return
        with self.lock:
            agg = self.trades.get(sym)
            if agg is not None:
                self._events.extend(agg.take_events())
        self._emit_events()

    def on_liq(self, sym: str, ts: float, side: str, price: float, size: float) -> None:
        """Ликвидация (side — чья позиция: long | short) → база (на график) и детектор каскада."""
        with self.lock:
            agg = self.trades.get(sym)
            if agg is None:
                return
            lt = self.liqs.get(sym)
            if lt is None:
                lt = self.liqs[sym] = LiqTracker(sym, floor=self.camp_usd, big=self.burst_tg)
            lt.add(ts, side, price, size, agg.typical_minute())
            self.stats["liqs"] += 1
            self._events.extend(lt.take_events())
        self._emit_events()

    def on_book(self, sym: str, kind: str, data: dict, ts: float) -> None:
        with self.lock:
            book = self.books.get(sym)
            if book is None:
                return
            book.apply(kind, data, ts)
            if book.ready and ts - self.last_snap.get(sym, 0) >= self.snap_every:
                self.last_snap[sym] = ts
                self._snapshot(sym, book, ts)
        self._emit_events()

    def _snapshot(self, sym: str, book: Book, ts: float) -> None:
        st = book.stats()
        tracker = self.walls.get(sym)
        if not st or self.db is None or tracker is None:
            return
        first = self.first_snap_ts.setdefault(sym, ts)
        agg = self.trades.get(sym)
        if agg is not None:                                                   # стена — в минутах обычного оборота ЭТОЙ монеты
            tracker.min_usd = max(self.wall_usd, self.wall_minutes * agg.typical_minute())
        closed = tracker.update(book, ts)
        wb = sum(1 for k in tracker.active if k[1] == "bid")
        wa = sum(1 for k in tracker.active if k[1] == "ask")
        self.db.execute("INSERT OR REPLACE INTO book_snap VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (sym, int(ts), st["mid"], st["spread_bps"], st["bid_1pct"], st["ask_1pct"], st["bid_2pct"], st["ask_2pct"],
                         st["imb_1pct"], wb, wa))
        self.stats["snaps"] += 1
        if sym in self.detail:                                                 # подробная запись: лестница уровней рядом со срезом
            lad = book.ladder()
            if lad:
                self.db.execute("INSERT OR REPLACE INTO book_levels VALUES (?,?,?,?,?,?,?,?,?)",
                                (sym, int(ts), lad["mid"], lad["bid"], lad["bid_usd"], lad["ask"], lad["ask_usd"],
                                 pack_levels(lad["bids"]), pack_levels(lad["asks"])))
                self.stats["levels"] = self.stats.get("levels", 0) + 1
        mid = st["mid"]
        for w in tracker.active.values():                                        # новая стена, пережившая два среза, рядом с ценой
            if not w.announced and w.seen >= 2:
                w.announced = True
                dist = abs(w.price / mid - 1)
                if dist <= 0.015 and ts - first >= self.wall_quiet_s:          # стояла до подписки — не новость
                    self._events.append({"kind": "wall_new", "symbol": sym, "ts": ts, "side": w.side, "usd": w.usd_max, "price": w.price,
                                         "dist": dist, "strength": 2 if w.usd_max >= 5 * tracker.min_usd else 1})
        for w in closed:
            if w["life_s"] < self.min_wall_life and w["usd_max"] < 5 * tracker.min_usd:
                self.stats["walls_flicker"] += 1
                continue
            buy, sell = agg.flow_between(w["first_ts"], w["last_ts"]) if agg else (0.0, 0.0)   # что торговали по рынку, пока она стояла
            if w["life_s"] >= 60:
                against = buy if w["side"] == "ask" else sell                    # поток в стену: в аски бьют покупками
                if w["outcome"] == "filled":
                    self._events.append({"kind": "wall_filled", "symbol": sym, "ts": ts, "side": w["side"], "usd": w["usd_max"], "price": w["price"],
                                         "life_s": w["life_s"], "buy": buy, "sell": sell, "strength": 2})
                elif abs(w["price"] / mid - 1) <= 0.005 and against >= 0.5 * w["usd_max"]:
                    self._events.append({"kind": "spoof", "symbol": sym, "ts": ts, "side": w["side"], "usd": w["usd_max"], "price": w["price"],
                                         "life_s": w["life_s"], "buy": buy, "sell": sell, "strength": 2})
                elif abs(w["price"] / mid - 1) <= 0.005:
                    self._events.append({"kind": "wall_pulled", "symbol": sym, "ts": ts, "side": w["side"], "usd": w["usd_max"], "price": w["price"],
                                         "life_s": w["life_s"], "buy": buy, "sell": sell, "strength": 1})
            self.db.execute("INSERT INTO walls(symbol, side, price, usd_max, first_ts, last_ts, life_s, outcome, mid_first, mid_end, seen, buy_usd, sell_usd) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (w["symbol"], w["side"], w["price"], w["usd_max"], w["first_ts"], w["last_ts"], w["life_s"], w["outcome"],
                             w["mid_first"], w["mid_end"], w["seen"], buy, sell))
            self.stats["walls"] += 1
            if w["life_s"] >= 30:
                self.log(f"{time.strftime('%H:%M:%S')} 🧱 {self.label} {sym} {w['side']} {w['price']:g} ${w['usd_max'] / 1e3:.0f}k жила {w['life_s'] / 60:.1f} мин → "
                         f"{'исполнена' if w['outcome'] == 'filled' else 'снята'}; при ней купили ${buy / 1e3:.0f}k, продали ${sell / 1e3:.0f}k")

    def _collect(self, sym: str, agg: TradeAgg, now: float, force: bool) -> tuple[list, list, list]:
        rows = [(sym, m.ts, m.buy_usd, m.sell_usd, m.n, m.big_n, m.max_usd, m.vwap) for m in agg.flush_minutes(now + (60 if force else 0))]
        bigs = [(ts, sym, side, price, usd) for ts, side, price, usd in agg.take_big()]
        return rows, bigs, agg.take_bursts()

    def _write(self, rows: list, bigs: list, bursts: list, liqs: list = ()) -> None:
        if self.db is None:
            return
        if rows:
            self.db.executemany("INSERT OR REPLACE INTO flow_1m VALUES (?,?,?,?,?,?,?,?)", rows)
        if bigs:
            self.db.executemany("INSERT INTO big_trades(ts, symbol, side, price, usd) VALUES (?,?,?,?,?)", bigs)
            self.stats["big"] += len(bigs)
        for b in bursts:
            self.db.execute("INSERT INTO bursts(ts, symbol, side, usd, ratio, price) VALUES (?,?,?,?,?,?)",
                            (b["ts"], b["symbol"], b["side"], b["usd"], b["ratio"], b["price"]))
            self.stats["bursts"] += 1
        if liqs:
            self.db.executemany("INSERT INTO liqs(ts, symbol, side, price, usd) VALUES (?,?,?,?,?)", liqs)
        if rows or bigs or bursts or liqs:
            self.db.commit()

    def _flush_symbol(self, sym: str, now: float, force: bool = False) -> None:
        """Дописать в базу всё по одной монете (перед отпиской). Вызывать под self.lock."""
        agg = self.trades.get(sym)
        if agg is None:
            return
        lt = self.liqs.get(sym)
        self._write(*self._collect(sym, agg, now, force), lt.take_rows() if lt else [])

    def _flush(self, now: float, force: bool = False) -> None:
        rows, bigs, bursts, liqs = [], [], [], []
        with self.lock:
            for sym, agg in self.trades.items():
                r, b, u = self._collect(sym, agg, now, force)
                rows += r
                bigs += b
                bursts += u
            for lt in self.liqs.values():
                liqs += lt.take_rows()
        self._write(rows, bigs, bursts, liqs)

    # ---------- сигналы ----------
    def _emit_events(self) -> None:
        """Сигналы наружу — вне блокировки. Кулдаун на (монета, вид): 5 мин выносам и сделкам, 10 мин стенам."""
        if not self._events:
            return
        events, self._events = self._events, []
        now = time.time()
        for ev in events:
            key = (ev["symbol"], ev["kind"])
            cd = 300 if ev["kind"] in ("burst", "big_trade", "big_cluster", "liq_cascade") else 600
            if now - self._cooldown.get(key, 0) < cd:
                continue
            self._cooldown[key] = now
            ev["exchange"] = self.exchange
            ev["text"] = f"{self.label}: {describe(ev)}"
            if self.db is not None:
                try:
                    self.db.execute("INSERT INTO signals(ts, symbol, kind, strength, price, text, data) VALUES (?,?,?,?,?,?,?)",
                                    (ev["ts"], ev["symbol"], ev["kind"], ev["strength"], ev.get("price"), ev["text"], json.dumps(ev, default=str)))
                    self.db.commit()
                except Exception as e:
                    self.log(f"! {self.label} signal db: {type(e).__name__}: {str(e)[:80]}")
            self.log(f"{time.strftime('%H:%M:%S')} {'🔔' if ev['strength'] >= 2 else '·'} {ev['symbol']} {ev['text']}")
            if self.on_event:
                try:
                    self.on_event(ev)
                except Exception as e:
                    self.log(f"! {self.label} on_event: {type(e).__name__}: {str(e)[:80]}")

    # ---------- состояние для дашборда/CLI ----------
    def status(self) -> dict:
        now = time.time()
        with self.lock:
            books = sum(1 for b in self.books.values() if b.ready)
            walls = sum(len(w.active) for w in self.walls.values())
            n, tape_n = len(self.symbols), len(self.tape)
            camps = [{"symbol": s_, "exchange": self.exchange, **c} for s_, a in self.trades.items() if (c := a.campaign_state(now))]
        return {**self.stats, "exchange": self.exchange, "label": self.label, "symbols": n, "tape": tape_n, "books_ready": books, "walls_active": walls,
                "campaigns": camps, "uptime_min": (now - self.stats["started"]) / 60}

    def campaign(self, symbol: str) -> dict | None:
        with self.lock:
            a = self.trades.get(symbol)
            return a.campaign_state(time.time()) if a else None


def describe(ev: dict) -> str:
    """Человеческий текст сигнала (по-русски, коротко)."""
    k, usd = ev["kind"], ev.get("usd", 0.0)
    side_mkt = "покупками" if ev.get("side") == "Buy" else "продажами"
    side_book = "на асках (продавец)" if ev.get("side") == "ask" else "на бидах (покупатель)"
    if k == "burst":
        return f"вынос {side_mkt} ${usd / 1e3:.0f}k за 10 с, ×{ev.get('ratio', 0):.0f} к обычному, по {ev.get('price', 0):g}"
    if k == "big_trade":
        return f"одна сделка по рынку ${usd / 1e3:.0f}k ({'покупка' if ev.get('side') == 'Buy' else 'продажа'}) по {ev.get('price', 0):g}"
    if k == "big_cluster":
        return f"серия из {ev.get('n')} крупных {'покупок' if ev.get('side') == 'Buy' else 'продаж'} по рынку, вместе ${usd / 1e3:.0f}k за 5 мин"
    if k == "wall_new":
        return f"стена ${usd / 1e3:.0f}k {side_book} на {ev.get('price', 0):g}, {ev.get('dist', 0) * 100:.1f}% от цены"
    if k == "wall_filled":
        return (f"стену ${usd / 1e3:.0f}k {side_book} на {ev.get('price', 0):g} съели за {ev.get('life_s', 0) / 60:.0f} мин; "
                f"при ней купили ${ev.get('buy', 0) / 1e3:.0f}k, продали ${ev.get('sell', 0) / 1e3:.0f}k")
    if k == "spoof":
        return (f"похоже на спуф: стену ${usd / 1e3:.0f}k {side_book} на {ev.get('price', 0):g} сняли у самой цены, а пока она стояла, "
                f"{'покупали' if ev.get('side') == 'ask' else 'продавали'} по рынку на ${(ev.get('buy') if ev.get('side') == 'ask' else ev.get('sell', 0)) / 1e3:.0f}k")
    if k == "wall_pulled":
        return f"стену ${usd / 1e3:.0f}k {side_book} на {ev.get('price', 0):g} сняли, когда цена подошла ({ev.get('life_s', 0) / 60:.0f} мин жила)"
    up = "вверх" if ev.get("side") == "Buy" else "вниз"
    wave = f", волна {ev.get('wave')}" if ev.get("wave", 1) > 1 else ""
    if k == "liq_cascade":
        return (f"каскад ликвидаций {'лонгов' if ev.get('side') == 'long' else 'шортов'}: ${usd / 1e3:.0f}k за минуту "
                f"(×{ev.get('ratio', 0):.0f} к обычной минуте, {ev.get('n', 0)} шт.), цена {ev.get('price', 0):g}")
    if k == "campaign_start":
        return (f"перетягивают {up}: ${usd / 1e3:.0f}k по рынку за минуту (×{ev.get('ratio', 0):.0f} к обычной минуте), "
                f"цена {ev.get('change', 0) * 100:+.1f}% с {ev.get('start_price', 0):g}{wave}")
    if k == "campaign_big":
        return (f"крупное перетягивание {up}: уже ${usd / 1e3:.0f}k по рынку за {ev.get('duration_s', 0) / 60:.0f} мин "
                f"(×{ev.get('ratio', 0):.0f} к обычной минуте), темп за 30 с ${ev.get('rate', 0) / 1e3:.0f}k, "
                f"цена {ev.get('change', 0) * 100:+.1f}% с {ev.get('start_price', 0):g}{wave}")
    if k == "campaign_fading":
        return (f"похоже, деньги кончаются: за 30 с ${ev.get('rate', 0) / 1e3:.0f}k против пика ${ev.get('peak', 0) / 1e3:.0f}k; "
                f"всего перетянул {up} ${usd / 1e3:.0f}k за {ev.get('duration_s', 0) / 60:.0f} мин, цена {ev.get('change', 0) * 100:+.1f}%{wave}")
    if k == "campaign_end":
        return (f"перетягивание {up} закончилось: ${usd / 1e3:.0f}k за {ev.get('duration_s', 0) / 60:.0f} мин, "
                f"цена {ev.get('change', 0) * 100:+.1f}% (сейчас {ev.get('price', 0):g}){wave}")
    return k


def prune(db: sqlite3.Connection, now: float, keep_snap_days: int, keep_events_days: int, keep_minutes_days: int,
          keep_tape_minutes_days: int | None = None, book_symbols: list[str] | None = None) -> int:
    """Ретеншн: срезы стакана — keep_snap_days, события — keep_events_days, минутные агрегаты — keep_minutes_days; у монет без
    стакана (все, кроме book_symbols) минуты живут keep_tape_minutes_days — их сотни, год минут по всем на диск не влезет."""
    n = 0
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # «дела» (keep): строки монеты внутри её окна не удаляются, пока живо само дело — год, как минуты ленты
    kept = (lambda t: f" AND NOT EXISTS (SELECT 1 FROM keep k WHERE k.symbol = {t}.symbol AND {t}.ts BETWEEN k.t0 AND k.t1)") \
        if "keep" in tables else (lambda t: "")
    if "keep" in tables:
        n += db.execute("DELETE FROM keep WHERE t1 < ?", (now - keep_minutes_days * 86400,)).rowcount
    for table, col, days in (("book_snap", "ts", keep_snap_days), ("book_levels", "ts", keep_snap_days), ("walls", "first_ts", keep_events_days),
                             ("bursts", "ts", keep_events_days),
                             ("big_trades", "ts", keep_events_days), ("flow_1m", "ts", keep_minutes_days), ("subs", "ts", keep_events_days),
                             ("signals", "ts", keep_events_days), ("liqs", "ts", keep_events_days)):
        if table not in tables:
            continue
        n += db.execute(f"DELETE FROM {table} WHERE {col} < ?" + (kept(table) if table in KEEP_TABLES else ""), (now - days * 86400,)).rowcount
    if keep_tape_minutes_days is not None and book_symbols is not None:
        marks = ",".join("?" * len(book_symbols))
        n += db.execute("DELETE FROM flow_1m WHERE ts < ?" + (f" AND symbol NOT IN ({marks})" if book_symbols else "") + kept("flow_1m"),
                        (now - keep_tape_minutes_days * 86400, *book_symbols)).rowcount
    db.commit()
    return n


def flow_recent(db_path: Path | str, hours: float = 1.0) -> dict:
    """Свежие события для вкладки «Лента»: выносы, крупные сделки, стены, дельта по монетам за час, смены подписок."""
    p = Path(db_path)
    if not p.exists():
        return {}
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    now = time.time()
    since = now - hours * 3600
    out = {
        "bursts": [dict(ts=r[0], symbol=r[1], side=r[2], usd=r[3], ratio=r[4], price=r[5])
                   for r in db.execute("SELECT ts, symbol, side, usd, ratio, price FROM bursts ORDER BY ts DESC LIMIT 40")],
        "big_trades": [dict(ts=r[0], symbol=r[1], side=r[2], price=r[3], usd=r[4])
                       for r in db.execute("SELECT ts, symbol, side, price, usd FROM big_trades ORDER BY ts DESC LIMIT 60")],
        "walls": [dict(symbol=r[0], side=r[1], price=r[2], usd=r[3], first_ts=r[4], life_s=r[5], outcome=r[6], buy_usd=r[7], sell_usd=r[8])
                  for r in db.execute("SELECT symbol, side, price, usd_max, first_ts, life_s, outcome, buy_usd, sell_usd FROM walls WHERE life_s >= 60 "
                                      "ORDER BY first_ts DESC LIMIT 40")],
        "delta": [dict(symbol=r[0], buy=r[1], sell=r[2], n=r[3], big=r[4])
                  for r in db.execute("SELECT symbol, SUM(buy_usd), SUM(sell_usd), SUM(n), SUM(big_n) FROM flow_1m WHERE ts >= ? "
                                      "GROUP BY symbol ORDER BY ABS(SUM(buy_usd) - SUM(sell_usd)) DESC", (since,))],
    }
    try:
        out["subs"] = [dict(ts=r[0], symbol=r[1], op=r[2], why=r[3])
                       for r in db.execute("SELECT ts, symbol, op, why FROM subs ORDER BY ts DESC LIMIT 30")]
        out["signals"] = [dict(ts=r[0], symbol=r[1], kind=r[2], strength=r[3], price=r[4], text=r[5])
                          for r in db.execute("SELECT ts, symbol, kind, strength, price, text FROM signals ORDER BY ts DESC LIMIT 60")]
        out["liqs"] = [dict(ts=r[0], symbol=r[1], side=r[2], price=r[3], usd=r[4])
                       for r in db.execute("SELECT ts, symbol, side, price, usd FROM liqs ORDER BY ts DESC LIMIT 40")]
    except sqlite3.OperationalError:   # база со старой схемы
        out.setdefault("subs", [])
        out.setdefault("signals", [])
        out.setdefault("liqs", [])
    db.close()
    return out


def flow_events_since(db_path: Path | str, symbol: str, since: float, limit: int = 50) -> dict:
    """События ленты по монете после момента since — для живого графика (раз в пару секунд)."""
    p = Path(db_path)
    if not p.exists():
        return {}
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    out: dict[str, list] = {}
    queries = {
        "big_trades": ("SELECT ts, side, price, usd FROM big_trades WHERE symbol=? AND ts>? ORDER BY ts LIMIT ?", ("ts", "side", "price", "usd")),
        "bursts": ("SELECT ts, side, usd, ratio, price FROM bursts WHERE symbol=? AND ts>? ORDER BY ts LIMIT ?", ("ts", "side", "usd", "ratio", "price")),
        "signals": ("SELECT ts, kind, strength, price, text FROM signals WHERE symbol=? AND ts>? ORDER BY ts LIMIT ?", ("ts", "kind", "strength", "price", "text")),
        "liqs": ("SELECT ts, side, price, usd FROM liqs WHERE symbol=? AND ts>? ORDER BY ts LIMIT ?", ("ts", "side", "price", "usd")),
    }
    for key, (q, cols) in queries.items():
        try:
            out[key] = [dict(zip(cols, r)) for r in db.execute(q, (symbol, since, limit))]
        except sqlite3.OperationalError:
            out[key] = []
    db.close()
    return out


CHART_BURSTS = 400   # столько самых крупных выносов монеты отдаём графику с одной биржи


def flow_for_chart(db_path: Path | str, symbol: str, since: float) -> dict:
    """События ленты/стакана по одной монете для наложения на график."""
    p = Path(db_path)
    if not p.exists():
        return {}
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    out = {
        "big_trades": [dict(ts=r[0], side=r[1], price=r[2], usd=r[3])
                       for r in db.execute("SELECT ts, side, price, usd FROM big_trades WHERE symbol=? AND ts>=? ORDER BY ts DESC LIMIT 80", (symbol, since))],
        "bursts": [dict(ts=r[0], side=r[1], usd=r[2], ratio=r[3], price=r[4])
                   for r in db.execute("SELECT ts, side, usd, ratio, price FROM bursts WHERE symbol=? AND ts>=? ORDER BY usd DESC LIMIT ?",
                                       (symbol, since, CHART_BURSTS))],   # самые крупные за весь график: что из них рисовать, решает страница
        "walls": [dict(side=r[0], price=r[1], usd=r[2], first_ts=r[3], last_ts=r[4], life_s=r[5], outcome=r[6], buy_usd=r[7], sell_usd=r[8])
                  for r in db.execute("SELECT side, price, usd_max, first_ts, last_ts, life_s, outcome, buy_usd, sell_usd FROM walls "
                                      "WHERE symbol=? AND last_ts>=? AND life_s>=60 ORDER BY usd_max DESC LIMIT 30", (symbol, since))],
        "delta": [dict(ts=r[0], buy=r[1], sell=r[2]) for r in db.execute("SELECT ts, buy_usd, sell_usd FROM flow_1m WHERE symbol=? AND ts>=? ORDER BY ts", (symbol, since))],
    }
    try:
        out["signals"] = [dict(ts=r[0], kind=r[1], strength=r[2], price=r[3], text=r[4])
                          for r in db.execute("SELECT ts, kind, strength, price, text FROM signals WHERE symbol=? AND ts>=? ORDER BY ts DESC LIMIT 40", (symbol, since))]
    except sqlite3.OperationalError:
        out["signals"] = []
    try:
        out["liqs"] = [dict(ts=r[0], side=r[1], price=r[2], usd=r[3])
                       for r in db.execute("SELECT ts, side, price, usd FROM liqs WHERE symbol=? AND ts>=? ORDER BY ts DESC LIMIT 80", (symbol, since))]
    except sqlite3.OperationalError:
        out["liqs"] = []
    db.close()
    return out


def flow_status(db_path: Path | str) -> dict:
    """Сводка по базе ленты (отдельным коннектом, можно из другого процесса)."""
    p = Path(db_path)
    if not p.exists():
        return {}
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    out = {}
    for t in ("flow_1m", "big_trades", "bursts", "book_snap", "walls"):
        col = "ts" if t != "walls" else "first_ts"
        r = db.execute(f"SELECT COUNT(*), MIN({col}), MAX({col}), COUNT(DISTINCT symbol) FROM {t}").fetchone()
        out[t] = {"rows": r[0], "first": r[1], "last": r[2], "symbols": r[3]}
    out["_size_mb"] = round(p.stat().st_size / 1e6, 1)
    db.close()
    return out
