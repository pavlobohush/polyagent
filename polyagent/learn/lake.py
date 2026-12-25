"""Озеро свечей: история по каждой монете в одной SQLite (data/learn/klines.db), докачка без дыр.

Источник — любой клиент с klines_range / open_interest_range / account_ratio_range / funding_history: Bybit (`market.bybit`)
или Binance Futures (`market.binance`, своё озеро klines_binance.db). Клиент может объявить EXTRA_AUX — доп. ряды
(у Binance: доля тейкерских покупок и лонги топ-трейдеров), они качаются через extra_aux_range.

Таблица k: (symbol, iv, ts) → o h l c v t. Только закрытые свечи. Докачка идёт от последней сохранённой свечи,
поэтому обрыв на середине ничего не портит — следующий запуск продолжит.
"""
import concurrent.futures as cf
import sqlite3
import threading
import time
from pathlib import Path

from ..market.bybit import Bar

STEP = {"1": 60, "5": 300, "15": 900, "60": 3600, "240": 14400, "D": 86400}
SCHEMA = """
CREATE TABLE IF NOT EXISTS k (symbol TEXT NOT NULL, iv TEXT NOT NULL, ts INTEGER NOT NULL,
  o REAL, h REAL, l REAL, c REAL, v REAL, t REAL, PRIMARY KEY (symbol, iv, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sync_log (ts REAL, symbol TEXT, iv TEXT, added INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS aux (symbol TEXT NOT NULL, kind TEXT NOT NULL, ts INTEGER NOT NULL, value REAL,
  PRIMARY KEY (symbol, kind, ts)) WITHOUT ROWID;   -- kind: oi (контракты, 1ч), lsr (доля счетов в лонге, 1ч), funding (ставка),
                                                    -- taker (доля тейкерских покупок, 1ч, Binance), toplsr (доля лонгов топ-трейдеров по позициям, 1ч, Binance)
"""
AUX_DAYS_STEP = {"oi": 3600, "lsr": 3600, "funding": 8 * 3600, "taker": 3600, "toplsr": 3600}


