"""LockedDB: одно соединение из многих потоков без ошибок; результат execute ведёт себя как курсор."""
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.lockdb import LockedDB  # noqa: E402


class RowsLikeCursor(unittest.TestCase):
    def setUp(self):
        self.db = LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
        self.db.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")

    def test_insert_select(self):
        cur = self.db.execute("INSERT INTO t(v) VALUES (?)", ("a",))
        self.assertEqual(cur.lastrowid, 1)
        self.db.execute("INSERT INTO t(v) VALUES (?)", ("b",))
        self.db.commit()
        rows = self.db.execute("SELECT v FROM t ORDER BY id")
        self.assertEqual(rows.fetchone(), ("a",))
        self.assertEqual(rows.fetchall(), [("b",)])
        self.assertIsNone(rows.fetchone())
        self.assertEqual([r[0] for r in self.db.execute("SELECT v FROM t ORDER BY id")], ["a", "b"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM t").fetchone()[0], 2)
        self.assertEqual(self.db.execute("DELETE FROM t WHERE v='a'").rowcount, 1)

    def test_row_factory_passthrough(self):
        self.db.row_factory = sqlite3.Row                       # так делают бумажные боты
        self.db.execute("INSERT INTO t(v) VALUES ('x')")
        r = self.db.execute("SELECT id, v FROM t").fetchone()
        self.assertEqual(r["v"], "x")
        self.assertEqual(self.db.total_changes, 1)

    def test_pragma_iteration(self):
        cols = {c[1] for c in self.db.execute("PRAGMA table_info(t)")}
        self.assertEqual(cols, {"id", "v"})

    def test_executemany(self):
        self.db.executemany("INSERT INTO t(v) VALUES (?)", [("p",), ("q",)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM t").fetchone()[0], 2)


class ManyThreads(unittest.TestCase):
    def test_parallel_writes_and_commits(self):
        """Шесть потоков вперемешку пишут, коммитят и читают через одно соединение — ни одной ошибки sqlite."""
        db = LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
        db.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, w INTEGER, i INTEGER)")
        errors, n_iter, n_workers = [], 300, 6

        def worker(w):
            try:
                for i in range(n_iter):
                    db.execute("INSERT INTO t(w, i) VALUES (?,?)", (w, i))
                    db.commit()
                    n = db.execute("SELECT COUNT(*) FROM t WHERE w=?", (w,)).fetchone()[0]
                    if n != i + 1:
                        raise AssertionError((w, i, n))
            except Exception as e:                         # noqa: BLE001 — собираем всё, что случилось в потоке
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM t").fetchone()[0], n_iter * n_workers)


if __name__ == "__main__":
    unittest.main()
