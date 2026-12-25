"""Конвейер: опрос источников → дедуп → быстрый фильтр → разбор Claude → вывод и уведомления."""
import concurrent.futures as cf
import time
from datetime import datetime

import anthropic

from .. import config
from .analyze import AnalyzerUnavailable, CliError, CliRateLimited
from .events import match_events
from .fetch import NewsItem, fetch_source, title_key
from .notify import ARROW, enabled as tg_enabled, format_alert, format_event_alert, send_telegram
from .rules import score_item
from .sources import SOURCES, Source
from .store import Store


def hhmmss(t: float | None = None) -> str:
    return datetime.fromtimestamp(t or time.time()).strftime("%H:%M:%S")


def lag_str(item: NewsItem) -> str:
    if item.published is None:
        return "lag ?"
    lag = max(item.first_seen - item.published, 0)
    return f"lag {lag / 60:.0f}m" if lag >= 120 else f"lag {lag:.0f}s"


class Pipeline:
    def __init__(self, store: Store, analyzer=None, sources: list[Source] = SOURCES,
                 min_score: int = config.MIN_SCORE, max_age_min: int = config.MAX_AGE_MIN,
                 quiet: bool = False):
        self.store = store
        self.analyzer = analyzer
        self.sources = sources
        self.min_score = min_score
        self.max_age_min = max_age_min
        self.quiet = quiet
        self._last_fetch: dict[str, float] = {}

    # ---- сбор ----
    def fetch(self, force: bool = False) -> list[NewsItem]:
        """Опрашивает источники, у которых подошёл интервал (или все при force). Возвращает новые записи."""
        now = time.time()
        due = [s for s in self.sources if force or now - self._last_fetch.get(s.name, 0) >= s.poll_interval]
        if not due:
            return []
        states = {s.name: self.store.feed_state(s.name) for s in due}

        def job(s: Source):
            st = states[s.name]
            return s, fetch_source(s, st.get("etag"), st.get("last_modified"))

        new: list[NewsItem] = []
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            for s, (items, meta) in ex.map(job, due):
                self._last_fetch[s.name] = time.time()
                errs = self.store.update_feed(s.name, meta)
                # печатаем первую ошибку подряд и потом каждую 20-ю, чтобы не засорять вывод
                if errs and (errs == 1 or errs % 20 == 0):
                    print(f"{hhmmss()} ! {s.name}: {meta['error']} (ошибок подряд: {errs})")
                for it in items:
                    it.fresh = it.published is None or (now - it.published) <= self.max_age_min * 60
                new += self.store.add_items(items)
        new.sort(key=lambda i: i.published or i.first_seen)
        return new

    # ---- обработка ----
    def process(self, items: list[NewsItem], analyze: bool = True) -> dict:
        counts = {"new": len(items), "fresh": 0, "dups": 0, "events": 0, "analyzed": 0, "errors": 0}
        for it in items:
            score, topics = score_item(it)
            tkey = title_key(it.title)
            dup = self.store.find_dup(tkey, it.id) if tkey else None
            # быстрый слой: шаблоны событий — сигнал сразу, до LLM
            events = self.events(it) if not dup else []
            if events:
                score += 3
                topics += [f"event:{e.kind}" for e in events]
            self.store.mark(it.id, score=score, topics=",".join(topics), title_key=tkey, dup_of=dup)
            counts["fresh"] += it.fresh
            counts["dups"] += bool(dup)
            counts["events"] += len(events)
            will = bool(analyze and self.analyzer and it.fresh and not dup and score >= self.min_score)
            flag = "+" if will else ("=" if dup else ("." if it.fresh else "o"))
            if will or events or not self.quiet:
                print(f"{hhmmss(it.first_seen)} {flag} {it.source:<16} s={score:<2} {lag_str(it):>9}  "
                      f"[{','.join(topics)}]  {it.title[:110]}")
            for ev in events:
                print(f"   !! {ev.line()}")
            if will:
                ok = self._analyze(it, topics)
                counts["analyzed"] += ok is True
                counts["errors"] += ok is False
        return counts

    def events(self, it: NewsItem) -> list:
        """Прогоняет шаблоны, сохраняет события, свежие и сильные шлёт в Telegram. Возвращает новые события."""
        out = []
        for ev in match_events(it):
            repeat = self.store.event_seen(ev)           # та же история уже была из другой ленты
            alert = it.fresh and not repeat and ev.strength >= config.TG_MIN_STRENGTH and tg_enabled()
            if not self.store.save_event(it, ev, alerted=alert):
                continue
            if alert:
                send_telegram(format_event_alert(it, ev))
            out.append(ev)
        return out

    def _analyze(self, it: NewsItem, topics: list[str]) -> bool | None:
        context = self.store.recent_related(it.id, topics)      # цепочка заголовков по теме за 6 ч — разбору видно, куда идёт история
        try:
            a, meta = self.analyzer.analyze(it, topics, context)
        except (anthropic.AuthenticationError, TypeError, AnalyzerUnavailable) as e:   # TypeError — SDK не нашёл ни ключа, ни профиля
            print(f"! анализ выключен до перезапуска: {str(e)[:200] or 'нет ключа Anthropic'}. "
                  f"Нужен ANTHROPIC_API_KEY или CLAUDE_CODE_OAUTH_TOKEN (claude setup-token) в .env.")
            self.analyzer = None
            return None
        except CliRateLimited as e:
            print(f"! лимит подписки Claude: {str(e)[:120]} — пауза 10 минут")
            self.store.bump_err(it.id)
            time.sleep(600)
            return False
        except CliError as e:
            print(f"! ошибка claude -p: {str(e)[:160]}")
            self.store.bump_err(it.id)
            return False
        except anthropic.RateLimitError as e:
            wait = int(e.response.headers.get("retry-after", "20"))
            print(f"! лимит запросов, пауза {wait}s")
            self.store.bump_err(it.id)
            time.sleep(wait)
            return False
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            print(f"! ошибка Claude: {type(e).__name__}: {str(e)[:160]}")
            self.store.bump_err(it.id)
            return False
        if a is None:
            print(f"   ! модель не дала ответ (stop={meta['stop']})")
            self.store.bump_err(it.id)
            return False
        self.store.save_analysis(it.id, meta["model"], meta["latency_ms"], meta["usage"], a.model_dump())
        print(format_analysis(a, meta))
        if tg_enabled() and a.importance >= config.TG_MIN_IMPORTANCE:
            if a.is_new_information or a.importance >= 5:          # пересказ уже известной истории (одна новость в 10 лентах) в Telegram не шлём
                send_telegram(format_alert(it, a))
            else:
                print("   (пересказ — в Telegram не шлём)")
        return True

    # ---- режимы ----
    def once(self, analyze: bool = True) -> dict:
        items = self.fetch(force=True)
        counts = self.process(items, analyze)
        print(f"{hhmmss()} итого: новых {counts['new']}, свежих {counts['fresh']}, дублей {counts['dups']}, "
              f"событий {counts['events']}, разобрано {counts['analyzed']}, ошибок {counts['errors']}")
        return counts

    def loop(self, analyze: bool = True) -> None:
        model = (f"{self.analyzer.model}, усилие {config.NEWS_EFFORT} ({'подписка, claude -p' if getattr(self.analyzer, 'backend', 'api') == 'cli' else 'API'})"
                 if (analyze and self.analyzer) else "выключен")
        print(f"{hhmmss()} старт: {len(self.sources)} источников, анализ: {model}, порог {self.min_score}, "
              f"свежесть {self.max_age_min} мин, telegram: {'да' if tg_enabled() else 'нет'}")
        while True:
            try:
                items = self.fetch()
                if items:
                    self.process(items, analyze)
            except KeyboardInterrupt:
                print("стоп")
                return
            except Exception as e:  # цикл не должен умирать от одной ошибки
                print(f"{hhmmss()} ! ошибка цикла: {type(e).__name__}: {str(e)[:200]}")
            time.sleep(config.POLL_SEC)


def format_analysis(a, meta: dict | None = None) -> str:
    stars = "★" * a.importance + "☆" * (5 - a.importance)
    tail = ""
    if meta:
        u = meta["usage"]
        tail = f"  ({meta['latency_ms'] / 1000:.1f}s, {u['in']}+{u['cache_read']}c→{u['out']} tok)"
    lines = [f"   {stars} {a.summary_ru}",
             f"   BTC {ARROW[a.btc_direction]} {a.btc_confidence} · {a.horizon} · в цене: {a.already_priced} · "
             f"PM {a.polymarket_relevance} · {a.category}/{a.event_type}"
             f"{'' if a.is_new_information else ' · не новость'}{tail}"]
    if a.market_hints:
        lines.append("   рынки: " + "; ".join(a.market_hints[:4]))
    lines.append(f"   почему: {a.reasoning}")
    return "\n".join(lines)
