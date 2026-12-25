"""Ручной переключатель сторон для бумажных книг (15.11.2026).

Появился после трёх дней падения рынка на 10–14%. Кнопки на дашборде выключают новые лонги или новые шорты во всех
книгах сразу. Открытые позиции сопровождаются как обычно (стоп, цель, время); закрытие позиции по встречной карточке в книге
сетапов тоже остаётся, не открывается только новая сторона. Сигнал, не взятый из-за переключателя, пишется в журнал пропусков
с причиной `manual` и обычным снимком — потом можно посчитать, что было бы с такой сделкой.

Состояние хранится в `paper_meta` (ключ `dir_off`) и переживает перезапуск; сброс учёта книг его не трогает. По умолчанию
обе стороны включены — ничего не меняется, пока кнопку не нажали.
"""
from __future__ import annotations

import json
import sqlite3
import time

KEY = "dir_off"
SIDES = ("long", "short")


def side_name(side: int) -> str:
    return "long" if side > 0 else "short"


class DirectionSwitch:
    def __init__(self, db: sqlite3.Connection | None = None, log=print):
        self.db, self.log = db, log
        self.off: set[str] = set()          # выключенные стороны: 'long', 'short'
        self.since: float = 0.0             # когда состояние меняли в последний раз
        if db is not None:
            try:
                db.execute("CREATE TABLE IF NOT EXISTS paper_meta (key TEXT PRIMARY KEY, value TEXT)")
                row = db.execute("SELECT value FROM paper_meta WHERE key=?", (KEY,)).fetchone()
                if row and row[0]:
                    d = json.loads(row[0])
                    self.off = {s for s in d.get("off", []) if s in SIDES}
                    self.since = float(d.get("ts") or 0.0)
            except (sqlite3.Error, ValueError, TypeError) as e:
                self.log(f"! переключатель сторон не прочитан, обе стороны включены: {type(e).__name__}: {str(e)[:80]}")

    def blocked(self, side: int) -> bool:
        """Новые входы в эту сторону выключены вручную."""
        return side_name(side) in self.off

    def set(self, long: bool | None = None, short: bool | None = None, now: float | None = None) -> dict:
        """long/short: True — сторона включена, False — выключена, None — не менять. Возвращает новое состояние."""
        new = set(self.off)
        for name, on in (("long", long), ("short", short)):
            if on is True:
                new.discard(name)
            elif on is False:
                new.add(name)
        if new != self.off:
            self.off, self.since = new, now or time.time()
            if self.db is not None:
                self.db.execute("INSERT OR REPLACE INTO paper_meta(key, value) VALUES (?,?)",
                                (KEY, json.dumps({"off": sorted(new), "ts": self.since})))
                self.db.commit()
        return self.state()

    def state(self) -> dict:
        return {"long": "long" not in self.off, "short": "short" not in self.off, "since": self.since or None}

    def text(self) -> str:
        if not self.off:
            return "обе стороны включены"
        return " и ".join({"long": "лонги", "short": "шорты"}[s] for s in sorted(self.off)) + " выключены вручную"


# ---------- стороны по источникам мульти-бота (07.12.2026) ----------
# Стороны по источникам мульти-бота (07.12.2026). Общая кнопка выше выключает сторону во ВСЕХ книгах сразу, вместе с книгами разгона (они только в шорт); здесь
# сторона выключается у одного источника мульти-бота — ренж, сетапы, скальп, ренж-скальп. Отдельная строка LIVE_SCALP — реальный
# счёт скальпа: он повторяет сделки мульти-бота от источника «скальп», и этой строкой можно не пускать на биржу одну сторону,
# пока бумажный мульти-бот берёт обе. С 07.12 такая же строка LIVE_RSCALP — у реального счёта ренж-скальпа (источник «ренж-скальп»).
#
# Открытые позиции не трогаются. Сигнал, не взятый мульти-ботом, пишется в журнал пропусков с причиной `side_off`. Состояние
# лежит в `paper_meta` (ключ `multi_sides_off`), переживает перезапуск; по умолчанию всё включено. Если сохранённое состояние
# не читается, бумажные источники включаются целиком (как у общей кнопки), а строки реального счёта (LIVE_KEYS) — выключаются целиком:
# неизвестно, что там было выключено, и лучше не открыть настоящую сделку, чем открыть ту, которую автор запретил.
SRC_KEY = "multi_sides_off"
LIVE_SCALP = "live_scalp"
LIVE_RSCALP = "live_rscalp"   # реальный счёт ренж-скальпа: повторяет источник «ренж-скальп» (третий блок, 07.12)
LIVE_KEYS = (LIVE_SCALP, LIVE_RSCALP)
SIDE_RU = {"long": "лонги", "short": "шорты"}


