"""Дашборд сканера: http://<MARKET_HOST>:<MARKET_PORT>/ и /api/*. Снаружи (MARKET_HOST=0.0.0.0) — только с паролем."""
import base64
import hmac
import json
import math
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import config



def _finite(x):
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


def dumps(data) -> bytes:
    """JSON для страницы. Бесконечности и nan в JSON нет: Python пишет их как Infinity / NaN, и браузер отказывается разбирать
    весь ответ — дашборд показывал «нет связи со сканером» (11.11.2026: после сброса учёта в книге остались только
    прибыльные сделки, профит-фактор стал бесконечным). Такие числа уходят как null."""
    try:
        return json.dumps(data, ensure_ascii=False, default=str, allow_nan=False).encode()
    except ValueError:
        return json.dumps(_finite(data), ensure_ascii=False, default=str, allow_nan=False).encode()


HTML_PATH = Path(__file__).with_name("dashboard.html")
BUILD = str(int(__import__("time").time()))   # метка процесса: страница в браузере перезагружается сама после деплоя/рестарта


def news_feed(limit: int = 150, min_score: int = 0) -> dict:
    """Последние новости из news.db (его ведёт модуль news): время, источник, заголовок, балл, разбор, события."""
    if not config.DB_PATH.exists():
        return {"items": [], "note": "news.db нет: запусти news loop или market --with-news"}
    db = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """SELECT i.id, i.source, i.title, i.url, i.published, i.first_seen, i.score, i.topics, a.json AS analysis,
                  (SELECT group_concat(kind || ' ' || entity, '; ') FROM events e WHERE e.item_id = i.id) AS events
           FROM items i LEFT JOIN analyses a ON a.item_id = i.id
           WHERE i.dup_of IS NULL AND i.score >= ? AND i.source != 'polymarket_new'
           ORDER BY COALESCE(i.published, i.first_seen) DESC LIMIT ?""", (min_score, limit)).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["analysis"] = json.loads(d["analysis"]) if d["analysis"] else None
        items.append(d)
    db.close()
    return {"items": items}


LOOPBACK = ("127.0.0.1", "localhost", "::1")


