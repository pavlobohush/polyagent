"""Медленный этап (секунды): разбор контекста новости через Claude со структурированным ответом.

Два бэкенда с одним интерфейсом analyze(item, topics) -> (NewsAnalysis | None, meta):
- Analyzer — Anthropic SDK, ключ ANTHROPIC_API_KEY, оплата за токены;
- CliAnalyzer — Claude Code CLI (`claude -p`) по подписке Pro/Max: токен из `claude setup-token`
  в CLAUDE_CODE_OAUTH_TOKEN, структурированный ответ через --json-schema, без инструментов.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal

import anthropic
from pydantic import BaseModel

from .. import config
from .fetch import NewsItem


class NewsAnalysis(BaseModel):
    summary_ru: str
    category: Literal["crypto", "macro", "fed", "regulation", "politics", "geopolitics", "markets",
                      "exchange", "company", "sports", "other"]
    event_type: Literal["breaking", "official_release", "scheduled_data", "announcement", "rumor",
                        "analysis_or_opinion", "roundup", "promo", "other"]
    is_new_information: bool
    importance: Literal[1, 2, 3, 4, 5]
    entities: list[str]
    btc_direction: Literal["up", "down", "none"]
    btc_confidence: Literal["low", "medium", "high"]
    horizon: Literal["minutes", "hours", "days", "weeks", "none"]
    already_priced: Literal["low", "medium", "high"]
    polymarket_relevance: Literal[0, 1, 2, 3]
    market_hints: list[str]
    reasoning: str


SYSTEM = """Ты — аналитик новостей для трейдера, который торгует биткоин и рынки предсказаний Polymarket.
Тебе дают одну новость: источник, время, заголовок, короткий текст. Задача — быстро и трезво понять её контекст.

Как заполнять поля:
- summary_ru: 1–2 коротких предложения по-русски: что произошло и почему это важно (или не важно) для трейдера.
- category: тема новости. event_type: что это по жанру.
- is_new_information: true только если это новый факт, событие или решение. Пересказ, мнение, прогноз, подборка, реклама — false.
- importance: 1 — шум, реклама, подборка; 2 — фон; 3 — заметная новость внутри своей темы; 4 — может сдвинуть цену биткоина или конкретные рынки Polymarket; 5 — крупное событие (решение ФРС, война, крах биржи, ключевое решение регулятора, крупный взлом, отставка).
- btc_direction: ожидаемое влияние на цену биткоина на горизонте horizon. Будь консервативен: у большинства новостей "none". btc_confidence — уверенность в направлении.
- already_priced: насколько вероятно, что рынок уже это отыграл. Ожидаемое или давно обсуждаемое событие, пересказ старой новости — high. Внезапный факт из первоисточника — low.
- polymarket_relevance: 0 — рынков по теме нет; 1 — косвенно; 2 — есть вероятные рынки; 3 — новость напрямую решает или сильно сдвигает конкретные рынки.
- market_hints: до 5 формулировок рынков Polymarket, которые новость затрагивает, по-английски в стиле вопросов Polymarket (например "Fed decreases interest rates by 25 bps after December meeting?", "Bitcoin above $100,000 on November 30?"). Пусто, если не затрагивает.
- entities: ключевые люди, компании, активы, страны по-английски.
- reasoning: 1–2 предложения по-русски, почему так оценил.

