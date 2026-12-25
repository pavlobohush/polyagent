"""Загрузка источников и приведение записей к единому виду NewsItem."""
import calendar
import hashlib
import html
import re
import time
from dataclasses import dataclass
from datetime import datetime

import feedparser
import requests

from ..config import USER_AGENT
from .sources import Source


@dataclass
class NewsItem:
    id: str            # sha1(источник + guid/ссылка), 16 символов
    source: str
    tier: int
    title: str
    summary: str
    url: str
    published: float | None   # unix-время публикации по данным источника
    first_seen: float         # unix-время, когда мы её впервые увидели
    fresh: bool = False       # свежая на момент first_seen (ставит pipeline)


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
KEY_RE = re.compile(r"[^a-z0-9а-яё ]+")


def clean(text: str | None, limit: int = 600) -> str:
    """Убирает HTML и лишние пробелы, режет до limit символов."""
    if not text:
        return ""
    text = html.unescape(TAG_RE.sub(" ", text))
    text = WS_RE.sub(" ", text).strip()
    return text[:limit]


def title_key(title: str) -> str:
    """Ключ для поиска той же новости в другой ленте: весь заголовок без знаков и регистра.
    Короткий префикс не годится: у ФРС десятки релизов начинаются одинаково."""
    words = KEY_RE.sub(" ", title.lower()).split()
    return " ".join(words[:20])


def make_id(source: str, key: str) -> str:
    return hashlib.sha1(f"{source}|{key}".encode()).hexdigest()[:16]