def make_handler(scanner, auth: tuple[str, str] | None = None):
    """auth=(user, password) включает HTTP Basic: браузер спросит один раз и дальше шлёт сам (и для fetch тоже)."""
    expected = b"Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()) if auth else None

    class Handler(BaseHTTPRequestHandler):
        def _authorized(self) -> bool:
            if expected is None or hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8", "replace"), expected):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="polyagent", charset="UTF-8"')
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "14")
            self.end_headers()
            self.wfile.write(b"login required")
            return False

        def _json(self, code, data):
            self._send(code, "application/json; charset=utf-8", dumps(data))

        def do_POST(self):
            if not self._authorized():
                return
            url = urlparse(self.path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception as e:
                self._json(400, {"error": f"bad json: {e}"})
                return
            try:
                if url.path == "/api/marks":
                    m = scanner.marks.add(body["symbol"], body["ts"], body["price"], str(body.get("interval", "60")), int(body.get("side", 0)),
                                          body.get("kind", ""), body.get("note", ""))
                    self._json(200, {"ok": True, "mark": m})
                elif url.path == "/api/marks/delete":
                    self._json(200, {"ok": scanner.marks.delete(int(body["id"]))})
                elif url.path == "/api/review":
                    self._json(200, scanner.review_save(body))
                elif url.path == "/api/review/delete":
                    self._json(200, {"ok": scanner.reviews.delete(int(body["id"]))})
                elif url.path == "/api/flow/watch":
                    self._json(200, scanner.pin_flow(body["symbol"], body.get("hours")))
                elif url.path == "/api/direction":   # кнопки «лонги» / «шорты»: true — включить, false — выключить, нет поля — не менять
                    flag = lambda v: v if isinstance(v, bool) else None
                    self._json(200, scanner.set_direction(flag(body.get("long")), flag(body.get("short"))))
                elif url.path == "/api/sides":       # стороны одного источника мульти-бота или блока реального счёта: {"source": "rscalp", "short": false}
                    flag = lambda v: v if isinstance(v, bool) else None
                    if not isinstance(body.get("source"), str):
                        self._json(400, {"ok": False, "error": "нужно поле source: range, setups, scalp, rscalp, live_scalp или live_rscalp"})
                    else:
                        self._json(200, scanner.set_multi_sides(body["source"], flag(body.get("long")), flag(body.get("short"))))
                elif url.path == "/api/live":        # кнопка «Торговля» реального счёта: {"armed": true | false, "book": "pump" | "scalp" | "rscalp"}
                    if not isinstance(body.get("armed"), bool) or body.get("book", "pump") not in ("pump", "scalp", "rscalp"):
                        self._json(400, {"ok": False, "error": "нужно поле armed: true или false; book — pump, scalp или rscalp"})
                    elif body.get("book", "pump") in ("scalp", "rscalp"):
                        self._json(200, scanner.set_live(body["armed"], body["book"]))
                    else:
                        self._json(200, scanner.set_live(body["armed"]))
                else:
                    self._json(404, {"error": "not found"})
            except Exception as e:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            if not self._authorized():
                return
            url = urlparse(self.path)
            if url.path == "/api/marks":
                q = parse_qs(url.query)
                self._json(200, {"marks": scanner.marks.list((q.get("symbol") or [None])[0], limit=int((q.get("limit") or ["300"])[0]))})
                return
            if url.path.startswith("/api/review/"):
                q = parse_qs(url.query)
                interval = (q.get("interval") or ["15"])[0]
                if interval not in ("1", "5", "15", "60", "240", "D"):
                    interval = "15"
                try:
                    if url.path == "/api/review/next":
                        skip = {k for k in (q.get("skip") or [""])[0].split(",") if k}
                        self._json(200, scanner.review_next(interval, skip))
                    elif url.path == "/api/review/bars":
                        bars = scanner.review_bars((q.get("symbol") or [""])[0].upper(), interval, float((q.get("end") or ["0"])[0] or 0))
                        self._json(200, {"bars": bars, "price": bars[-1][4] if bars else None})
                    elif url.path == "/api/review/list":
                        self._json(200, {"reviews": scanner.reviews.list(int((q.get("limit") or ["50"])[0])), "total": scanner.reviews.count(),
                                         "left": scanner.review_left()})
                    else:
                        self._json(404, {"error": "not found"})
                except Exception as e:
                    getattr(scanner, "log", print)(f"! разбор {url.path}: {type(e).__name__}: {str(e)[:160]}")
                    self._json(500, {"error": f"{type(e).__name__}: {e}"})
                return
            if url.path == "/api/state":
                body = dumps({**scanner.state(), "build": BUILD})
                self._send(200, "application/json; charset=utf-8", body)
            elif url.path == "/api/trades":   # вся история закрытых сделок книги: paper | setups | scalp
                book = (parse_qs(url.query).get("book") or [""])[0]
                rows = scanner.trades_list(book)
                if rows is None:
                    self._json(404, {"error": f"нет книги {book!r}"})
                else:
                    self._send(200, "application/json; charset=utf-8", dumps(rows))
            elif url.path == "/api/chart":
                q = parse_qs(url.query)
                sym = (q.get("symbol") or [""])[0]
                interval = (q.get("interval") or ["60"])[0]
                if interval not in ("1", "5", "15", "60", "240", "D"):
                    interval = "60"
                try:
                    data = scanner.chart_data(sym, interval)
                except Exception as e:
                    data = {"error": f"{type(e).__name__}: {e}"}
                    getattr(scanner, "log", print)(f"! график {sym}: {type(e).__name__}: {str(e)[:160]}")
                if data is None:
                    self._send(404, "application/json; charset=utf-8", b'{"error":"symbol not found"}')
                else:
                    self._send(200, "application/json; charset=utf-8", dumps(data))
            elif url.path == "/api/chart/live":
                q = parse_qs(url.query)
                try:
                    data = scanner.chart_live((q.get("symbol") or [""])[0], float((q.get("since") or ["0"])[0] or 0),
                                              (q.get("follow") or ["0"])[0] == "1")
                except Exception as e:
                    data = {"error": f"{type(e).__name__}: {e}"}
                    getattr(scanner, "log", print)(f"! график live {(q.get('symbol') or [''])[0]}: {type(e).__name__}: {str(e)[:160]}")
                if data is None:
                    self._send(404, "application/json; charset=utf-8", b'{"error":"symbol not found"}')
                else:
                    self._send(200, "application/json; charset=utf-8", dumps(data))
            elif url.path == "/api/setup_stats":
                p = config.DATA_DIR / "setup_stats.json"
                self._send(200, "application/json; charset=utf-8", p.read_bytes() if p.exists() else b"{}")
            elif url.path == "/api/flow":
                try:
                    data = scanner.flow_state()
                except Exception as e:
                    data = {"note": f"{type(e).__name__}: {e}"}
                self._send(200, "application/json; charset=utf-8", dumps(data))
            elif url.path == "/api/news":
                q = parse_qs(url.query)
                try:
                    data = news_feed(int(q.get("limit", ["150"])[0]), int(q.get("min_score", ["0"])[0]))
                except Exception as e:
                    data = {"items": [], "note": f"{type(e).__name__}: {e}"}
                self._send(200, "application/json; charset=utf-8", dumps(data))
            elif self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", HTML_PATH.read_bytes().replace(b"__BUILD__", BUILD.encode()))
            else:
                self._send(404, "text/plain", b"not found")

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # тишина в консоли
            pass

    return Handler


def auth_from_config() -> tuple[str, str] | None:
    return (config.DASHBOARD_USER, config.DASHBOARD_PASSWORD) if config.DASHBOARD_PASSWORD else None


def check_exposure(host: str) -> None:
    """Наружу без пароля не открываемся: дашборд показывает всё, что видит бот."""
    if host not in LOOPBACK and not auth_from_config():
        raise RuntimeError(f"дашборд на {host} без пароля: задай DASHBOARD_PASSWORD (или MARKET_HOST=127.0.0.1)")


def serve(scanner, port: int = config.MARKET_PORT, host: str = config.MARKET_HOST) -> ThreadingHTTPServer:
    check_exposure(host)
    srv = ThreadingHTTPServer((host, port), make_handler(scanner, auth_from_config()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
