"""Уведомления в Telegram (если заданы TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID; чатов может быть несколько, через запятую)."""
import html

import requests

from .. import config
from .fetch import NewsItem

ARROW = {"up": "↑", "down": "↓", "none": "·"}


def enabled() -> bool:
    return bool(config.TG_TOKEN and config.TG_CHAT)


def format_alert(item: NewsItem, a) -> str:
    stars = "★" * a.importance
    lines = [f"<b>{stars} {html.escape(item.title)}</b>",
             html.escape(a.summary_ru),
             f"BTC {ARROW[a.btc_direction]} {a.btc_confidence} · горизонт {a.horizon} · "
             f"в цене: {a.already_priced} · PM {a.polymarket_relevance}"]
    if a.market_hints:
        lines.append("Рынки: " + html.escape("; ".join(a.market_hints[:3])))
    lines.append(f"<i>{item.source}</i> · <a href=\"{html.escape(item.url)}\">источник</a>")
    return "\n".join(lines)


def format_event_alert(item: NewsItem, ev) -> str:
    """Мгновенный сигнал быстрого слоя — без LLM."""
    arrow = ARROW.get(ev.direction, "·")
    lines = [f"⚡ <b>{html.escape(ev.kind.upper())}</b> {html.escape(ev.entity)} {html.escape(ev.asset)}{arrow} "
             f"{'●' * ev.strength}",
             html.escape(ev.detail)]
    if ev.market_hint:
        lines.append("Рынок: " + html.escape(ev.market_hint))
    lines.append(f"<i>{item.source}</i> · <a href=\"{html.escape(item.url)}\">источник</a>")
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    """Шлёт во все чаты из TELEGRAM_CHAT_ID; True, если дошло хотя бы до одного."""
    return send_telegram_count(text) > 0


def send_telegram_count(text: str) -> int:
    """Сколько чатов приняли сообщение (чат, заблокировавший бота, не ломает остальные)."""
    if not enabled():
        return 0
    ok = 0
    for chat in config.TG_CHATS:
        try:
            r = requests.post(f"https://api.telegram.org/bot{config.TG_TOKEN}/sendMessage",
                              json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=10)
            ok += r.ok
        except requests.RequestException:
            pass
    return ok