Если в конце дан блок «Контекст» — это предыдущие заголовки по той же теме за последние часы. Используй их, чтобы понять,
новый это факт или пересказ, и куда идёт история (эскалация или разрядка, подтверждение или опровержение), но оценивай именно
текущую новость.
Не выдумывай фактов, которых нет в тексте. Если текста почти нет, оценивай по заголовку и скажи об этом в reasoning."""


class AnalyzerUnavailable(RuntimeError):
    """Нет рабочих учётных данных или бинарника: анализ выключается до перезапуска."""


class CliError(RuntimeError):
    """Разовая ошибка вызова claude -p."""


class CliRateLimited(CliError):
    """Упёрлись в лимит подписки (5-часовой или недельный)."""


def user_prompt(item: NewsItem, topics: list[str], context: list[dict] | None = None) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    pub = (datetime.fromtimestamp(item.published, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
           if item.published else "неизвестно")
    text = (f"Сейчас: {now}\nИсточник: {item.source} (tier {item.tier})\nОпубликовано: {pub}\n"
            f"Быстрые теги: {', '.join(topics) or '—'}\n\nЗаголовок: {item.title}\n"
            f"Текст: {item.summary or '(нет)'}\nСсылка: {item.url}")
    if context:                                    # цепочка: что уже было по теме за последние часы (свежее первым)
        lines = "\n".join(f"- {datetime.fromtimestamp(c['first_seen'], timezone.utc).strftime('%H:%M UTC')} {c['source']}: {c['title']}"
                           for c in context)
        text += f"\n\nКонтекст — предыдущие заголовки по той же теме за 6 ч (не разбирать их, только учитывать):\n{lines}"
    return text


class Analyzer:
    backend = "api"

    def __init__(self, model: str | None = None):
        self.client = anthropic.Anthropic()
        self.model = model or config.MODEL

    def analyze(self, item: NewsItem, topics: list[str], context: list[dict] | None = None) -> tuple[NewsAnalysis | None, dict]:
        """Один вызов Claude. Возвращает (разбор или None при отказе, мета: latency_ms, usage, stop)."""
        user = user_prompt(item, topics, context)
        kwargs: dict = dict(
            model=self.model,
            max_tokens=2048,
            output_config={"effort": config.NEWS_EFFORT},
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_format=NewsAnalysis,
        )
        if config.FALLBACKS and self.model.startswith(("claude-opus-5", "claude-fable", "claude-sonnet-5-5")):
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["fallbacks"] = "default"
        t0 = time.time()
        resp = self.client.beta.messages.parse(**kwargs)
        u = resp.usage
        meta = {
            "latency_ms": int((time.time() - t0) * 1000),
            "usage": {"in": u.input_tokens, "out": u.output_tokens,
                      "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
                      "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0},
            "stop": resp.stop_reason,
            "model": resp.model,
        }
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            return None, meta
        return resp.parsed_output, meta


class CliAnalyzer:
    """Тот же разбор через `claude -p` (Claude Code CLI) — считается по подписке, а не по токенам.

    Каждая новость — отдельный процесс без инструментов и без сессии: --system-prompt заменяет промпт Claude Code,
    --json-schema даёт проверенный JSON в поле structured_output, cwd — пустая папка (никаких CLAUDE.md и хуков),
    CLAUDE_CONFIG_DIR — своя, чтобы не трогать настройки пользователя. Токен берётся из CLAUDE_CODE_OAUTH_TOKEN.
    """
    backend = "cli"

    def __init__(self, model: str | None = None, binary: str | None = None, workdir: str | Path | None = None):
        self.model = model or config.MODEL
        name = binary or config.CLAUDE_BIN
        self.binary = shutil.which(name) or (name if os.path.exists(name) else None)
        if not self.binary:
            raise AnalyzerUnavailable(f"не найден {name}: установи Claude Code (curl -fsSL https://claude.ai/install.sh | bash) "
                                      f"или укажи CLAUDE_BIN")
        if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not os.environ.get("ANTHROPIC_API_KEY"):
            raise AnalyzerUnavailable("нет CLAUDE_CODE_OAUTH_TOKEN: сделай `claude setup-token` и впиши токен в .env")
        self.schema = json.dumps(NewsAnalysis.model_json_schema(), ensure_ascii=False)
        self.workdir = Path(workdir) if workdir else Path(tempfile.gettempdir()) / "polyagent-claude"
        (self.workdir / "config").mkdir(parents=True, exist_ok=True)
        self.env = {**os.environ, "CLAUDE_CONFIG_DIR": str(self.workdir / "config"), "DISABLE_AUTOUPDATER": "1"}

    def command(self) -> list[str]:
        return [self.binary, "-p", "Разбери новость из стандартного ввода по правилам системного промпта. Ответ — только JSON по схеме.",
                "--system-prompt", SYSTEM, "--output-format", "json", "--json-schema", self.schema,
                "--tools", "", "--max-turns", "1", "--no-session-persistence", "--model", self.model, "--effort", config.NEWS_EFFORT]

    def analyze(self, item: NewsItem, topics: list[str], context: list[dict] | None = None) -> tuple[NewsAnalysis | None, dict]:
        t0 = time.time()
        try:
            r = subprocess.run(self.command(), input=user_prompt(item, topics, context), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=config.NEWS_CLI_TIMEOUT, cwd=self.workdir, env=self.env)
        except subprocess.TimeoutExpired:
            raise CliError(f"claude -p не ответил за {config.NEWS_CLI_TIMEOUT}s")
        out = (r.stdout or "").strip()
        try:
            data = json.loads(out) if out.startswith("{") else {}
        except json.JSONDecodeError:
            data = {}
        u = data.get("usage") or {}
        meta = {"latency_ms": int((time.time() - t0) * 1000),
                "usage": {"in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
                          "cache_read": u.get("cache_read_input_tokens", 0) or 0, "cache_write": u.get("cache_creation_input_tokens", 0) or 0},
                "stop": data.get("subtype") or ("error" if r.returncode else "end_turn"),
                "model": self.model, "cost_usd": data.get("total_cost_usd"), "backend": "cli"}
        if r.returncode != 0 or data.get("is_error"):
            text = str(data.get("result") or r.stderr or out or f"код {r.returncode}")[:300]
            low = text.lower()
            if re.search(r"not logged in|log ?in|authenticat|oauth|token|credential|unauthori|invalid api key", low):
                raise AnalyzerUnavailable(f"claude -p: {text}")
            if re.search(r"rate limit|usage limit|limit reached|hit your limit|429|overloaded", low):
                raise CliRateLimited(text)
            raise CliError(text)
        so = data.get("structured_output")
        if so is None:
            return None, meta
        return NewsAnalysis.model_validate(so), meta
