"""Дашборд отдаёт только настоящий JSON: бесконечность и nan (профит-фактор книги без убыточных сделок) уходят как null —
иначе браузер не разбирает весь ответ и страница пишет «нет связи со сканером»."""
import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from polyagent.market.paper import summarize
from polyagent.market.web import dumps, make_handler


def strict(body: bytes):
    def bad(token):
        raise ValueError(f"не JSON: {token}")
    return json.loads(body, parse_constant=bad)   # Infinity, -Infinity, NaN — как в браузере, ошибка


class Dumps(unittest.TestCase):
    def test_non_finite_become_null(self):
        d = strict(dumps({"pf": float("inf"), "x": [float("nan"), 1.5, -float("inf")], "deep": {"t": (2.0, float("inf"))}, "s": "текст"}))
        self.assertEqual(d, {"pf": None, "x": [None, 1.5, None], "deep": {"t": [2.0, None]}, "s": "текст"})

    def test_ordinary_data_untouched(self):
        self.assertEqual(strict(dumps({"a": 1, "b": [0.25, None, "x"]})), {"a": 1, "b": [0.25, None, "x"]})

    def test_book_with_wins_only(self):
        t = SimpleNamespace(pnl=1.2, ret=0.012, entry_ts=1_800_000_000.0, exit_ts=1_800_003_600.0, side=1, hold_h=1.0, fees=0.1,
                            funding=0.0, reason="tp", risk=1.0)
        st = summarize([t])
        self.assertEqual(st["pf"], float("inf"))                       # в самой статистике — как было (CLI печатает inf)
        self.assertIsNone(strict(dumps({"paper": {"stats": st}}))["paper"]["stats"]["pf"])


class StateRoute(unittest.TestCase):
    def test_state_is_valid_json(self):
        stub = SimpleNamespace(state=lambda: {"paper_setup": {"stats": {"pf": float("inf"), "total": 1.5}}})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(stub, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/state", timeout=5) as r:
                d = strict(r.read())
            self.assertIsNone(d["paper_setup"]["stats"]["pf"])
            self.assertEqual(d["paper_setup"]["stats"]["total"], 1.5)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
