"""Быстрый слой после 08.11: гиганты и их CEO, заявления администрации, геополитические слова; контекст цепочки для разбора."""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.news import pipeline as pipeline_mod  # noqa: E402
from polyagent.news.analyze import NewsAnalysis, user_prompt  # noqa: E402
from polyagent.news.fetch import NewsItem, parse_gamma  # noqa: E402
from polyagent.news.pipeline import Pipeline  # noqa: E402
from polyagent.news.sources import Source  # noqa: E402
from polyagent.news.rules import score_item  # noqa: E402
from polyagent.news.store import Store  # noqa: E402


def item(title, source="cnbc_top", tier=2, summary="", iid=None, ts=None):
    ts = ts or time.time()
    return NewsItem(id=iid or title[:16], source=source, tier=tier, title=title, summary=summary, url="u",
                    published=ts, first_seen=ts, fresh=True)


class Scoring(unittest.TestCase):
    def test_nvidia_ceo_story_reaches_analysis(self):
        s, t = score_item(item("Nvidia Opens Investigation Into Jensen Huang's Relationship With Chinese Spy", "nyt_politics"))
        self.assertGreaterEqual(s, 3)                          # 08.11 было 2: в разбор не попадала
        self.assertTrue({"megacap", "corporate", "geo"} <= set(t))

    def test_rubio_iran_statement(self):
        s, t = score_item(item("Rubio: talks with Iran unproductive, their demands simply unacceptable", "investing"))
        self.assertGreaterEqual(s, 4)
        self.assertTrue({"trump", "geo", "urgent"} <= set(t))

    def test_truth_social_posts(self):
        s, t = score_item(item("Image post from November 8, 2026", "truth_trump", tier=1))
        self.assertLess(s, 3)                                       # картинка без текста — шум, в разбор не идёт
        self.assertIn("noise", t)
        s, _ = score_item(item("Task Force Iron Gate is in full force and effect in the Islamic Republic of Iran!", "truth_trump", tier=1))
        self.assertGreaterEqual(s, 3)                               # tier 1: любой текстовый пост разбирается

    def test_plain_stock_note_stays_low(self):
        s, _ = score_item(item("Beacon Financial director Hughes buys $6,146 in company stock", "investing"))
        self.assertLess(s, 3)


class Context(unittest.TestCase):
    def test_recent_related_and_prompt(self):
        tmp = tempfile.TemporaryDirectory()
        st = Store(Path(tmp.name) / "n.db")
        try:
            now = time.time()
            a = item("Iran gives US two-day diplomacy ultimatum", "thehill", iid="a1", ts=now - 2400)
            b = item("Trump says renewed Iran strikes unlikely if talks progress", "cnbc_top", iid="b2", ts=now - 1000)
            c = item("Will Iran strike Israel by December 31?", "polymarket_new", tier=3, iid="c3", ts=now - 500)
            d = item("Rubio: talks with Iran unproductive", "investing", iid="d4", ts=now)
            st.add_items([a, b, c, d])
            for it in (a, b, c, d):
                s, t = score_item(it)
                st.mark(it.id, score=s, topics=",".join(t))
            ctx = st.recent_related("d4", score_item(d)[1])
            self.assertEqual([x["title"] for x in ctx], [b.title, a.title])   # свежее первым; себя и ленту Polymarket не берём
            p = user_prompt(d, ["trump", "geo"], ctx)
            self.assertIn("Контекст", p)
            self.assertIn("ultimatum", p)
            self.assertNotIn("Контекст", user_prompt(d, ["trump", "geo"]))
            self.assertEqual(st.recent_related("d4", ["urgent"]), [])         # служебные темы общими не считаются
        finally:
            st.conn.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class PolymarketNoise(unittest.TestCase):
    def test_sports_and_player_props_are_dropped(self):
        src = Source("polymarket_new", "u", 3, kind="gamma")
        data = [dict(id="1", slug="a", question="Map 3 Total Rounds: Over/Under 24.5", createdAt="2026-11-08T21:04:00Z"),
                dict(id="2", slug="b", question="CE Sabadell FC vs. Granada CF: Granada CF 1st Half O/U 3.5", createdAt="2026-11-08T21:04:00Z"),
                dict(id="3", slug="c", question="Brice Samba: 3+ saves", createdAt="2026-11-08T21:04:00Z"),
                dict(id="4", slug="d", question="Ethan Mbappé: 4+ shots on target", createdAt="2026-11-08T21:04:00Z"),
                dict(id="5", slug="e", question="Jensen Huang announced resignation or removal by December 31?", createdAt="2026-11-08T22:17:00Z"),
                dict(id="6", slug="f", question="Will Iran strike Israel by December 31?", createdAt="2026-11-08T22:17:00Z")]
        titles = [it.title for it in parse_gamma(src, data, 0.0)]
        self.assertEqual(titles, ["Jensen Huang announced resignation or removal by December 31?", "Will Iran strike Israel by December 31?"])


class TelegramRehash(unittest.TestCase):
    """Разбор с важностью 4, но «не новость» (пересказ) — в Telegram не идёт; новость идёт; важность 5 идёт всегда."""

    class Analyzer:
        model = "test"

        def __init__(self, new_info, importance):
            self.new_info, self.importance = new_info, importance

        def analyze(self, item, topics, context=None):
            a = NewsAnalysis(summary_ru="тест", category="geopolitics", event_type="breaking", is_new_information=self.new_info,
                             importance=self.importance, entities=["Iran"], btc_direction="down", btc_confidence="medium",
                             horizon="hours", already_priced="low", polymarket_relevance=1, market_hints=[], reasoning="тест")
            return a, {"model": "test", "latency_ms": 1, "usage": {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}, "stop": "end_turn"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "n.db")
        self.saved = (pipeline_mod.send_telegram, pipeline_mod.tg_enabled)
        self.sent = []
        pipeline_mod.send_telegram = lambda text: self.sent.append(text) or True
        pipeline_mod.tg_enabled = lambda: True

    def tearDown(self):
        pipeline_mod.send_telegram, pipeline_mod.tg_enabled = self.saved
        self.store.conn.close()
        self.tmp.cleanup()

    def run_one(self, new_info, importance, iid):
        p = Pipeline(self.store, self.Analyzer(new_info, importance), quiet=True)
        it = item("Rubio: talks with Iran unproductive", "investinglive_cmdty", iid=iid)
        self.store.add_items([it])
        return p._analyze(it, ["trump", "geo"])

    def test_rehash_suppressed_news_sent(self):
        self.assertTrue(self.run_one(False, 4, "r1"))
        self.assertEqual(self.sent, [])                               # пересказ — только дашборд
        self.assertTrue(self.run_one(True, 4, "r2"))
        self.assertEqual(len(self.sent), 1)                           # новость — в Telegram
        self.assertTrue(self.run_one(False, 5, "r3"))
        self.assertEqual(len(self.sent), 2)                           # важность 5 — всегда
