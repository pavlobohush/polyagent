"""Режим рынка для снимка сделки (17.11.2026): режим пишется в каждую сделку, чтобы потом оценивать книги
по режимам.

Модель — скрытая марковская модель с тремя режимами по 4-часовым свечам BTC (отчёт reports/2026-11-11-analiz.md, раздел 54;
обучение — reports/2026-11-11-scripts/h1_hmm.py day, параметры — regime_params.json рядом). Признаки бара: доходность за
последние 24 часа (6 баров) и средняя лог-ширина этих баров. Режимы: «падение» (down) — сутки вниз и бурно, «вяло» (flat),
«тихо» (calm). Режим считается прямым проходом по тем барам, которые уже закрылись, — то есть так, как его было бы видно в
момент входа, без заглядывания вперёд.

Важно: модель описывает рынок, но не предсказывает направление (раздел 54: что альты сделают за следующие сутки, режим не
говорит, знак меняется между частями года). Поэтому режим — только метка в снимке, на входы он не влияет.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

PARAMS_PATH = Path(__file__).with_name("regime_params.json")
HOUR = 3600


class Regime:
    def __init__(self, path: Path = PARAMS_PATH):
        p = json.loads(Path(path).read_text(encoding="utf-8"))
        self.bar = int(p["bar_s"])
        self.win = int(p["window_bars"])
        self.codes, self.names = list(p["codes"]), list(p["names"])
        self.A = np.array(p["A"], float)
        self.mu, self.var = np.array(p["mu"], float), np.array(p["var"], float)
        self.mu0, self.sd0 = np.array(p["mu0"], float), np.array(p["sd0"], float)
        # старт прохода — стационарное распределение цепи, а не начальное состояние обучающего отрезка
        w, v = np.linalg.eig(self.A.T)
        st = np.real(v[:, np.argmin(np.abs(w - 1.0))])
        self.start = st / st.sum()
        self._cache: tuple | None = None

    def bars4(self, bars, now: float) -> list[tuple]:
        """Закрытые 4-часовые бары (начало, открытие, хай, лой, закрытие) из закрытых часовых свечей; бар — только полный."""
        groups: dict[int, list] = {}
        for b in bars or []:
            if b.ts + HOUR > now:                    # незакрытый час
                continue
            groups.setdefault(int(b.ts) // self.bar * self.bar, []).append(b)
        out = []
        for k in sorted(groups):
            g = sorted(groups[k], key=lambda b: b.ts)
            if len(g) == self.bar // HOUR and k + self.bar <= now:
                out.append((k, g[0].o, max(b.h for b in g), min(b.l for b in g), g[-1].c))
        return out

    def current(self, bars, now: float) -> dict | None:
        """{'code', 'name', 'p', 'bar_ts'} — режим на закрытии последнего полного 4-часового бара; None — истории мало."""
        b4 = self.bars4(bars, now)
        if len(b4) < self.win + 6:
            return None
        key = (b4[0][0], b4[-1][0], len(b4), b4[-1][4], b4[-1][2], b4[-1][3])   # время и цены последнего бара: другой ряд — другой ключ
        if self._cache and self._cache[0] == key:
            return self._cache[1]
        try:
            r = np.array([math.log(c / o) for _, o, h, l, c in b4])
            w = np.array([math.log(math.log(h / l) + 1e-5) for _, o, h, l, c in b4])
        except (ValueError, ZeroDivisionError):
            return None
        cs = np.cumsum(r)
        r24 = cs[self.win - 1:] - np.concatenate(([0.0], cs[:-self.win]))
        w24 = np.convolve(w, np.ones(self.win) / self.win, "valid")
        X = (np.column_stack([r24, w24]) - self.mu0) / self.sd0
        lb = -0.5 * (np.log(2 * np.pi * self.var)[None, :, :] + (X[:, None, :] - self.mu[None]) ** 2 / self.var[None]).sum(axis=2)
        a = self.start.copy()
        for t in range(len(X)):
            a = (a @ self.A if t else a) * np.exp(lb[t] - lb[t].max())
            a = a / a.sum()
        k = int(np.argmax(a))
        res = {"code": self.codes[k], "name": self.names[k], "p": round(float(a[k]), 3), "bar_ts": int(b4[-1][0] + self.bar)}
        self._cache = (key, res)
        return res


_default: Regime | None = None


def current(bars, now: float) -> dict | None:
    """Режим по часовым свечам BTC (общая модель на процесс). Ошибка — None: снимок сделки не должен ломаться."""
    global _default
    try:
        if _default is None:
            _default = Regime()
        return _default.current(bars, now)
    except Exception:
        return None