class SourceSides:
    def __init__(self, db: sqlite3.Connection | None = None, sources: tuple[str, ...] = (), log=print):
        self.db, self.log = db, log
        self.sources = tuple(sources)
        self.off: dict[str, set[str]] = {s: set() for s in self.sources}     # источник → выключенные стороны
        self.since: dict[str, float] = {}                                    # источник → когда меняли в последний раз
        self.unread = False                                                  # сохранённое состояние не прочиталось
        if db is not None:
            try:
                db.execute("CREATE TABLE IF NOT EXISTS paper_meta (key TEXT PRIMARY KEY, value TEXT)")
                row = db.execute("SELECT value FROM paper_meta WHERE key=?", (SRC_KEY,)).fetchone()
                if row and row[0]:
                    d = json.loads(row[0])
                    off = {s: {x for x in v if x in SIDES} for s, v in d["off"].items() if s in self.off}
                    since = {s: float(t) for s, t in (d.get("ts") or {}).items() if s in self.off}
                    self.off.update(off)
                    self.since = since
            except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as e:
                self.unread = True
                self.off = {s: (set(SIDES) if s in LIVE_KEYS else set()) for s in self.sources}
                self.since = {}
                self.log(f"! стороны по источникам не прочитаны ({type(e).__name__}: {str(e)[:80]}): у бумажных источников включены обе, "
                         + ("у блоков реального счёта обе ВЫКЛЮЧЕНЫ — включите кнопками на дашборде" if any(k in self.off for k in LIVE_KEYS) else "реального счёта в списке нет"))

    def blocked(self, source: str, side: int) -> bool:
        """Новые входы этого источника в эту сторону выключены. Неизвестный источник не выключен."""
        return side_name(side) in self.off.get(source, ())

    def set(self, source: str, long: bool | None = None, short: bool | None = None, now: float | None = None) -> dict:
        """long/short: True — включить, False — выключить, None — не менять. Возвращает новое состояние источника."""
        if source not in self.off:
            raise KeyError(source)
        new = set(self.off[source])
        for name, on in (("long", long), ("short", short)):
            if on is True:
                new.discard(name)
            elif on is False:
                new.add(name)
        if new != self.off[source]:
            self.off[source] = new
            self.since[source] = now or time.time()
            if self.db is not None:
                self.db.execute("INSERT OR REPLACE INTO paper_meta(key, value) VALUES (?,?)",
                                (SRC_KEY, json.dumps({"off": {s: sorted(v) for s, v in self.off.items()}, "ts": self.since})))
                self.db.commit()
            self.unread = False
        return self.state()[source]

    def state(self) -> dict:
        return {s: {"long": "long" not in self.off[s], "short": "short" not in self.off[s], "since": self.since.get(s)} for s in self.sources}

    def any_off(self) -> bool:
        return any(self.off.values())

    def text(self, names: dict[str, str] | None = None) -> str:
        parts = [f"{(names or {}).get(s, s)} — {' и '.join(SIDE_RU[x] for x in sorted(self.off[s]))} выключены" for s in self.sources if self.off[s]]
        return "; ".join(parts) or "все стороны включены"
