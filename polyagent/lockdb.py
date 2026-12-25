"""Одно соединение SQLite на несколько потоков.

`sqlite3.connect(check_same_thread=False)` разрешает трогать соединение из разных потоков, но не разруливает их:
два потока одновременно в execute/commit дают «cannot commit - no transaction is active» (так сканер упал
08.11 в 13:00 — тик ренж-бота против медленного цикла) или «bad parameter or other API misuse» (коллектор ленты
в тот же момент писал алерт в market.db). Здесь каждый вызов идёт под одним RLock, а результат execute сразу
выбирается целиком — курсор не живёт между вызовами, и соседний поток его не портит. Для наших запросов
(десятки-сотни строк) это бесплатно."""
from __future__ import annotations

import sqlite3
import threading


class Rows:
    """Результат execute, выбранный целиком; ведёт себя как курсор: fetchone/fetchmany/fetchall, итерация, lastrowid, rowcount."""
    __slots__ = ("_rows", "_i", "lastrowid", "rowcount", "description")

    def __init__(self, cur: sqlite3.Cursor):
        self._rows = cur.fetchall() if cur.description is not None else []
        self._i = 0
        self.lastrowid, self.rowcount, self.description = cur.lastrowid, cur.rowcount, cur.description

    def fetchone(self):
        if self._i >= len(self._rows):
            return None
        row = self._rows[self._i]
        self._i += 1
        return row

    def fetchmany(self, size: int = 1) -> list:
        out = self._rows[self._i:self._i + size]
        self._i += len(out)
        return out

    def fetchall(self) -> list:
        out = self._rows[self._i:]
        self._i = len(self._rows)
        return out

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row


class LockedDB:
    """Обёртка над sqlite3.Connection: execute/executemany/executescript/commit/rollback — под общим RLock.
    Остальные атрибуты (row_factory, total_changes, in_transaction…) прозрачно уходят в само соединение."""

    def __init__(self, conn: sqlite3.Connection):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "lock", threading.RLock())

    def execute(self, sql: str, params=()) -> Rows:
        with self.lock:
            return Rows(self._conn.execute(sql, params))

    def executemany(self, sql: str, seq) -> Rows:
        with self.lock:
            return Rows(self._conn.executemany(sql, seq))

    def executescript(self, sql: str) -> None:
        with self.lock:
            self._conn.executescript(sql)

    def commit(self) -> None:
        with self.lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self.lock:
            self._conn.rollback()

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    def __enter__(self):
        self.lock.acquire()
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            return self._conn.__exit__(*exc)
        finally:
            self.lock.release()

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        setattr(self._conn, name, value)