def http_get(url: str, etag: str | None = None, last_modified: str | None = None,
             timeout: float = 12) -> requests.Response:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/xml, */*",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return requests.get(url, headers=headers, timeout=timeout)


def iso_to_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------- парсеры форматов ----------

def parse_rss(src: Source, content: bytes, now: float) -> list[NewsItem]:
    feed = feedparser.parse(content)
    items = []
    for e in feed.entries:
        link = e.get("link") or ""
        key = e.get("id") or link or e.get("title") or ""
        if not key:
            continue
        t = e.get("published_parsed") or e.get("updated_parsed")
        published = calendar.timegm(t) if t else None
        summary = e.get("summary") or ""
        if not summary and e.get("content"):
            summary = e["content"][0].get("value", "")
        items.append(NewsItem(make_id(src.name, key), src.name, src.tier,
                              clean(e.get("title"), 300), clean(summary), link, published, now))
    return items


def parse_binance(src: Source, data: dict, now: float) -> list[NewsItem]:
    items = []
    for cat in (data.get("data") or {}).get("catalogs") or []:
        for a in cat.get("articles") or []:
            code = a.get("code")
            if not code:
                continue
            rel = a.get("releaseDate")
            items.append(NewsItem(make_id(src.name, code), src.name, src.tier,
                                  clean(a.get("title"), 300), f"Binance: {cat.get('catalogName', '')}",
                                  f"https://www.binance.com/en/support/announcement/detail/{code}",
                                  rel / 1000 if rel else None, now))
    return items


def parse_bybit(src: Source, data: dict, now: float) -> list[NewsItem]:
    items = []
    for a in (data.get("result") or {}).get("list") or []:
        url = a.get("url") or ""
        if not url:
            continue
        ts = a.get("dateTimestamp")
        kind = (a.get("type") or {}).get("title", "")
        items.append(NewsItem(make_id(src.name, url), src.name, src.tier,
                              clean(a.get("title"), 300), clean(f"Bybit {kind}: {a.get('description', '')}"),
                              url, ts / 1000 if ts else None, now))
    return items


# «Bitcoin above 77,800 on November 7, 1AM ET?» — часовые ценовые лестницы, их сотни в день
LADDER_RE = re.compile(r"\b(above|below)\b.*\b\d{1,2}(:\d{2})?\s?(am|pm)\s?et\b", re.I)
# спорт и киберспорт: матчи, тоталы, гандикапы, лиги — 08.11 это были 541 строка за два часа против 50 новостей (просьба автора убрать шум)
SPORTS_RE = re.compile(
    r"\b(vs\.?|over/under|o/u|handicap|moneyline|spread|total (rounds|goals|points|games|sets|maps|kills)|1st half|first half|"
    r"2nd half|halftime|both teams to score|to win (the )?(match|game|set|series|fight|map)|map \d|game \d|set \d|round \d|"
    r"nba|nfl|nhl|mlb|ncaa|ufc|mma|atp|wta|f1|formula 1|la liga|premier league|serie a|bundesliga|ligue 1|champions league|"
    r"europa league|mls|cricket|ipl|pga|esports|cs2|valorant|dota|league of legends|lol|kbo|npb|afl|nrl|rugby|snooker|darts|"
    r"boxing|grand prix|match winner|exact (margin|score)|correct score|double chance|btts|clean sheet|anytime (scorer|goalscorer|td)|"
    r"goalscorer|first (goal|touchdown|basket)|yellow cards?|red card|corners|rebounds|strikeouts|touchdowns?|shots on target|"
    r"win on \d{4}-\d{2}-\d{2}|fc|cf|wfc|afc|by \d+(-\d+|\+)|(team )?first td|up or down)\b", re.I)   # up or down — дневные крипторынки, не новость
# статистика игроков: «Brice Samba: 3+ saves», «Ethan Mbappé: 4+ shots on target», «Nathan Ngoy: 2+ goals + assists»
PROP_RE = re.compile(r"^[^:?]{2,60}:\s*\d+(\.\d+)?\+\s*[\w +\-/'.]+$", re.I)


def parse_gamma(src: Source, data: list, now: float) -> list[NewsItem]:
    """Новые рынки Polymarket. Крипто up/down и ценовые лестницы пропускаем — их сотни в день."""
    items = []
    for m in data or []:
        slug = m.get("slug") or ""
        q = m.get("question") or ""
        if not q or m.get("cryptoMarketConfigId") or "-updown-" in slug or LADDER_RE.search(q):
            continue
        if SPORTS_RE.search(q) or PROP_RE.search(q):               # спорт и статистика игроков не сохраняем вовсе
            continue
        items.append(NewsItem(make_id(src.name, m.get("id") or slug), src.name, src.tier,
                              clean(m["question"], 300),
                              clean(f"New Polymarket market. {m.get('description', '')}", 500),
                              f"https://polymarket.com/market/{slug}", iso_to_ts(m.get("createdAt")), now))
    return items


PARSERS = {"binance": parse_binance, "bybit": parse_bybit, "gamma": parse_gamma}


def fetch_source(src: Source, etag: str | None = None, last_modified: str | None = None
                 ) -> tuple[list[NewsItem], dict]:
    """Один запрос к источнику. Возвращает (записи, мета: status/etag/last_modified/error/ms)."""
    now = time.time()
    try:
        r = http_get(src.url, etag, last_modified)
        if r.status_code in (404, 500, 502, 503, 504):  # ФРС иногда отдаёт 404 на ровном месте
            time.sleep(1)
            r = http_get(src.url, etag, last_modified)
    except requests.RequestException as e:
        return [], {"status": 0, "error": type(e).__name__, "ms": int((time.time() - now) * 1000)}
    meta = {"status": r.status_code, "etag": r.headers.get("ETag"),
            "last_modified": r.headers.get("Last-Modified"), "error": None,
            "ms": int((time.time() - now) * 1000)}
    if r.status_code == 304:
        return [], meta
    if r.status_code != 200:
        meta["error"] = f"HTTP {r.status_code}"
        return [], meta
    try:
        if src.kind == "rss":
            items = parse_rss(src, r.content, now)
        else:
            items = PARSERS[src.kind](src, r.json(), now)
    except Exception as e:  # битый XML/JSON не должен ронять цикл
        meta["error"] = f"parse: {str(e)[:120]}"
        return [], meta
    return items, meta
