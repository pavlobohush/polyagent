"""Шаблоны событий — быстрый слой без LLM.

Каждый шаблон — функция: получает новость и ленивый текст страницы, возвращает Event или None.
Срабатывает за микросекунды. Только FOMC-шаблон делает один HTTP-запрос за текстом релиза ФРС.
Сигнал уходит в базу и Telegram сразу, LLM потом добавляет контекст.
"""
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .fetch import NewsItem, clean, http_get


@dataclass
class Event:
    kind: str                 # listing, fomc_decision, hack, ...
    entity: str               # тикер, биржа, человек, страна
    detail: str               # что именно случилось, одной строкой
    direction: str = "none"   # up | down | none — ожидаемое влияние на asset
    asset: str = ""           # BTC, crypto, тикер, USD
    strength: int = 1         # 1 слабый, 2 заметный, 3 сильный
    market_hint: str = ""     # формулировка рынка Polymarket, если есть
    data: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Ключ для подавления повторов: та же история из другой ленты."""
        return f"{self.kind}|{(self.asset or self.entity).lower()[:14]}"

    def line(self) -> str:
        arrow = {"up": "↑", "down": "↓"}.get(self.direction, "·")
        s = (f"{self.kind:<16} {self.entity[:22]:<22} {self.asset or '-'}{arrow} {'●' * self.strength}"
             f"{'○' * (3 - self.strength)}  {self.detail[:100]}")
        if self.market_hint:
            s += f"\n      → {self.market_hint}"
        return s


class Body:
    """Ленивая загрузка текста страницы — только если шаблон её попросил."""

    def __init__(self, url: str):
        self.url = url
        self._text: str | None = None

    def text(self) -> str:
        if self._text is None:
            self._text = ""
            for _ in range(2):
                try:
                    r = http_get(self.url, timeout=8)
                except Exception:
                    continue
                if r.status_code == 200:
                    self._text = clean(r.text, 30000)
                    break
        return self._text


Template = Callable[[NewsItem, Body], "Event | None"]
TEMPLATES: list[tuple[str, frozenset[str] | None, Template]] = []


def template(*sources: str):
    """Регистрирует шаблон. Без аргументов — для всех источников."""
    def deco(fn):
        TEMPLATES.append((fn.__name__, frozenset(sources) or None, fn))
        return fn
    return deco


def match_events(item: NewsItem, body: Body | None = None) -> list[Event]:
    body = body or Body(item.url)
    out = []
    for _, sources, fn in TEMPLATES:
        if sources and item.source not in sources:
            continue
        try:
            ev = fn(item, body)
        except Exception:  # шаблон не должен ронять конвейер
            ev = None
        if ev:
            out.append(ev)
    return out


# ---------- общие помощники ----------

CRYPTO_RE = re.compile(
    r"\b(crypto\w*|bitcoin|btc|ether(?:eum)?|eth|solana|sol|xrp|stablecoins?|tokens?|defi|blockchain|exchange|"
    r"binance|coinbase|bybit|kraken|okx|tether|usdt|usdc|wallets?|protocol|bridge|hyperliquid|digital assets?)\b", re.I)
MONEY_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|thousand|bn|mn|m|b|k)?\b", re.I)
MULT = {"billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}
FOREIGN_RE = re.compile(
    r"\b(UK|U\.K\.|Britain|British|Euro ?zone|Europe|EU|ECB|Germany|German|France|French|Japan|Japanese|China|"
    r"Chinese|Canada|Canadian|Australia|India|Mexico|Brazil|Korea|Turkey|Norway|Sweden|Swiss)\b")


def money_usd(text: str) -> float | None:
    m = MONEY_RE.search(text)
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return v * MULT.get((m.group(2) or "").lower(), 1)


def fmt_usd(v: float) -> str:
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    if v >= 1e6:
        return f"${v / 1e6:.0f}M"
    return f"${v:,.0f}"


def month_name(ts: float | None) -> str:
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%B")


# ---------- биржи: листинги и делистинги ----------

TICKER_RE = re.compile(r"\(([A-Z0-9]{2,12})\)")
PAIR_RE = re.compile(r"\b([A-Z0-9]{2,12})/(?:USDT|USDC|USD|BTC|ETH|FDUSD)\b")
FUTPAIR_RE = re.compile(r"\b([A-Z0-9]{2,12})(?:USDT|USDC)\b")
LIST_RE = re.compile(r"\b(will list|to list|new listing|lists|listing of|now listed|spot listing|will be listed|will add)\b",
                     re.I)
DELIST_RE = re.compile(r"\b(delist\w*|removal of|will remove|cease trading)\b", re.I)
FUT_RE = re.compile(r"\b(perpetual|futures|margin|options?)\b", re.I)
PRE_RE = re.compile(r"\b(launchpool|launchpad|alpha|pre-?market|megadrop)\b", re.I)


@template("binance_ann", "bybit_ann")
def listing(item, body):
    t = item.title
    ex = "Binance" if item.source == "binance_ann" else "Bybit"
    syms = TICKER_RE.findall(t) or PAIR_RE.findall(t)
    if DELIST_RE.search(t):
        toks = re.search(r"\b(?:delist|remove)\s+([A-Z0-9][A-Z0-9, ]{1,80}?)(?:\s+on\b|\s*\(|$)", t, re.I)
        ent = toks.group(1).strip(", ") if toks else (", ".join(dict.fromkeys(syms)) or t[:40])
        # еженедельные снятия пар, маржи, Alpha и фьючерсов — рутина; делистинг токена со спота — событие
        routine = bool(re.search(r"\b(trading pairs?|margin|loans?|alpha|futures|perpetual|collateral)\b", t, re.I) or "/" in t)
        return Event("delisting", ent[:40], f"{ex}: {t}", "down", syms[0] if syms else "", 1 if routine else 2, "",
                     {"exchange": ex, "routine": routine})
    if FUT_RE.search(t):
        syms = syms or FUTPAIR_RE.findall(t)
        if syms and re.search(r"\b(launch|list|add)\w*\b", t, re.I):
            return Event("futures_listing", syms[0], f"{ex}: {t}", "up", syms[0], 1, "", {"exchange": ex})
        return None
    if not syms:
        return None
    sym = syms[0]
    if LIST_RE.search(t):
        return Event("listing", sym, f"{ex}: {t}", "up", sym, 2, f"Will {ex} list {sym}?", {"exchange": ex})
    if PRE_RE.search(t):
        return Event("listing_pre", sym, f"{ex}: {t}", "up", sym, 1, f"Will {ex} list {sym}?", {"exchange": ex})
    return None


# ---------- ФРС: решение по ставке из текста релиза ----------

BPS = {"1/4": 25, "1/2": 50, "3/4": 75, "1": 100}
RANGE = r"([\d]+(?:-\d/\d)? to [\d]+(?:-\d/\d)?) percent"
CUT_RE = re.compile(r"decided to (?:lower|reduce) the target range[^.]{0,120}?by (\d(?:/\d)?) percentage points?[^.]{0,60}?to "
                    + RANGE, re.I)
HIKE_RE = re.compile(r"decided to (?:raise|increase) the target range[^.]{0,120}?by (\d(?:/\d)?) percentage points?[^.]{0,60}?to "
                     + RANGE, re.I)
HOLD_RE = re.compile(r"decided to maintain the target range[^.]{0,80}?at " + RANGE, re.I)


@template("fed_press")
def fomc(item, body):
    if not re.search(r"\bFOMC statement\b", item.title, re.I):
        return None
    month = month_name(item.published)
    text = body.text()
    if m := CUT_RE.search(text):
        bps = BPS.get(m.group(1), 25)
        return Event("fomc_decision", "Fed", f"cut {bps} bps → {m.group(2)}%", "up", "BTC", 3,
                     f"Fed decreases interest rates by {bps} bps after {month} meeting?",
                     {"decision": "cut", "bps": bps, "range": m.group(2)})
    if m := HIKE_RE.search(text):
        bps = BPS.get(m.group(1), 25)
        return Event("fomc_decision", "Fed", f"hike {bps} bps → {m.group(2)}%", "down", "BTC", 3,
                     f"Fed increases interest rates by {bps} bps after {month} meeting?",
                     {"decision": "hike", "bps": bps, "range": m.group(2)})
    if m := HOLD_RE.search(text):
        return Event("fomc_decision", "Fed", f"hold → {m.group(1)}%", "none", "BTC", 3,
                     f"No change in Fed interest rates after {month} meeting?",
                     {"decision": "hold", "bps": 0, "range": m.group(1)})
    why = "текст релиза не загрузился" if not text else "решение не распознано"
    return Event("fomc_statement", "Fed", f"FOMC statement вышел, {why}", "none", "BTC", 2, "", {"decision": "?"})


# ---------- SEC ----------

SEC_RE = re.compile(r"^SEC (Approves|Charges|Sues|Files|Settles|Dismisses|Adopts|Proposes|Grants|Obtains|Halts|"
                    r"Suspends|Fines|Denies|Rejects|Issues|Announces)\b\s*(.*)", re.I)
SEC_KIND = {"approves": "sec_approval", "grants": "sec_approval", "adopts": "sec_rule", "proposes": "sec_rule",
            "denies": "sec_denial", "rejects": "sec_denial", "settles": "sec_settlement", "dismisses": "sec_settlement",
            "issues": "sec_notice", "announces": "sec_notice"}


@template("sec_press")
def sec(item, body):
    m = SEC_RE.match(item.title)
    if not m:
        return None
    verb, rest = m.group(1).lower(), m.group(2)
    kind = SEC_KIND.get(verb, "sec_enforcement")
    crypto = bool(CRYPTO_RE.search(item.title + " " + item.summary))
    if kind == "sec_notice" and not crypto:
        return None
    strength = {"sec_approval": 3, "sec_denial": 3, "sec_rule": 2, "sec_enforcement": 2, "sec_settlement": 2,
                "sec_notice": 1}[kind] if crypto else 1
    direction = {"sec_approval": "up", "sec_denial": "down", "sec_enforcement": "down"}.get(kind, "none") if crypto else "none"
    return Event(kind, rest[:60], item.title, direction, "crypto" if crypto else "", strength, "",
                 {"verb": verb, "crypto": crypto})


# ---------- взломы, остановки бирж ----------

HACK_RE = re.compile(r"\b(hack(?:ed|er|ers)?|exploit(?:ed)?|drained|breach(?:ed)?|stolen|security incident)\b", re.I)
# сам факт взлома, а не обсуждение после него
HACK_PRIMARY_RE = re.compile(r"\b(hacked|exploited|drained|breached|suffer(?:s|ed)?\s+(?:a |an )?(?:\$[\d.,]+[mbk]?\s+)?"
                             r"(?:hack|exploit|breach)|hit by\s+(?:a |an )?(?:\$[\d.,]+[mbk]?\s+)?(?:hack|exploit)|"
                             r"loses?\s+\$|lost\s+\$|stolen from|funds stolen|stolen by|(?:hack|exploit|breach)\s+"
                             r"(?:exposes|hits|drains|costs|wipes))\b", re.I)
ATTRIB_RE = re.compile(r"\s*\b(says?|said|reports?|reported|confirms?|warns?|claims?)\b\s*$", re.I)
EXCHANGE_RE = re.compile(r"\b(Binance|Coinbase|Bybit|OKX|Kraken|Bitget|KuCoin|Gate|HTX|Hyperliquid|Upbit|Bithumb|Robinhood|"
                         r"Polymarket|Gemini|Bitfinex|Crypto\.com|MEXC|Backpack)\b")
MAJOR = {"Binance", "Coinbase", "Bybit", "OKX", "Kraken", "Hyperliquid"}


def _subject(title: str, pos: int) -> str:
    """Кто: известная биржа из заголовка, иначе слова перед глаголом без «says/reports»."""
    m = EXCHANGE_RE.search(title)
    if m:
        return m.group(1)
    who = title[:pos].strip(" :,-'’\"")
    who = ATTRIB_RE.sub("", who)
    who = re.split(r"[?|:—–]", who)[-1].strip(" :,-'’\"")
    return who or "?"


@template()
def hack(item, body):
    t = item.title
    m = HACK_RE.search(t)
    if not m or not CRYPTO_RE.search(t + " " + item.summary):
        return None
    amt = money_usd(t) or money_usd(item.summary)
    own = {"binance_ann": "Binance", "bybit_ann": "Bybit"}.get(item.source)  # пост самой биржи о своём инциденте
    entity = own or _subject(t, m.start())
    primary = bool(HACK_PRIMARY_RE.search(t))
    if primary:
        strength = 3 if amt and amt >= 1e8 else 2 if (amt and amt >= 1e7) or entity in MAJOR else 1
    else:
        strength = 1  # обсуждение уже известного взлома
    direction = "down" if primary and strength == 3 else "none"
    return Event("hack", entity[:40], f"{fmt_usd(amt) if amt else 'сумма ?'}{'' if primary else ', вдогонку'}: {t}",
                 direction, "crypto", strength, "", {"usd": amt, "primary": primary})


HALT_RE = re.compile(r"\b(suspend(?:s|ed|ing)?|halt(?:s|ed|ing)?|paus(?:e|es|ed|ing)|freez(?:e|es|ing)|frozen)\b"
                     r".{0,40}\b(withdrawals?|deposits?|trading|services|operations)\b", re.I)
MAINT_RE = re.compile(r"\b(network upgrade|hard ?fork|maintenance|upgrade|migration|rebrand)\b", re.I)


@template()
def exchange_halt(item, body):
    t = item.title
    m = HALT_RE.search(t)
    if not m or MAINT_RE.search(t + " " + item.summary):
        return None
    if not CRYPTO_RE.search(t + " " + item.summary):
        return None
    ex = _subject(t, m.start())
    return Event("exchange_halt", ex[:40], t, "down", "crypto", 3 if ex in MAJOR else 2, "")


# ---------- покупки BTC, ETF ----------

BUY_RE = re.compile(r"\b(acquire[sd]?|bought|buys?|purchase[sd]?|adds?|scoops?(?: up)?)\b[^.]{0,40}?\b(\d{1,3}(?:,\d{3})+|\d{3,})"
                    r"\s*(?:more\s+)?(?:BTC|bitcoins?)\b", re.I)


@template()
def btc_purchase(item, body):
    m = BUY_RE.search(item.title)
    if not m:
        return None
    n = int(m.group(2).replace(",", ""))
    if n < 100:
        return None
    entity = item.title[:m.start()].strip(" :,-'’\"") or "?"
    return Event("btc_purchase", entity[:40], f"{n:,} BTC: {item.title}", "up", "BTC", 2 if n >= 5000 else 1, "",
                 {"btc": n})


ETF_RE = re.compile(r"\bETFs?\b")


@template()
def etf(item, body):
    t = item.title
    if not ETF_RE.search(t) or not CRYPTO_RE.search(t + " " + item.summary):
        return None
    if re.search(r"\b(approv\w*|greenlight\w*|clear(?:s|ed)?)\b", t, re.I) and not re.search(r"\b(not|n't|delay|reject|deni)", t, re.I):
        return Event("etf_approval", t[:40], t, "up", "crypto", 3 if re.search(r"\bSEC\b", t) else 2, "")
    if re.search(r"\b(reject\w*|den(?:y|ies|ied)|delay\w*)\b", t, re.I):
        return Event("etf_decision", t[:40], t, "down", "crypto", 2, "")
    m = re.search(r"\b(inflows?|outflows?)\b", t, re.I)
    amt = money_usd(t)
    if m and amt:
        d = "up" if m.group(1).lower().startswith("in") else "down"
        return Event("etf_flow", "crypto ETFs", f"{fmt_usd(amt)} {m.group(1).lower()}: {t}", d, "BTC",
                     2 if amt >= 5e8 else 1, "", {"usd": amt})
    return None


# ---------- макро-данные США из заголовков ----------

CPI_RE = re.compile(r"\b(CPI|consumer prices?|inflation)\b[^.]{0,60}?\b(rose|rises|increased|climbed|jumped|fell|falls|dropped|"
                    r"slowed|cooled|accelerated|eased|hit|came in|at)\b[^.]{0,30}?\b(\d{1,2}(?:\.\d)?)%", re.I)
JOBS_RE = re.compile(r"\b(payrolls?|jobs|employers)\b[^.]{0,40}?\b(rose|rises|increased|climbed|jumped|fell|dropped|added|grew|"
                     r"gain(?:ed|s)?|lost|cut|shed)\b[^.]{0,20}?\b(\d{1,3}(?:,\d{3})?k?)\b", re.I)
UNEMP_RE = re.compile(r"\bunemployment(?: rate)?\b[^.]{0,30}?\b(rose|rises|climbed|jumped|fell|dropped|held|steady|unchanged|at)\b"
                      r"[^.]{0,20}?(\d{1,2}(?:\.\d)?)%", re.I)


@template()
def macro_print(item, body):
    t = item.title
    if FOREIGN_RE.search(t):
        return None
    month = month_name(item.published)
    if m := CPI_RE.search(t):
        return Event("cpi_print", "US CPI", f"{m.group(1)} {m.group(2)} {m.group(3)}%: {t}", "none", "USD", 2,
                     f"US {month} CPI inflation?", {"value": m.group(3)})
    if m := UNEMP_RE.search(t):
        return Event("jobs_print", "US unemployment", f"{m.group(2)}%: {t}", "none", "USD", 2,
                     f"US {month} unemployment rate?", {"value": m.group(2)})
    if m := JOBS_RE.search(t):
        return Event("jobs_print", "US payrolls", f"{m.group(2)} {m.group(3)}: {t}", "none", "USD", 2,
                     f"US {month} nonfarm payrolls?", {"value": m.group(3)})
    return None


# ---------- политика ----------

ROLE_RE = re.compile(r"\b(president|prime minister|chancellor|chair(?:man|woman)?|ceo|chief|secretary|minister|governor|"
                     r"director|head|fed|commissioner|attorney general|speaker|justice)\b", re.I)
RESIGN_RE = re.compile(r"^(?P<who>.{3,70}?)\s+(?:resigns|steps down|to resign|to step down|is ousted|ousted|fired|dismissed|"
                       r"removed from office|quits|impeached|arrested|indicted|detained)\b", re.I)


@template()
def resignation(item, body):
    m = RESIGN_RE.search(item.title)
    if not m:
        return None
    who = re.split(r"[?|:—–]", m.group("who"))[-1].strip(" :,-'’\"")  # «Bitcoin Fixes This? Paraguay President» → хвост
    if not who:
        return None
    return Event("resignation", who[:40], item.title, "none", "", 2 if ROLE_RE.search(who) else 1, "")


# «should reach a deal», «urges ceasefire», live-блоги — не события
MODAL_RE = re.compile(r"\b(should|could|may|might|must|would|urges?|urged|calls? for|called for|hopes?|wants?|seeks?|"
                      r"push(?:es|ed)? for|live|liveblog|as it happened|explained|what we know)\b", re.I)


CEASE_RE = re.compile(r"\b(ceasefire|cease-fire|truce|peace (?:deal|agreement|plan))\b", re.I)
CEASE_ACT = re.compile(r"\b(agree\w*|announce\w*|reach\w*|sign\w*|declare\w*|accept\w*|collapse\w*|violat\w*|ends?|ended|"
                       r"holds?|takes effect|begins?|broker\w*|approve\w*|reject\w*)\b", re.I)
GEO_RE = re.compile(r"\b(Israel|Gaza|Hamas|Iran|Russia|Ukraine|Lebanon|Hezbollah|Syria|Yemen|Houthis|Sudan|Congo|Taiwan|"
                    r"India|Pakistan|Armenia|Azerbaijan|Venezuela|North Korea)\b")


@template()
def ceasefire(item, body):
    t = item.title
    if not CEASE_RE.search(t) or not CEASE_ACT.search(t) or MODAL_RE.search(t):
        return None
    where = ", ".join(dict.fromkeys(GEO_RE.findall(t))) or "?"
    return Event("ceasefire", where[:40], t, "none", "", 2, "")


EO_RE = re.compile(r"\b(sign(?:s|ed)?|issue[sd]?)\b.{0,40}\bexecutive order\b", re.I)


@template()
def executive_order(item, body):
    t = item.title
    if not EO_RE.search(t):
        return None
    m = re.search(r"executive order (?:on|to|targeting|banning|creating|establishing|ending|allowing) (.{3,60})", t, re.I)
    topic = m.group(1) if m else t[:60]
    hot = bool(CRYPTO_RE.search(t) or re.search(r"\b(tariff|fed|federal reserve|election|immigra)", t, re.I))
    return Event("executive_order", topic[:40], t, "none", "", 2 if hot else 1, "")


TARIFF_RE = re.compile(r"\btariffs?\b", re.I)
TARIFF_ACT = re.compile(r"\b(announce\w*|impose\w*|slap\w*|hike\w*|raise\w*|double\w*|threaten\w*|suspend\w*|lift\w*|pause\w*|"
                        r"delay\w*|exempt\w*|cut\w*|lower\w*|remove\w*|scrap\w*|strike\w* down|block\w*|rule\w*|sign\w*)\b", re.I)
PCT_RE = re.compile(r"(\d{1,3})\s?%")
COUNTRY_RE = re.compile(r"\b(China|Chinese|EU|Europe|European Union|Canada|Mexico|Japan|India|Vietnam|Korea|Taiwan|Brazil|UK|"
                        r"Britain|Switzerland|Germany|Russia)\b", re.I)


@template()
def tariff(item, body):
    t = item.title
    if not TARIFF_RE.search(t) or not TARIFF_ACT.search(t) or MODAL_RE.search(t):
        return None
    pct = PCT_RE.search(t)
    where = ", ".join(dict.fromkeys(c.title() for c in COUNTRY_RE.findall(t))) or "?"
    return Event("tariff", where[:40], t, "none", "", 2, "", {"pct": int(pct.group(1)) if pct else None})


SHUT_RE = re.compile(r"\b(government|federal)\b.{0,20}\bshutdown\b|\bshutdown\b.{0,20}\b(government|federal)\b", re.I)
SHUT_ACT = re.compile(r"\b(ends?|ended|over|avert\w*|begins?|begun|starts?|deal|vote[sd]?|pass\w*|sign\w*|extend\w*|enter\w*|"
                      r"loom\w*|day \d+)\b", re.I)


@template()
def shutdown(item, body):
    t = item.title
    if not SHUT_RE.search(t) or not SHUT_ACT.search(t) or MODAL_RE.search(t):
        return None
    return Event("shutdown", "US government", t, "none", "", 2, "US government shutdown ends by ...?")
