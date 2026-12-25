"""Модель: по признакам ситуации предсказать направление и ход за сутки относительно рынка.

Классификатор: P(избыток над рынком за 24 ч > 0) — направление НЕ зависит от рукописного уклона сетапа, модель сама
решает, вверх или вниз. Регрессор: ожидаемый избыток. Проверка walk-forward: учимся на всём, что было до месяца,
проверяем на нём, сдвигаемся дальше. Все цифры в отчёте — только из таких out-of-sample предсказаний.
"""
import json
import math
import pickle
import time
from collections import defaultdict
from pathlib import Path
from statistics import mean, pstdev

import numpy as np

from .dataset import CONTEXT_KEYS, FACTOR_KEYS, SETUP_NAMES, Sample

FEATURES = FACTOR_KEYS + CONTEXT_KEYS + ["score", "bias"] + [f"setup:{n}" for n in SETUP_NAMES]
DAY = 86400
TARGETS = {
    "ex24": lambda s: s.ex24,                                   # избыток над рынком за сутки (по умолчанию)
    "r4": lambda s: s.r4,                                       # сырой ход за 4 ч
    "r12": lambda s: s.r12,
    "r24": lambda s: s.r24,
    "r48": lambda s: s.r48,
    "asym": lambda s: None if s.mfe24 is None or s.mae24 is None else s.mfe24 + s.mae24,   # лучший ход вверх минус худший вниз
}
# предохранитель: модель идёт на карточки, только если на walk-forward она что-то предсказывает
MIN_AUC, MIN_T = 0.53, 2.0


def vector(features: dict, name: str) -> list[float]:
    row = [float(features.get(k, 0.0)) for k in FACTOR_KEYS + CONTEXT_KEYS + ["score", "bias"]]
    row += [1.0 if name == n else 0.0 for n in SETUP_NAMES]
    return row


def matrix(samples: list[Sample], target: str = "ex24") -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    X = np.array([vector(s.features, s.name) for s in samples], dtype=float)
    y = np.array([TARGETS[target](s) for s in samples], dtype=float)
    ts = np.array([s.ts for s in samples], dtype=float)
    return X, y, ts


def with_target(samples: list[Sample], target: str) -> list[Sample]:
    """Только строки, у которых есть метка для этой цели."""
    f = TARGETS[target]
    return [s for s in samples if f(s) is not None]


def _models(seed: int = 0):
    from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
    clf = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=40,
                                         l2_regularization=1.0, early_stopping=True, validation_fraction=0.15, random_state=seed)
    reg = HistGradientBoostingRegressor(loss="absolute_error", max_iter=300, learning_rate=0.05, max_leaf_nodes=15,
                                        min_samples_leaf=40, l2_regularization=1.0, early_stopping=True, validation_fraction=0.15,
                                        random_state=seed)
    return clf, reg


def walk_forward(samples: list[Sample], test_days: int = 30, min_train_days: int = 120, log=print, target: str = "ex24") -> dict:
    """Out-of-sample предсказания для каждой ситуации после первых min_train_days. Возвращает отчёт."""
    samples = sorted(with_target(samples, target), key=lambda s: s.ts)
    X, y, ts = matrix(samples, target)
    t0, t1 = ts.min(), ts.max()
    preds = np.full(len(samples), np.nan)
    exp = np.full(len(samples), np.nan)
    cut = t0 + min_train_days * DAY
    folds = 0
    while cut < t1:
        train = ts < cut - DAY            # зазор в сутки: метка r24 последних обучающих строк не заглядывает в тест
        test = (ts >= cut) & (ts < cut + test_days * DAY)
        if test.sum() and train.sum() >= 200 and len(set((y[train] > 0).tolist())) == 2:
            clf, reg = _models(folds)
            clf.fit(X[train], (y[train] > 0).astype(int))
            reg.fit(X[train], np.clip(y[train], -0.3, 0.3))
            preds[test] = clf.predict_proba(X[test])[:, 1]
            exp[test] = reg.predict(X[test])
            folds += 1
            log(f"  fold {folds}: обучение {int(train.sum())} строк, тест {int(test.sum())} ({time.strftime('%d.%m', time.gmtime(cut))}–)")
        cut += test_days * DAY
    r = evaluate(samples, preds, exp, folds, target)
    r["target"] = target
    return r


