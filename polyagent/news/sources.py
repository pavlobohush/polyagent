"""Проверенные источники новостей (проверка 2026-11-07: все отвечают 200 и отдают свежие записи).

tier 1 — первоисточники: регуляторы, центробанки, Белый дом. Всегда идут в анализ.
tier 2 — быстрые СМИ и биржи. В анализ попадают по ключевым словам.
tier 3 — агрегаторы и фон. Только сохраняются, если нет сильных ключевых слов.

kind: rss | binance | bybit | gamma (формат ответа, см. fetch.py).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    tier: int = 2
    kind: str = "rss"
    group: str = "news"
    interval: int = 0  # секунд между опросами; 0 = по умолчанию для tier

    @property
    def poll_interval(self) -> int:
        return self.interval or {1: 30, 2: 60, 3: 180}[self.tier]


SOURCES = [
    # --- первоисточники ---
    Source("fed_press", "https://www.federalreserve.gov/feeds/press_all.xml", 1, group="official"),
    Source("sec_press", "https://www.sec.gov/news/pressreleases.rss", 1, group="official"),
    Source("cftc_press", "https://www.cftc.gov/RSS/RSSGP/rssgp.xml", 1, group="official"),
    Source("whitehouse", "https://www.whitehouse.gov/news/feed/", 1, group="official"),
    Source("ecb_press", "https://www.ecb.europa.eu/rss/press.html", 1, group="official"),
    # --- биржи (листинги, остановки, инциденты) ---
    # листинги двигают цену за секунды — опрос раз в 5 с
    Source("binance_ann",
           "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=20",
           2, kind="binance", group="exchange", interval=5),
    Source("bybit_ann", "https://api.bybit.com/v5/announcements/index?locale=en-US&limit=20",
           2, kind="bybit", group="exchange", interval=5),
    # --- Polymarket: новые рынки (без 5-минутных крипто up/down) ---
    Source("polymarket_new",
           "https://gamma-api.polymarket.com/markets?limit=50&order=createdAt&ascending=false&active=true&closed=false",
           3, kind="gamma", group="polymarket", interval=60),
    # --- крипто-СМИ ---
    Source("coindesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", 2, group="crypto"),
    Source("theblock", "https://www.theblock.co/rss.xml", 2, group="crypto"),
    Source("cointelegraph", "https://cointelegraph.com/rss", 2, group="crypto"),
    Source("decrypt", "https://decrypt.co/feed", 2, group="crypto"),
    Source("bitcoinmagazine", "https://bitcoinmagazine.com/feed", 2, group="crypto"),
    Source("cryptoslate", "https://cryptoslate.com/feed/", 2, group="crypto"),
    Source("bitcoin_com", "https://news.bitcoin.com/feed/", 2, group="crypto"),
    Source("kraken_blog", "https://blog.kraken.com/feed", 3, group="crypto"),
    # --- рынки и макро ---
    Source("wsj_markets", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain", 2, group="markets"),
    Source("wsj_world", "https://feeds.content.dowjones.io/public/rss/RSSWorldNews", 2, group="world"),
    Source("cnbc_top", "https://www.cnbc.com/id/100003114/device/rss/rss.html", 2, group="markets"),
    Source("cnbc_finance", "https://www.cnbc.com/id/10000664/device/rss/rss.html", 2, group="markets"),
    Source("cnbc_economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html", 2, group="markets"),
    Source("marketwatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories", 2, group="markets"),
    Source("investing", "https://www.investing.com/rss/news.rss", 2, group="markets"),
    # investinglive (бывший ForexLive): живая сводка макро и геополитики, заголовки за минуты до СМИ. 08.11 в окне пролива
    # 21:26–22:36 UTC у них было четыре заголовка по Ирану (удар по Khor Mor — в ту же минуту, когда BTC пошёл вниз), у наших 34 лент — ноль
    Source("investinglive_news", "https://investinglive.com/feed/news", 2, group="markets", interval=30),
    Source("investinglive_cmdty", "https://investinglive.com/feed/commodities", 2, group="markets", interval=30),
    # Truth Social Трампа через архив trumpstruth.org (RSS, около минуты от поста): «Task Force Iron Gate в полной силе» 08.11
    # пришёл бы в 22:05, а не никогда; картинки/репосты без текста режет NOISE в rules.py
    Source("truth_trump", "https://trumpstruth.org/feed", 1, group="official", interval=30),
    Source("axios", "https://api.axios.com/feed/", 2, group="politics", interval=60),        # скупы Axios, быстрее газет
    Source("timesofisrael", "https://www.timesofisrael.com/feed/", 2, group="world", interval=60),   # Ближний Восток из первых рук
    Source("bbc_business", "http://feeds.bbci.co.uk/news/business/rss.xml", 2, group="markets"),
    Source("nyt_business", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", 2, group="markets"),
    # --- политика и мир ---
    Source("bbc_world", "http://feeds.bbci.co.uk/news/world/rss.xml", 2, group="world"),
    Source("nyt_home", "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml", 2, group="world"),
    Source("nyt_politics", "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml", 2, group="politics"),
    Source("guardian_world", "https://www.theguardian.com/world/rss", 2, group="world"),
    Source("guardian_uspol", "https://www.theguardian.com/us-news/us-politics/rss", 2, group="politics"),
    Source("politico", "https://rss.politico.com/politics-news.xml", 2, group="politics"),
    Source("thehill", "https://thehill.com/feed/", 2, group="politics"),
    Source("aljazeera", "https://www.aljazeera.com/xml/rss/all.xml", 2, group="world"),
    # --- агрегаторы ---
    Source("gnews_polymarket", "https://news.google.com/rss/search?q=polymarket&hl=en-US&gl=US&ceid=US:en",
           3, group="aggregator"),
]

BY_NAME = {s.name: s for s in SOURCES}