class KlineLake:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + SCHEMA)
        self.wlock = threading.Lock()   # одно соединение на потоки докачки: без замка sqlite падает с «bad parameter or other API misuse»

    # ---------- запись ----------
    def upsert(self, symbol: str, iv: str, bars: list[Bar]) -> int:
        """Кладёт свечи (повторы перезаписываются). Возвращает, сколько строк затронуто."""
        if not bars:
            return 0
        rows = [(symbol, iv, int(b.ts), b.o, b.h, b.l, b.c, b.v, b.turnover) for b in bars]
        with self.wlock:
            cur = self.db.executemany("INSERT OR REPLACE INTO k(symbol, iv, ts, o, h, l, c, v, t) VALUES (?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()
        return cur.rowcount

    # ---------- чтение ----------
    def last_ts(self, symbol: str, iv: str) -> int | None:
        with self.wlock:
            r = self.db.execute("SELECT MAX(ts) FROM k WHERE symbol=? AND iv=?", (symbol, iv)).fetchone()
        return int(r[0]) if r and r[0] is not None else None

    def load(self, symbol: str, iv: str, start: float | None = None, end: float | None = None) -> list[Bar]:
        q = "SELECT ts, o, h, l, c, v, t FROM k WHERE symbol=? AND iv=?"
        args: list = [symbol, iv]
        if start is not None:
            q += " AND ts>=?"
            args.append(int(start))
        if end is not None:
            q += " AND ts<?"
            args.append(int(end))
        return [Bar(*r) for r in self.db.execute(q + " ORDER BY ts", args)]

    def symbols(self, iv: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT symbol FROM k WHERE iv=? ORDER BY symbol", (iv,))]

    def coverage(self) -> list[dict]:
        """По каждому (symbol, iv): сколько свечей, от и до."""
        return [{"symbol": r[0], "iv": r[1], "n": r[2], "first": r[3], "last": r[4]}
                for r in self.db.execute("SELECT symbol, iv, COUNT(*), MIN(ts), MAX(ts) FROM k GROUP BY symbol, iv ORDER BY iv, symbol")]

    def status(self) -> dict:
        out = {}
        for r in self.db.execute("SELECT iv, COUNT(DISTINCT symbol), COUNT(*), MIN(ts), MAX(ts) FROM k GROUP BY iv"):
            out[r[0]] = {"symbols": r[1], "bars": r[2], "first": r[3], "last": r[4]}
        for r in self.db.execute("SELECT kind, COUNT(DISTINCT symbol), COUNT(*), MIN(ts), MAX(ts) FROM aux GROUP BY kind"):
            out["aux:" + r[0]] = {"symbols": r[1], "bars": r[2], "first": r[3], "last": r[4]}
        out["_size_mb"] = round(self.path.stat().st_size / 1e6, 1) if self.path.exists() else 0.0
        return out

    # ---------- OI, доля лонгов, фандинг ----------
    def aux_last(self, symbol: str, kind: str) -> int | None:
        with self.wlock:
            r = self.db.execute("SELECT MAX(ts) FROM aux WHERE symbol=? AND kind=?", (symbol, kind)).fetchone()
        return int(r[0]) if r and r[0] is not None else None

    def aux(self, symbol: str, kind: str, start: float | None = None, end: float | None = None) -> dict[int, float]:
        q, args = "SELECT ts, value FROM aux WHERE symbol=? AND kind=?", [symbol, kind]
        if start is not None:
            q += " AND ts>=?"; args.append(int(start))
        if end is not None:
            q += " AND ts<?"; args.append(int(end))
        return {int(ts): v for ts, v in self.db.execute(q + " ORDER BY ts", args)}

    def sync_aux_symbol(self, api, symbol: str, days: int, now: float | None = None) -> int:
        """Докачивает OI 1ч, долю лонгов 1ч и фандинг с последней точки (или за days назад). Возвращает число новых."""
        now = now or time.time()
        added = 0
        sources = [("oi", lambda s, e: api.open_interest_range(symbol, s, e)),
                   ("lsr", lambda s, e: api.account_ratio_range(symbol, s, e)),
                   ("funding", lambda s, e: api.funding_history(symbol, s, e))]
        for kind in getattr(api, "EXTRA_AUX", ()):      # доп. ряды биржи (Binance: тейкерские покупки, лонги топ-трейдеров)
            sources.append((kind, lambda s, e, k=kind: api.extra_aux_range(symbol, k, s, e)))
        for kind, fetch in sources:
            step = AUX_DAYS_STEP.get(kind, 3600)
            last = self.aux_last(symbol, kind)
            start = now - days * 86400
            if last is not None:
                start = max(start, last + 1)
            if start >= now - step:
                continue
            data = fetch(start, now)
            rows = [(symbol, kind, int(ts), float(v)) for ts, v in data.items() if ts <= now]
            if rows:
                with self.wlock:
                    self.db.executemany("INSERT OR REPLACE INTO aux(symbol, kind, ts, value) VALUES (?,?,?,?)", rows)
                    self.db.commit()
                added += len(rows)
        return added

    def sync_aux(self, api, symbols: list[str], days: int, rps: float = 5.0, log=print, stop=None, workers: int = 1) -> dict:
        total = {"points": 0, "symbols": 0, "errors": 0}
        t0 = time.time()
        lock = threading.Lock()
        local = threading.local()

        def one(sym: str) -> None:
            if stop is not None and stop.is_set():
                return
            try:
                n = _retry(lambda: self.sync_aux_symbol(_thread_api(local, api, workers), sym, days), log, f"{sym} aux")
                with lock:
                    total["points"] += n
                    total["symbols"] += 1
            except Exception as e:
                with lock:
                    total["errors"] += 1
                log(f"! {sym} aux: {type(e).__name__}: {str(e)[:100]}")
            with lock:
                done = total["symbols"] + total["errors"]
            if done % 25 == 0 or done == len(symbols):
                log(f"{time.strftime('%H:%M:%S')} sync OI/LS/фандинг: {done}/{len(symbols)} монет, +{total['points']} точек, {time.time() - t0:.0f}s")
            time.sleep(3 / rps)   # три запроса на монету

        _run(one, symbols, workers)
        return total

    # ---------- докачка ----------
    def sync_symbol(self, api, symbol: str, iv: str, days: int, now: float | None = None) -> int:
        """Докачивает закрытые свечи с последней сохранённой (или за `days` назад). Возвращает число новых."""
        now = now or time.time()
        step = STEP[iv]
        last = self.last_ts(symbol, iv)
        start = now - days * 86400
        if last is not None:
            start = max(start, last + step)
        if start >= now - step:          # всё свежее уже есть
            return 0
        bars = api.klines_range(symbol, iv, start, now)
        closed = sorted((b for b in bars if b.ts + step <= now), key=lambda b: b.ts)   # свеча, в которую попал start, тоже нужна
        n = self.upsert(symbol, iv, closed)
        with self.wlock:
            self.db.execute("INSERT INTO sync_log(ts, symbol, iv, added, note) VALUES (?,?,?,?,?)", (now, symbol, iv, n, None))
            self.db.commit()
        return n

    def sync(self, api, plan: list[tuple[list[str], str, int]], rps: float = 5.0, log=print, stop=None, workers: int = 1) -> dict:
        """plan: [(symbols, iv, days), ...]. workers > 1 — монеты качаются параллельно (узкое место — сетевые запросы,
        не процессор); при ошибке лимита Bybit запрос повторяется с паузой."""
        total = {"bars": 0, "symbols": 0, "errors": 0}
        lock = threading.Lock()
        local = threading.local()
        for symbols, iv, days in plan:
            t0 = time.time()
            done = {"n": 0, "added": 0}

            def one(sym: str, iv=iv, days=days) -> None:
                if stop is not None and stop.is_set():
                    return
                try:
                    n = _retry(lambda: self.sync_symbol(_thread_api(local, api, workers), sym, iv, days), log, f"{sym} {iv}")
                    with lock:
                        done["added"] += n
                        total["bars"] += n
                        total["symbols"] += 1
                except Exception as e:   # одна монета не должна валить всё
                    with lock:
                        total["errors"] += 1
                    with self.wlock:
                        self.db.execute("INSERT INTO sync_log(ts, symbol, iv, added, note) VALUES (?,?,?,?,?)",
                                        (time.time(), sym, iv, 0, f"{type(e).__name__}: {str(e)[:120]}"))
                        self.db.commit()
                    log(f"! {sym} {iv}: {type(e).__name__}: {str(e)[:100]}")
                with lock:
                    done["n"] += 1
                    i = done["n"]
                if i % 25 == 0 or i == len(symbols):
                    log(f"{time.strftime('%H:%M:%S')} sync {iv}: {i}/{len(symbols)} монет, +{done['added']} свечей, {time.time() - t0:.0f}s")
                time.sleep(1 / rps)

            _run(one, symbols, workers)
            if stop is not None and stop.is_set():
                return total
        return total


def _thread_api(local, api, workers: int):
    """Свой клиент биржи на поток: requests.Session потокобезопасным не считается."""
    if workers <= 1:
        return api
    if getattr(local, "api", None) is None:
        local.api = type(api)()
    return local.api


def _run(fn, items, workers: int) -> None:
    if workers <= 1:
        for it in items:
            fn(it)
        return
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(fn, items))


def _retry(call, log, what: str, attempts: int = 4):
    """Повтор при лимите биржи (Bybit retCode 10006, HTTP 429/418 у Binance) или сетевом сбое, пауза 2, 4, 8 с."""
    for k in range(attempts):
        try:
            return call()
        except Exception as e:
            msg = str(e)
            transient = any(t in msg for t in ("10006", "429", "Too Many", "timed out", "timeout", "Connection", "502", "503"))
            if not transient or k == attempts - 1:
                raise
            wait = 2 ** (k + 1)
            log(f"  {what}: {msg[:60]} — повтор через {wait}s")
            time.sleep(wait)