def evaluate(samples: list[Sample], p_up: np.ndarray, exp: np.ndarray, folds: int, target: str = "ex24") -> dict:
    from sklearn.metrics import brier_score_loss, roc_auc_score
    m = ~np.isnan(p_up)
    S = [s for s, ok in zip(samples, m) if ok]
    p, e = p_up[m], exp[m]
    y = np.array([TARGETS[target](s) for s in S], dtype=float)
    yb = (y > 0).astype(int)
    out = {"folds": folds, "n": int(m.sum()), "n_total": len(samples), "target": target}
    if m.sum() < 50 or len(set(yb.tolist())) < 2:
        out["note"] = "мало out-of-sample строк для оценки"
        return out
    out["auc"] = float(roc_auc_score(yb, p))
    out["brier"] = float(brier_score_loss(yb, p))
    out["base_rate_up"] = float(yb.mean())
    # калибровка по децилям вероятности
    order = np.argsort(p)
    cal = []
    for chunk in np.array_split(order, 10):
        cal.append({"p_mean": float(p[chunk].mean()), "up_rate": float(yb[chunk].mean()), "ex24_mean": float(y[chunk].mean()), "n": int(len(chunk))})
    out["calibration"] = cal

    def strat(mask, direction) -> dict:
        """Средний избыток в сторону direction (+1/-1) по строкам mask, t-статистика."""
        if mask.sum() == 0:
            return {"n": 0}
        r = y[mask] * direction[mask]
        sd = pstdev(r.tolist()) if len(r) > 1 else 0.0
        return {"n": int(mask.sum()), "mean": float(r.mean()), "hit": float((r > 0).mean()),
                "t": float(r.mean() / (sd / math.sqrt(len(r)))) if sd > 0 else 0.0}

    hand = np.array([s.bias for s in S], dtype=float)
    model_dir = np.where(p >= 0.5, 1.0, -1.0)
    conf = np.abs(p - 0.5)
    out["hand_bias"] = strat(hand != 0, hand)                    # рукописный уклон сетапа
    out["model_all"] = strat(np.ones(len(S), bool), model_dir)   # направление модели всегда
    out["model_conf60"] = strat(conf >= 0.10, model_dir)         # уверенность ≥ 60/40
    out["model_conf65"] = strat(conf >= 0.15, model_dir)
    out["agree"] = strat((hand != 0) & (hand == model_dir), model_dir)       # модель согласна с карточкой
    out["disagree_model"] = strat((hand != 0) & (hand != model_dir), model_dir)   # не согласна — кто прав?
    # редкие, но сильные ситуации: не «угадать каждое движение», а взять 1 из 100
    tails = {}
    for q in (0.01, 0.02, 0.05, 0.10):
        thr = float(np.quantile(conf, 1 - q))
        tails[f"модель топ {q * 100:g}% по уверенности"] = strat(conf >= thr, model_dir)
    scores = np.array([s.score for s in S], dtype=float)
    for lo in (6, 7, 8, 9):
        tails[f"карточка балл ≥ {lo:g}"] = strat((scores >= lo) & (hand != 0), hand)
    tails["балл ≥ 7 и модель согласна"] = strat((scores >= 7) & (hand != 0) & (hand == model_dir), hand)
    tails["балл ≥ 7, модель согласна и уверена ≥60%"] = strat((scores >= 7) & (hand != 0) & (hand == model_dir) & (conf >= 0.10), hand)
    out["tails"] = tails
    by_name = {}
    names = np.array([s.name for s in S])
    for n in sorted(set(names.tolist())):
        mk = names == n
        by_name[n] = {"hand": strat(mk & (hand != 0), hand), "model": strat(mk & (conf >= 0.10), model_dir)}
    out["by_setup"] = by_name
    months = defaultdict(list)
    for s, pp, yy in zip(S, p, y):
        months[time.strftime("%Y-%m", time.gmtime(s.ts))].append((yy if pp >= 0.5 else -yy))
    out["by_month"] = {k: {"n": len(v), "mean": float(mean(float(x) for x in v)), "hit": sum(1 for x in v if x > 0) / len(v)}
                       for k, v in sorted(months.items())}
    imp = feature_importance(S, y, target=target)
    out["top_features"] = imp[:15]
    out["usable"] = usable(out)
    return out


def usable(r: dict) -> bool:
    """Годится ли модель для карточек: AUC и избыток при уверенности ≥60% должны быть доказаны out-of-sample."""
    c = r.get("model_conf60") or {}
    return bool(r.get("auc", 0) >= MIN_AUC and c.get("n", 0) >= 200 and c.get("mean", 0) > 0 and c.get("t", 0) >= MIN_T)


def feature_importance(S: list[Sample], y: np.ndarray, n_repeats: int = 3, target: str = "ex24") -> list[tuple[str, float]]:
    """Перестановочная важность на последней трети (быстрая, грубая — для ориентира, не для выводов)."""
    from sklearn.inspection import permutation_importance
    X, _, _ = matrix(S, target)
    cut = int(len(S) * 2 / 3)
    if cut < 200 or len(S) - cut < 100:
        return []
    clf, _ = _models(0)
    clf.fit(X[:cut], (y[:cut] > 0).astype(int))
    r = permutation_importance(clf, X[cut:], (y[cut:] > 0).astype(int), n_repeats=n_repeats, random_state=0, scoring="roc_auc")
    pairs = sorted(zip(FEATURES, r.importances_mean.tolist()), key=lambda kv: -kv[1])
    return [(k, round(v, 4)) for k, v in pairs if v > 0]


# ---------- финальная модель ----------

