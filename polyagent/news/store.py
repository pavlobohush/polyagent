"""SQLite-хранилище: новости, разборы Claude, состояние источников."""
import json
import sqlite3
import statistics
import time
from pathlib import Path

from .fetch import NewsItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, source TEXT, tier INTEGER, title TEXT, summary TEXT, url TEXT,
  published REAL, first_seen REAL, fresh INTEGER DEFAULT 0, title_key TEXT, dup_of TEXT,
  score INTEGER DEFAULT 0, topics TEXT DEFAULT '', analyzed INTEGER DEFAULT 0, analyze_err INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_items_seen ON items(first_seen);
CREATE INDEX IF NOT EXISTS idx_items_tkey ON items(title_key);
CREATE TABLE IF NOT EXISTS analyses (
  item_id TEXT PRIMARY KEY, created REAL, model TEXT, latency_ms INTEGER,
  in_tokens INTEGER, out_tokens INTEGER, cache_read INTEGER, json TEXT
);
CREATE TABLE IF NOT EXISTS feeds (
  source TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, last_fetch REAL, last_ok REAL,
  last_status INTEGER, last_error TEXT, err_count INTEGER DEFAULT 0, fetches INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, created REAL, fresh INTEGER, kind TEXT, entity TEXT,
  detail TEXT, direction TEXT, asset TEXT, strength INTEGER, market_hint TEXT, data TEXT, alerted INTEGER DEFAULT 0,
  UNIQUE(item_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created);
"""


class Store:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    # ---- источники ----
    def feed_state(self, source: str) -> dict:
        row = self.conn.execute("SELECT * FROM feeds WHERE source=?", (source,)).fetchone()
        return dict(row) if row else {}

    def update_feed(self, source: str, meta: dict) -> int:
        """Обновляет состояние источника. Возвращает число ошибок подряд (0 — всё хорошо)."""
        now = time.time()
        err = meta.get("error")
        st = self.feed_state(source)
        err_count = (st.get("err_count") or 0) + 1 if err else 0
        self.conn.execute(
            """INSERT OR REPLACE INTO feeds(source, etag, last_modified, last_fetch, last_ok, last_status,
               last_error, err_count, fetches) VALUES (?,?,?,?,?,?,?,?,?)""",
            (source,
             meta.get("etag") if meta.get("status") == 200 else st.get("etag"),
             meta.get("last_modified") if meta.get("status") == 200 else st.get("last_modified"),
             now, st.get("last_ok") if err else now, meta.get("status"), err,
             err_count, (st.get("fetches") or 0) + 1))
        self.conn.commit()
        return err_count

    # ---- новости ----
    def add_items(self, items: list[NewsItem]) -> list[NewsItem]:
        """Вставляет записи, возвращает те, которых раньше не было."""
        new = []
        for it in items:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO items(id, source, tier, title, summary, url, published, first_seen, fresh)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (it.id, it.source, it.tier, it.title, it.summary, it.url, it.published, it.first_seen, int(it.fresh)))
            if cur.rowcount:
                new.append(it)
        self.conn.commit()
        return new

    def mark(self, item_id: str, **fields) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE items SET {sets} WHERE id=?", (*fields.values(), item_id))
        self.conn.commit()

    def find_dup(self, tkey: str, exclude_id: str, within: float = 48 * 3600) -> str | None:
        row = self.conn.execute(
            "SELECT id FROM items WHERE title_key=? AND id!=? AND first_seen>? ORDER BY first_seen LIMIT 1",
            (tkey, exclude_id, time.time() - within)).fetchone()
        return row["id"] if row else None

    def recent_related(self, item_id: str, topics: list[str], hours: float = 6.0, limit: int = 6) -> list[dict]:
        """Последние заголовки по тем же темам за hours часов — контекст для разбора: новость это или пересказ, и куда идёт
        история (08.11: ультиматум Ирана 22:06 → Трамп «удары маловероятны» 22:28 → Рубио «переговоры непродуктивны» 22:45 → пролив).
        Служебные темы (urgent, noise, polymarket, stocks) общими не считаются; лента новых рынков Polymarket и дубли не берутся."""
        keys = [t for t in topics if t not in ("urgent", "noise", "polymarket", "stocks") and not t.startswith("event:")]
        if not keys:
            return []
        cond = " OR ".join("(',' || topics || ',') LIKE ?" for _ in keys)
        args = [f"%,{k},%" for k in keys] + [item_id, time.time() - hours * 3600, limit]
        rows = self.conn.execute(
            f"SELECT first_seen, source, title FROM items WHERE ({cond}) AND id!=? AND first_seen>? AND dup_of IS NULL "
            "AND source!='polymarket_new' ORDER BY first_seen DESC LIMIT ?", args).fetchall()
        return [dict(r) for r in rows]

    def bump_err(self, item_id: str) -> None:
        self.conn.execute("UPDATE items SET analyze_err=analyze_err+1 WHERE id=?", (item_id,))
        self.conn.commit()

    # ---- разборы ----
    def save_analysis(self, item_id: str, model: str, latency_ms: int, usage: dict, data: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO analyses VALUES (?,?,?,?,?,?,?,?)",
            (item_id, time.time(), model, latency_ms, usage.get("in", 0), usage.get("out", 0),
             usage.get("cache_read", 0), json.dumps(data, ensure_ascii=False)))
        self.conn.execute("UPDATE items SET analyzed=1 WHERE id=?", (item_id,))
        self.conn.commit()

    def recent_analyses(self, n: int = 20, min_importance: int = 1, source: str | None = None) -> list[dict]:
        q = """SELECT i.*, a.json AS analysis, a.latency_ms, a.model, a.created
               FROM analyses a JOIN items i ON i.id = a.item_id"""
        args: list = []
        if source:
            q += " WHERE i.source=?"
            args.append(source)
        q += " ORDER BY a.created DESC LIMIT ?"
        args.append(n * 5)
        out = []
        for row in self.conn.execute(q, args):
            d = dict(row)
            d["analysis"] = json.loads(d["analysis"])
            if d["analysis"].get("importance", 0) >= min_importance:
                out.append(d)
            if len(out) >= n:
                break
        return out

    def recent_items(self, n: int = 50, source: str | None = None) -> list[dict]:
        q = "SELECT * FROM items" + (" WHERE source=?" if source else "") + " ORDER BY first_seen DESC LIMIT ?"
        args = ([source] if source else []) + [n]
        return [dict(r) for r in self.conn.execute(q, args)]

    # ---- события (быстрый слой) ----
    def save_event(self, item: NewsItem, ev, alerted: bool = False) -> bool:
        """Сохраняет событие. False, если такое (item, kind) уже было."""
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO events(item_id, created, fresh, kind, entity, detail, direction, asset, strength,
               market_hint, data, alerted) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item.id, time.time(), int(item.fresh), ev.kind, ev.entity, ev.detail, ev.direction, ev.asset,
             ev.strength, ev.market_hint, json.dumps(ev.data, ensure_ascii=False), int(alerted)))
        self.conn.commit()
        return bool(cur.rowcount)

    def event_seen(self, ev, within: float = 6 * 3600) -> bool:
        """Было ли уже такое событие (тот же kind и тикер/сущность) недавно — чтобы не слать повторы из других лент."""
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE kind=? AND lower(substr(coalesce(nullif(asset,''), entity),1,14))=? AND created>? LIMIT 1",
            (ev.kind, (ev.asset or ev.entity).lower()[:14], time.time() - within)).fetchone()
        return row is not None

    def recent_events(self, n: int = 30, min_strength: int = 1) -> list[dict]:
        q = """SELECT e.*, i.source, i.title, i.url, i.published FROM events e JOIN items i ON i.id = e.item_id
               WHERE e.strength >= ? ORDER BY e.created DESC LIMIT ?"""
        return [dict(r) for r in self.conn.execute(q, (min_strength, n))]

    def all_items(self) -> list[NewsItem]:
        """Все новости из базы — для прогона шаблонов по истории."""
        return [NewsItem(r["id"], r["source"], r["tier"], r["title"], r["summary"], r["url"], r["published"],
                         r["first_seen"], bool(r["fresh"]))
                for r in self.conn.execute("SELECT * FROM items ORDER BY first_seen")]

    # ---- статистика ----
    def stats(self) -> list[dict]:
        """По источникам: сколько новостей, сколько свежих, задержка (first_seen − published), ошибки."""
        rows = {r["source"]: dict(r) for r in self.conn.execute(
            """SELECT source, tier, COUNT(*) AS n, SUM(fresh) AS fresh, SUM(analyzed=1) AS analyzed,
                      SUM(dup_of IS NOT NULL) AS dups FROM items GROUP BY source""")}
        lags: dict[str, list[float]] = {}
        for r in self.conn.execute(
                "SELECT source, first_seen-published AS lag FROM items WHERE fresh=1 AND published IS NOT NULL"):
            lags.setdefault(r["source"], []).append(max(r["lag"], 0))
        for src, vals in lags.items():
            rows[src]["lag_med_min"] = statistics.median(vals) / 60
            rows[src]["lag_n"] = len(vals)
        for r in self.conn.execute("SELECT * FROM feeds"):
            rows.setdefault(r["source"], {"source": r["source"], "n": 0}).update(
                fetches=r["fetches"], err_count=r["err_count"], last_error=r["last_error"],
                last_status=r["last_status"])
        return sorted(rows.values(), key=lambda d: (d.get("tier") or 9, d["source"]))

    def totals(self) -> dict:
        row = self.conn.execute(
            """SELECT COUNT(*) n, SUM(fresh) fresh, SUM(analyzed=1) analyzed,
                      (SELECT SUM(in_tokens) FROM analyses) tin, (SELECT SUM(out_tokens) FROM analyses) tout,
                      (SELECT SUM(cache_read) FROM analyses) tcache,
                      (SELECT AVG(latency_ms) FROM analyses) lat FROM items""").fetchone()
        return dict(row)
