"""Тренажёр разбора сделок: база разборов, очередь ситуаций, свечи без будущего, маршруты дашборда."""
import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.learn.reviews import Reviews, bars_until, merge_queue  # noqa: E402
from polyagent.market.bybit import Bar  # noqa: E402
from polyagent.market.web import make_handler  # noqa: E402

T0 = 1_800_000_000 - 1_800_000_000 % 3600   # ровно на границе часа


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rv = Reviews(Path(self.tmp.name) / "r.db")

    def tearDown(self):
        self.rv.db.close()
        self.tmp.cleanup()

    def test_add_list_delete_and_keys(self):
        r = self.rv.add("setups", "aUSDT", T0 + 7, "15", 1.0, "long", "limit", 0.99, 0.95, 1.1, "вкат после снятия лоя",
                        {"side": -1, "entry": 1.0, "ret": -0.02, "reason": "stop", "setup": "Снят лой", "score": 7.5})
        self.assertEqual((r["symbol"], r["decision"], r["order_type"], r["bot_side"], r["bot_reason"]), ("AUSDT", "long", "limit", -1, "stop"))
        self.assertEqual(self.rv.done_keys(), {"setups:AUSDT:" + str(T0 + 7)})
        r2 = self.rv.add("setups", "AUSDT", T0 + 7, "15", 1.0, "skip", "market", None, None, None, "передумал")   # та же ситуация — перезапись
        self.assertEqual(self.rv.count(), 1)
        self.assertEqual(self.rv.list()[0]["decision"], "skip")
        self.assertTrue(self.rv.delete(r2["id"]))
        self.assertEqual(self.rv.count(), 0)
        with self.assertRaises(ValueError):
            self.rv.add("range", "AUSDT", T0, "15", 1.0, "buy", "market", None, None, None, "")


class Queue(unittest.TestCase):
    def test_merge_orders_and_excludes_done(self):
        rt = [{"symbol": "AUSDT", "side": 1, "entry_ts": T0 + 100, "entry": 1.0, "exit": 1.02, "ret": 0.02, "reason": "tp", "lo": 0.9, "hi": 1.1}]
        rp = [{"symbol": "BUSDT", "side": -1, "entry_ts": T0 + 300, "entry": 2.0, "stop": 2.1, "tp": 1.8, "lo": 1.7, "hi": 2.1}]
        st = [{"symbol": "AUSDT", "side": -1, "entry_ts": T0 + 100, "entry": 1.0, "exit": 0.99, "ret": -0.01, "reason": "stop", "setup": "Снят хай", "score": 8.0}]
        sp = [{"symbol": "CUSDT", "side": 1, "entry_ts": T0 + 200, "entry": 3.0, "stop": 2.9, "tp": 0.0, "setup": "Снят лой", "score": 7.0}]
        q = merge_queue(rt, rp, st, sp, done={"setups:CUSDT:" + str(T0 + 200)})
        self.assertEqual([(s["bot"], s["symbol"]) for s in q], [("range", "BUSDT"), ("range", "AUSDT"), ("setups", "AUSDT")])   # новые первыми
        self.assertTrue(q[0]["open"] and not q[1]["open"])
        self.assertEqual(q[2]["setup"], "Снят хай")


class NoFuture(unittest.TestCase):
    def test_closed_bars_plus_partial_from_minutes(self):
        step = 900
        bars = [Bar(T0 + i * step, 100 + i, 101 + i, 99 + i, 100.5 + i, 10, 1000) for i in range(6)]      # 6 пятнадцатиминуток
        end_ts = T0 + 4 * step + 7 * 60 + 20                                                              # внутри пятой, на 7-й минуте
        mins = [Bar(T0 + 4 * step + j * 60, 200 + j, 201 + j, 199 + j, 200.5 + j, 1, 100) for j in range(12)]
        out = bars_until(bars, mins, end_ts, step)
        self.assertEqual([b[0] for b in out], [T0 + i * step for i in range(5)])                           # четыре закрытых + текущая
        cur = out[-1]
        self.assertEqual(cur[0], T0 + 4 * step)
        self.assertEqual((cur[1], cur[2], cur[3], cur[4], cur[5]), (200, 201 + 6, 199, 200.5 + 6, 7))      # минутки 0..6 (седьмая ещё не закрыта)
        self.assertEqual(bars_until(bars, mins, T0 + 4 * step, step)[-1][0], T0 + 3 * step)                # ровно на границе: текущей ещё нет
        self.assertEqual([b[0] for b in bars_until(mins, [], end_ts, 60)], [m.ts for m in mins[:7]])    # минутный ТФ: только закрытые минутки, партиала нет


class Stub:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reviews = Reviews(Path(self.tmp.name) / "r.db")
        self.saved = None

    def state(self):
        return {"ok": 1}

    def review_next(self, interval, skip):
        if "range:AUSDT:" + str(T0) in skip:
            return {"situation": None, "left": 1}
        return {"situation": {"key": "range:AUSDT:" + str(T0), "bot": "range", "symbol": "AUSDT", "ts": T0, "open": False},
                "bars": [[T0 - 900, 1, 1.1, 0.9, 1.05, 5]], "price": 1.05, "interval": interval, "cards": [], "left": 1}

    def review_bars(self, symbol, interval, end):
        return [[T0 - 900, 1, 1.1, 0.9, 1.05, 5]]

    def review_left(self):
        return 1

    def review_save(self, body):
        self.saved = body
        r = self.reviews.add(body["bot"], body["symbol"], body["ts"], body.get("interval", "15"), body.get("price"), body["decision"],
                             body.get("order", "market"), body.get("limit_price"), body.get("stop"), body.get("take"), body.get("note", ""),
                             {"side": 1, "entry": 1.05, "ret": -0.02, "reason": "stop"})
        return {"ok": True, "review": r, "bot": {"side": 1, "entry": 1.05, "ret": -0.02, "reason": "stop"}}


def call(base, path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Basic " + base64.b64encode(b"pa:s3cret").decode(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


class Routes(unittest.TestCase):
    def test_review_routes(self):
        stub = Stub()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(stub, ("pa", "s3cret")))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, d = call(base, "/api/review/next?interval=15")
            self.assertEqual((code, d["situation"]["symbol"], d["interval"], d["left"]), (200, "AUSDT", "15", 1))
            code, d = call(base, "/api/review/next?interval=15&skip=range:AUSDT:" + str(T0))
            self.assertIsNone(d["situation"])                                            # отложенная — не показывается
            code, d = call(base, f"/api/review/bars?symbol=ausdt&interval=60&end={T0}")
            self.assertEqual((code, d["price"]), (200, 1.05))
            code, d = call(base, "/api/review", {"bot": "range", "symbol": "AUSDT", "ts": T0, "decision": "short", "order": "limit",
                                                  "limit_price": 1.06, "stop": 1.1, "take": 0.95, "note": "вверху коридора"})
            self.assertEqual((code, d["ok"], d["bot"]["reason"], d["review"]["decision"]), (200, True, "stop", "short"))
            code, d = call(base, "/api/review/list")
            self.assertEqual((code, d["total"], d["reviews"][0]["take"]), (200, 1, 0.95))
            code, d = call(base, "/api/review/delete", {"id": d["reviews"][0]["id"]})
            self.assertEqual((code, d["ok"]), (200, True))
        finally:
            srv.shutdown()
            stub.reviews.db.close()
            stub.tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