def train_final(samples: list[Sample], path: Path | str, report: dict | None = None, target: str = "ex24") -> dict:
    samples = with_target(samples, target)
    X, y, ts = matrix(samples, target)
    clf, reg = _models(0)
    clf.fit(X, (y > 0).astype(int))
    reg.fit(X, np.clip(y, -0.3, 0.3))
    meta = {"trained_at": time.time(), "n": len(samples), "first": float(ts.min()), "last": float(ts.max()), "target": target,
            "features": FEATURES, "usable": usable(report) if report else False,
            "oos": {k: report.get(k) for k in ("auc", "brier", "n", "folds", "model_conf60", "hand_bias")} if report else None}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        pickle.dump({"clf": clf, "reg": reg, "meta": meta}, f)
    return meta


class Model:
    """Загруженная модель для живого сканера: p_up и ожидаемый избыток за сутки."""

    def __init__(self, path: Path | str):
        with open(path, "rb") as f:
            d = pickle.load(f)
        self.clf, self.reg, self.meta = d["clf"], d["reg"], d["meta"]

    def predict(self, features: dict, name: str) -> dict:
        x = np.array([vector(features, name)])
        p = float(self.clf.predict_proba(x)[0, 1])
        e = float(self.reg.predict(x)[0])
        return {"p_up": p, "exp24": e, "dir": 1 if p >= 0.5 else -1, "conf": abs(p - 0.5) * 2}


def load_model(path: Path | str, force: bool = False, log=None) -> Model | None:
    """Модель без доказанного out-of-sample качества на карточки не идёт (LEARN_MODEL_FORCE=1 — всё равно показать)."""
    import os
    p = Path(path)
    if not p.exists():
        return None
    try:
        m = Model(p)
    except Exception:
        return None
    if not (force or os.environ.get("LEARN_MODEL_FORCE") == "1") and not m.meta.get("usable"):
        if log:
            oos = m.meta.get("oos") or {}
            log(f"модель {p.name} не прошла предохранитель (AUC {oos.get('auc', 0):.3f} < {MIN_AUC} или нет избытка) — на карточках не показывается")
        return None
    return m


# ---------- отчёт ----------

def fmt_strat(s: dict) -> str:
    if not s or not s.get("n"):
        return "n=0"
    return f"n={s['n']}, {s['mean'] * 100:+.2f}%/сутки сверх рынка, попад. {s['hit'] * 100:.0f}%, t {s['t']:.1f}"


def print_report(r: dict, log=print) -> None:
    if r.get("note"):
        log(r["note"])
        return
    log(f"цель {r.get('target', 'ex24')} · walk-forward: {r['folds']} окон, оценено {r['n']} из {r['n_total']} ситуаций; AUC {r['auc']:.3f} "
        f"(0.5 = монетка), Brier {r['brier']:.3f}, доля «вверх» {r['base_rate_up'] * 100:.0f}% · "
        f"{'ГОДИТСЯ для карточек' if r.get('usable') else 'для карточек НЕ годится (предохранитель AUC ≥ ' + str(MIN_AUC) + ', t ≥ ' + str(MIN_T) + ')'}")
    log(f"  рукописный уклон карточек:        {fmt_strat(r['hand_bias'])}")
    log(f"  направление модели, все:          {fmt_strat(r['model_all'])}")
    log(f"  модель уверена ≥60%:              {fmt_strat(r['model_conf60'])}")
    log(f"  модель уверена ≥65%:              {fmt_strat(r['model_conf65'])}")
    log(f"  модель согласна с карточкой:      {fmt_strat(r['agree'])}")
    log(f"  модель против карточки (её сторона): {fmt_strat(r['disagree_model'])}")
    log("  редкие ситуации (хвосты):")
    for k, v in (r.get("tails") or {}).items():
        log(f"    {k:<48} {fmt_strat(v)}")
    log("  калибровка (дециль вероятности → доля «вверх» по факту):")
    for c in r["calibration"]:
        log(f"    p≈{c['p_mean']:.2f} → вверх {c['up_rate'] * 100:.0f}%, избыток {c['ex24_mean'] * 100:+.2f}% (n={c['n']})")
    log("  по сетапам (карточка | модель ≥60%):")
    for n, v in sorted(r["by_setup"].items(), key=lambda kv: -(kv[1]["hand"].get("n", 0) + kv[1]["model"].get("n", 0))):
        log(f"    {n:<30} {fmt_strat(v['hand']):<60} | {fmt_strat(v['model'])}")
    log("  по месяцам (направление модели):")
    for k, v in r["by_month"].items():
        log(f"    {k}: n={v['n']}, {v['mean'] * 100:+.2f}%, попад. {v['hit'] * 100:.0f}%")
    if r.get("top_features"):
        log("  важнейшие признаки: " + ", ".join(f"{k} {v:+.3f}" for k, v in r["top_features"]))


def save_report(r: dict, path: Path | str) -> None:
    Path(path).write_text(json.dumps(r, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
