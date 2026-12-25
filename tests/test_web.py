"""Дашборд: без пароля — только локально; с паролем — HTTP Basic на все пути."""
import base64
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.web import check_exposure, make_handler  # noqa: E402


class Stub:
    def state(self):
        return {"ok": 1}

    def chart_data(self, sym, interval):
        return None

    def chart_live(self, sym, since, follow):
        return {"symbol": sym, "since": since, "follow": follow}

    def trades_list(self, book):
        return [{"symbol": f"S{i}USDT"} for i in range(250)] if book == "paper" else None


def start(auth):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Stub(), auth))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def get(url, user=None, password=None):
    req = urllib.request.Request(url)
    if user is not None:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


class Auth(unittest.TestCase):
    def test_password_required(self):
        srv, base = start(("pa", "s3cret"))
        try:
            code, _, headers = get(base + "/api/state")
            self.assertEqual(code, 401)
            self.assertIn("Basic", headers.get("WWW-Authenticate", ""))
            self.assertEqual(get(base + "/", "pa", "wrong")[0], 401)
            self.assertEqual(get(base + "/api/chart?symbol=X", "pa", "wrong")[0], 401)   # все пути под паролем
            code, body, _ = get(base + "/api/state", "pa", "s3cret")
            self.assertEqual((code, json.loads(body)["ok"]), (200, 1))                 # плюс build — метка процесса для автоперезагрузки
        finally:
            srv.shutdown()

    def test_no_password_locally(self):
        srv, base = start(None)
        try:
            self.assertEqual(get(base + "/api/state")[0], 200)
        finally:
            srv.shutdown()

    def test_refuses_exposure_without_password(self):
        saved = config.DASHBOARD_PASSWORD
        try:
            config.DASHBOARD_PASSWORD = ""
            check_exposure("127.0.0.1")                      # локально можно
            with self.assertRaises(RuntimeError):
                check_exposure("0.0.0.0")                    # наружу — нет
            config.DASHBOARD_PASSWORD = "x"
            check_exposure("0.0.0.0")
        finally:
            config.DASHBOARD_PASSWORD = saved


if __name__ == "__main__":
    unittest.main()


class TradesRoute(unittest.TestCase):
    def test_full_history_of_a_book(self):
        srv, base = start(None)
        try:
            code, body, _ = get(base + "/api/trades?book=paper")
            self.assertEqual((code, len(json.loads(body))), (200, 250))      # вся история, а не последние 20
            self.assertEqual(get(base + "/api/trades?book=nope")[0], 404)
        finally:
            srv.shutdown()


class LiveRoute(unittest.TestCase):
    def test_live_endpoint_passes_params(self):
        srv, base = start(None)
        try:
            code, body, _ = get(base + "/api/chart/live?symbol=AUSDT&since=5&follow=1")
            self.assertEqual(code, 200)
            d = json.loads(body)
            self.assertEqual((d["symbol"], d["since"], d["follow"]), ("AUSDT", 5.0, True))
        finally:
            srv.shutdown()
