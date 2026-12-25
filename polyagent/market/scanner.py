"""Сканер всей альты на Bybit: всплески цены и OI, боковики, алерты.

Быстрый контур: раз в MARKET_TICK_SEC снимок всех тикеров → поминутная история цены и OI по каждому символу →
метрики (доходность за 5/15/60 мин, z-score к часовой волатильности, изменение OI) → всплески и зоны боковиков.
Медленный контур (поток): раз в MARKET_RANGE_CYCLE секунд пересчёт боковиков по часовым свечам.
"""
import json
import math
import queue
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass

from .. import config
from ..lockdb import LockedDB
from ..news.notify import enabled as tg_enabled, send_telegram
from .bybit import Bar, Bybit, Ticker
from .paper import PaperTrader, Params as RangeParams, good_range
from .direction import LIVE_RSCALP as SIDES_LIVE_RSCALP, LIVE_SCALP as SIDES_LIVE_SCALP, DirectionSwitch, SourceSides
from .journal import Journal, edge_stats, shape_stats
from .paper_archive import REQUEST as PAPER_RESET_REQUEST, archive_and_reset, reset_since
from .funding_fix import REQUEST as FUNDING_FIX_REQUEST, apply_fix as apply_funding_fix
from .ctx_patch import REQUEST as CTX_PATCH_REQUEST, apply_patch as apply_ctx_patch
from .multibot import SOURCES as MULTI_SOURCES, MultiBot, load_filters
from .paper_scalp import PaperScalp, ScalpParams
from .paper_setups import PaperSetups, SetupParams
from .pump_fade import PumpFade, PumpParams, atr_reading, measure as pump_measure
from .range_scalp import EdgeParams, EdgeSweeps, ShapeParams, edge_shape, shape_text
from ..learn.dataset import make_features
from ..learn.marks import Marks
from ..learn.reviews import STEP as REVIEW_STEP, Reviews, bars_until, merge_queue
from ..learn.paths import atr as atr14
from ..learn.model import load_model
from .ranges import Range, detect_range
from .setups import Inputs, Setup, compute_factors, find_setups, level_refs
from .spike_fade import SpikeFade, SpikeParams
from .liq_pump import FLOW_DB, LiqPump, LiqPumpLog, LiqPumpParams, liq_sums, was_hot
from .live_pump import LiveBook, LiveParams, tg_owner

MINUTE = 60
LIQP_CONFIRM_S = 15.0   # книга «разгон с ликвидациями»: ответ биржи со свечами ждём столько секунд — позже цена входа уже не та


@dataclass
class Sample:
    ts: float
    price: float
    oi: float


def merge_bars(bars: list[Bar], fresh: list[Bar]) -> list[Bar]:
    """Свежие свечи (по времени начала) заменяют старые того же часа и добавляются в конец."""
    by_ts = {int(b.ts): b for b in bars}
    for b in fresh:
        by_ts[int(b.ts)] = b
    return [by_ts[k] for k in sorted(by_ts)]


class SymbolState:
    def __init__(self, symbol: str):
        self.symbol = symbol
        self.minutes: deque[Sample] = deque(maxlen=180)   # 3 часа поминутных точек
        self.minute_key: int | None = None
        self.last: Ticker | None = None
        self.range: Range | None = None
        self.range_ts: float = 0
        self.bars: list[Bar] = []           # часовые свечи с последнего медленного цикла
        self.oi_hist: list[tuple[float, float]] = []
        self.buy_ratio: float | None = None
        self.setups: list[Setup] = []
        self.setups_ts: float = 0
        self.zone: str | None = None        # последняя зона — алерт только на переходе
        self.spike_ts: float = 0
        self.spike: dict = {}
        self.alert_ts: dict[str, float] = {}
        self.levels: list[tuple[int, float, float]] = []   # старшие уровни (дней, хай, лой) с последнего медленного цикла
        self.poke: dict[tuple[str, int], float] = {}       # прокол уровня по тику: (hi|lo, дней) → когда
        self.fast_ts: float = 0.0                          # последний быстрый пересчёт карточек

    def add(self, t: Ticker) -> None:
        self.last = t
        key = int(t.ts // MINUTE)
        s = Sample(t.ts, t.last, t.oi)
        if self.minute_key != key:
            self.minutes.append(s)
            self.minute_key = key
        else:
            self.minutes[-1] = s

    def back(self, minutes: int) -> Sample | None:
        """Точка примерно `minutes` назад; None, если истории меньше."""
        if len(self.minutes) < 2:
            return None
        target = self.minutes[-1].ts - minutes * MINUTE
        if self.minutes[0].ts > target + MINUTE:
            return None
        for s in reversed(self.minutes):
            if s.ts <= target + MINUTE / 2:
                return s
        return None

    def ret(self, minutes: int) -> float | None:
        s = self.back(minutes)
        return self.last.last / s.price - 1 if s and s.price else None

    def ret_strict(self, minutes: int, slack_min: float = 3.0) -> float | None:
        """Как ret, но None, если точка «minutes назад» старее срока больше чем на slack_min минут. После простоя (сон ноутбука,
        обрыв сети) в поминутной истории дыра, и ret сравнивает цену с последней точкой до дыры — ход за несколько часов
        выдаёт за ход за час. Там, где по этому ходу пишется журнал, такая оценка хуже, чем её отсутствие."""
        s = self.back(minutes)
        if not s or not s.price or self.last is None:
            return None
        if self.minutes[-1].ts - s.ts > (minutes + slack_min) * MINUTE:
            return None
        return self.last.last / s.price - 1

    def oi_change(self, minutes: int) -> float | None:
        s = self.back(minutes)
        return self.last.oi / s.oi - 1 if s and s.oi else None

    def vol1(self) -> float | None:
        """Стандартное отклонение поминутной доходности за час ДО последних 5 минут (нужно ≥ 30 точек).
        Последние минуты исключены, иначе сам всплеск завышает «нормальную» волатильность."""
        pts = list(self.minutes)[-66:-5]
        if len(pts) < 31:
            return None
        rets = [pts[i].price / pts[i - 1].price - 1 for i in range(1, len(pts)) if pts[i - 1].price]
        if len(rets) < 30:
            return None
        m = sum(rets) / len(rets)
        return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))

    def metrics(self) -> dict:
        t = self.last
        r5, r15, r60 = self.ret(5), self.ret(15), self.ret(60)
        if r60 is None and t.prev1h:
            r60 = t.last / t.prev1h - 1   # из тикера, пока своей истории нет
        v1 = self.vol1()
        z5 = r5 / (v1 * math.sqrt(5)) if (r5 is not None and v1) else None
        return {"price": t.last, "r5": r5, "r15": r15, "r60": r60, "pct24": t.pct24h,
                "o5": self.oi_change(5), "o15": self.oi_change(15), "o60": self.oi_change(60),
                "oi_usd": t.oi_value, "turnover": t.turnover24h, "funding": t.funding, "z5": z5,
                "history_min": len(self.minutes)}


def spike_kind(m: dict) -> str | None:
    """price / oi / price+oi или None."""
    z, r5, r15, o15, o60 = m["z5"], m["r5"], m["r15"], m["o15"], m["o60"]
    price = (z is not None and abs(z) >= config.MARKET_Z5 and abs(r5) >= config.MARKET_R5) or \
            (r15 is not None and abs(r15) >= config.MARKET_R15)
    oi = (o15 is not None and abs(o15) >= config.MARKET_OI15) or (o60 is not None and abs(o60) >= config.MARKET_OI60)
    if price and oi:
        return "price+oi"
    return "price" if price else "oi" if oi else None


def activity_score(m: dict) -> float:
    z = abs(m["z5"] or 0)
    r = abs(m["r15"] or 0) / config.MARKET_R15 * 4
    o = abs(m["o15"] or 0) / config.MARKET_OI15 * 2
    return round(max(z, r) + o, 1)


def pct(x: float | None, digits: int = 1) -> str:
    return "—" if x is None else f"{x * 100:+.{digits}f}%"


class Scanner:
    paper_multi: MultiBot | None = None     # мульти-бот: сигналы четырёх книг со своим набором фильтров (18.11)
    wick_stats: dict | None = None          # проверка фитилей по минуткам (18.11): счётчики для дашборда; None — выключена
    paper_spike: PaperScalp | None = None   # значения по умолчанию на классе: тесты собирают сканер без __init__
    spike: SpikeFade | None = None
    paper_liqp: PaperScalp | None = None    # «разгон с ликвидациями лонгов»: проверка вперёд находки 01.12 (liq_pump.py)
    liqp: LiqPump | None = None
    liqp_log: LiqPumpLog | None = None      # журнал всех разгонов, помеченных и нет, с исходами
    _liqp_todo: queue.Queue | None = None   # начала разгона, которые ждут подтверждения по свечам биржи (liqp_worker)
    live: LiveBook | None = None            # реальный счёт для книг разгона и всплеска (24.11): пробный или боевой
    live_scalp: LiveBook | None = None      # реальный счёт для скальпа мульти-бота (24.11): свои таблицы и кнопка режим
    live_rscalp: LiveBook | None = None     # реальный счёт для ренж-скальпа мульти-бота (07.12): третий блок, свои таблицы и кнопка
    direction: DirectionSwitch | None = None   # ручной переключатель сторон: кнопки «лонги» и «шорты» на дашборде (15.11)
    multi_sides: SourceSides | None = None     # стороны по источникам мульти-бота и у реального счёта скальпа (07.12)

    def __init__(self, api: Bybit | None = None, telegram: bool = True, log=print, paper: bool = True):
        self.api = api or Bybit()
        self.telegram = telegram
        self.log = log
        self.paper: PaperTrader | None = None
        self.paper_setups: PaperSetups | None = None
        self.paper_scalp: PaperScalp | None = None
        self.paper_rscalp: PaperScalp | None = None     # ренж-скальп: вход на снятии у края коридора (11.11)
        self.edge_sweeps: EdgeSweeps | None = None
        self.paper_pump: PaperScalp | None = None       # «разгон тихой монеты»: шорт после разгона на аномальном объёме (11.11)
        self.pump: PumpFade | None = None
        self.paper_spike: PaperScalp | None = None      # «всплеск часа»: ранний вход в тот же разгон по обороту последнего часа (12.11)
        self.spike: SpikeFade | None = None
        self.paper_liqp: PaperScalp | None = None       # «разгон с ликвидациями лонгов»: проверка вперёд находки 01.12
        self.liqp: LiqPump | None = None
        self.liqp_log: LiqPumpLog | None = None
        self._watch_saved: dict[str, float] = {}        # кандидаты, записанные в базу: символ → до какого времени (пишем не чаще раза в 5 минут)
        self._watch_restored: dict[str, dict] = {}      # что детектор видел у кандидата до перезапуска (для таблицы кандидатов)
        self.tradfi: set[str] = set()                   # токены акций и сырья (по разметке Bybit) — книга разгона их не берёт
        self.tradfi_ts = 0.0
        self.paper_since: float | None = None   # с какого момента идёт учёт бумажных книг (последний сброс)
        self._missing: dict[str, float] = {}   # монета с открытой бумажной позицией → когда пропала из тикеров (делистинг)
        self.flows: dict[str, object] = {}   # коллекторы ленты/стакана по биржам: binance_fut (если включён), binance_spot (основной), bybit
        self.flow_pins: dict[str, float] = {}   # «следить в стакане» по кнопке: символ → до какого времени
        self.pump_pins: dict[str, tuple[float, str]] = {}   # стакан монет разгона: символ → (до какого времени, «кандидат» | «сделка»)
        self._pump_todo: list[tuple] = []       # «дела» разгона, которые ещё не дошли до сборщиков: (символ, t0, t1)
        self._flow_dirty = False                # набор закреплённых монет изменился — пересмотреть подписки, не дожидаясь медленного цикла
        self._fast_q: queue.Queue = queue.Queue()   # монеты на немедленный пересчёт карточек (снят хай/лой по тику)
        self.setups_lock = threading.Lock()         # карточки одной монеты считает один поток за раз (медленный цикл или быстрый)
        self.marks = Marks(config.LEARN_DIR / "marks.db")
        self.reviews = Reviews(config.LEARN_DIR / "reviews.db")          # тренажёр разбора сделок (09.11)
        self._review_bars_cache: dict[tuple, list] = {}
        self._review_left = (0.0, 0)
        self.model_path = config.LEARN_DIR / "model.pkl"
        self.model = load_model(self.model_path, log=self.log)
        self.model_mtime = self.model_path.stat().st_mtime if self.model_path.exists() else 0.0
        self.model_checked = time.time()
        self.symbols: dict[str, SymbolState] = {}
        self.lock = threading.Lock()
        self.alerts: deque[dict] = deque(maxlen=200)
        self.started = time.time()
        self.ticks = 0
        self.errors = 0
        self.range_cycle_ts = 0.0
        self.range_progress = (0, 0)
        self.db = LockedDB(sqlite3.connect(str(config.MARKET_DB), check_same_thread=False))   # его трогают тик, медленный и быстрый потоки, коллекторы ленты, HTTP
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, kind TEXT,
                detail TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS ranges (symbol TEXT PRIMARY KEY, lo REAL, hi REAL, bars INTEGER, top INTEGER,
                bot INTEGER, drift REAL, updated REAL, price REAL, pos REAL, zone TEXT);
            CREATE TABLE IF NOT EXISTS setups (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, name TEXT, bias INTEGER,
                score REAL, factors TEXT, price REAL, first_ts REAL, last_ts REAL, last_price REAL, active INTEGER DEFAULT 1,
                tg_ts REAL);
            CREATE TABLE IF NOT EXISTS pump_watch (symbol TEXT PRIMARY KEY, until REAL, info TEXT);""")
        if "tg_ts" not in [c[1] for c in self.db.execute("PRAGMA table_info(setups)")]:   # база со старой схемы
            self.db.execute("ALTER TABLE setups ADD COLUMN tg_ts REAL")
        for r in self.db.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 100"):
            self.alerts.appendleft({"ts": r[1], "symbol": r[2], "kind": r[3], "detail": r[4]})
        # Кулдауны алертов переживают рестарт (11.11). Память «этот алерт уже был» жила только в процессе: после перезапуска
        # карточка, сработавшая пару часов назад и успевшая погаснуть, срабатывала заново — повторное сообщение в Telegram и
        # повторный вход бумажных ботов по старому событию (так скальп-бот сразу после рестарта вошёл в INIT, TRUMP и DASH).
        horizon = max(config.SETUP_COOLDOWN, config.MARKET_ZONE_COOLDOWN, config.MARKET_SPIKE_COOLDOWN)
        self._alert_seed: dict[str, dict[str, float]] = {}
        for sym, kind, ts in self.db.execute("SELECT symbol, kind, MAX(ts) FROM alerts WHERE ts > ? AND kind NOT LIKE 'flow:%' GROUP BY symbol, kind",
                                             (time.time() - horizon,)):
            self._alert_seed.setdefault(sym, {})[kind] = ts
        self._reconciled: set[str] = set()   # монеты, чьи бумажные позиции после рестарта уже сверены с живыми карточками
        # активные сетапы с прошлого запуска: (symbol, name) → строка
        self.setup_rows: dict[tuple[str, str], dict] = {
            (r[1], r[2]): {"id": r[0], "first_ts": r[7], "first_price": r[6], "score": r[4], "tg_ts": r[8], "bias": r[3]}
            for r in self.db.execute("SELECT id, symbol, name, bias, score, factors, price, first_ts, tg_ts FROM setups WHERE active=1")}
        if paper:
            self._paper_reset_if_requested()     # до загрузки книг: архив и учёт с чистого листа, если об этом попросили
            self._funding_fix_if_requested()     # и правка записанного фандинга по истории биржи (22.11: часы отставали)
            self._ctx_patch_if_requested()       # и дозапись меток в снимки прошлых сделок (23.11: форма входа ренж-скальпа)
            self.paper_since = reset_since(self.db)
            notify = (lambda text: send_telegram(text)) if (telegram and config.PAPER_TELEGRAM and tg_enabled()) else None
            # журнал признаков входа: снимок в каждую сделку и пропуск (11.11, «совпадение факторов»)
            self.journal = Journal(self.db, lambda s: self.symbols.get(s), log=self.log)
            self.paper = PaperTrader(self.db, p=RangeParams(tp_pos=config.PAPER_TP_POS, range_gone_exit=config.PAPER_RANGE_GONE_EXIT,
                                                    max_run=config.PAPER_MAX_RUN, max_stop=config.PAPER_MAX_STOP, pressed_long=config.PAPER_PRESSED_LONG,
                                                    pressed_short=config.PAPER_PRESSED_SHORT, need_card_long=config.PAPER_NEED_CARD_LONG),
                                     notional=config.PAPER_NOTIONAL,
                                     max_positions=config.PAPER_MAX_POSITIONS, log=self.log, notify=notify,
                                     min_turnover=config.PAPER_MIN_TURNOVER,
                                     risk_usd=config.PAPER_RISK_USD, max_notional=config.PAPER_MAX_NOTIONAL, journal=self.journal)
            notify_s = (lambda text: send_telegram(text)) if (telegram and config.PAPER_SETUP_TELEGRAM and tg_enabled()) else None
            self.paper_setups = PaperSetups(
                self.db, SetupParams(hold_h=config.PAPER_SETUP_HOLD_H, stop=config.PAPER_SETUP_STOP, stop_atr=config.PAPER_SETUP_STOP_ATR,
                                     tp=config.PAPER_SETUP_TP, max_positions=config.PAPER_SETUP_MAX_POSITIONS, min_score=config.SETUP_TG_MIN_SCORE,
                                     reverse=config.PAPER_SETUP_REVERSE, flip_cooldown_h=config.PAPER_SETUP_FLIP_COOLDOWN_H,
                                     stop_mode=config.PAPER_SETUP_STOP_MODE, struct_h=config.PAPER_SETUP_STRUCT_H,
                                     struct_buffer=config.PAPER_SETUP_STRUCT_BUFFER, stop_min_atr=config.PAPER_SETUP_STOP_MIN_ATR,
                                     stop_max_atr=config.PAPER_SETUP_STOP_MAX_ATR,
                                     tp_atr=config.PAPER_SETUP_TP_ATR, lock_atr=config.PAPER_SETUP_LOCK_ATR, lock_keep=config.PAPER_SETUP_LOCK_KEEP,
                                     sym_stops_max=config.PAPER_SETUP_SYM_STOPS, sym_block_h=config.PAPER_SETUP_SYM_BLOCK_H,
                                     risk_usd=config.PAPER_SETUP_RISK_USD, max_notional=config.PAPER_SETUP_MAX_NOTIONAL,
                                     max_run=config.PAPER_SETUP_MAX_RUN, max_run_sides=config.PAPER_SETUP_MAX_RUN_SIDES,
                                     pressed_long=config.PAPER_SETUP_PRESSED_LONG, pressed_short=config.PAPER_SETUP_PRESSED_SHORT,
                                     need_card_long=config.PAPER_SETUP_NEED_CARD_LONG, max_chase=config.PAPER_SETUP_MAX_CHASE,
                                     reentry_h=config.PAPER_SETUP_REENTRY_H),
                notional=config.PAPER_SETUP_NOTIONAL, log=self.log, notify=notify_s, reset=config.PAPER_SETUP_RESET, journal=self.journal)
            if config.PAPER_SCALP:   # скальп-бот: 2–3% по карточкам «ложный пробой» и «капитуляция лонгов» (третья книга, 11.11)
                scalp_setups = {}
                for part in config.PAPER_SCALP_SETUPS.split(","):
                    name, _, side = part.rpartition(":")
                    if name.strip() and side.strip() in ("1", "-1"):
                        scalp_setups[name.strip()] = int(side)
                notify_c = (lambda text: send_telegram(text)) if (telegram and config.PAPER_SCALP_TELEGRAM and tg_enabled()) else None
                self.paper_scalp = PaperScalp(
                    self.db, ScalpParams(setups=scalp_setups, tp_atr=config.PAPER_SCALP_TP_ATR, tp_min=config.PAPER_SCALP_TP_MIN,
                                         tp_max=config.PAPER_SCALP_TP_MAX, stop_atr=config.PAPER_SCALP_STOP_ATR,
                                         stop_min=config.PAPER_SCALP_STOP_MIN, stop_max=config.PAPER_SCALP_STOP_MAX,
                                         min_atr=config.PAPER_SCALP_MIN_ATR, max_atr=config.PAPER_SCALP_MAX_ATR,
                                         min_turnover=config.PAPER_SCALP_MIN_TURNOVER,
                                         hold_h=config.PAPER_SCALP_HOLD_H, cooldown_min=config.PAPER_SCALP_COOLDOWN_MIN,
                                         risk_usd=config.PAPER_SCALP_RISK_USD, max_notional=config.PAPER_SCALP_MAX_NOTIONAL,
                                         max_positions=config.PAPER_SCALP_MAX_POSITIONS,
                                         pressed_long=config.PAPER_SCALP_PRESSED_LONG, pressed_short=config.PAPER_SCALP_PRESSED_SHORT,
                                         need_card_long=config.PAPER_SCALP_NEED_CARD_LONG),
                    log=self.log, notify=notify_c, journal=self.journal)
            if config.PAPER_RSCALP:   # ренж-скальп: коридоры ренж-бота + вход прямо на снятии у края + выходы скальп-бота (11.11)
                notify_r = (lambda text: send_telegram(text)) if (telegram and config.PAPER_RSCALP_TELEGRAM and tg_enabled()) else None
                self.paper_rscalp = PaperScalp(
                    self.db, ScalpParams(setups={}, tp_atr=config.PAPER_SCALP_TP_ATR, tp_min=config.PAPER_SCALP_TP_MIN,
                                         tp_max=config.PAPER_SCALP_TP_MAX, stop_atr=config.PAPER_SCALP_STOP_ATR,
                                         stop_min=config.PAPER_SCALP_STOP_MIN, stop_max=config.PAPER_SCALP_STOP_MAX,
                                         min_atr=config.PAPER_SCALP_MIN_ATR, max_atr=config.PAPER_SCALP_MAX_ATR,
                                         min_turnover=config.PAPER_RSCALP_MIN_TURNOVER,
                                         hold_h=config.PAPER_SCALP_HOLD_H, cooldown_min=config.PAPER_SCALP_COOLDOWN_MIN,
                                         risk_usd=config.PAPER_RSCALP_RISK_USD, max_notional=config.PAPER_RSCALP_MAX_NOTIONAL,
                                         max_positions=0,
                                         pressed_long=config.PAPER_SCALP_PRESSED_LONG, pressed_short=config.PAPER_SCALP_PRESSED_SHORT,
                                         need_card_long=config.PAPER_RSCALP_NEED_CARD_LONG),
                    log=self.log, notify=notify_r, prefix="paper_rscalp", title="ренж-скальп", journal=self.journal)
                self.edge_sweeps = EdgeSweeps(EdgeParams(n_hours=config.PAPER_RSCALP_N_HOURS, delta=config.PAPER_RSCALP_DELTA,
                                                         return_min=config.PAPER_RSCALP_RETURN_MIN, zone=config.PAPER_RSCALP_ZONE,
                                                         beyond_max=config.PAPER_RSCALP_BEYOND))
            if config.PAPER_PUMP:     # пятая книга: шорт после разгона обычно тихой монеты (бэктест на годе данных, отчёт 11.11, раздел 24)
                notify_p = (lambda text: send_telegram(text)) if (telegram and config.PAPER_PUMP_TELEGRAM and tg_enabled()) else None
                self.paper_pump = PaperScalp(
                    self.db, ScalpParams(setups={}, fixed_stop=config.PAPER_PUMP_STOP, fixed_tp=config.PAPER_PUMP_TP, notional=config.PAPER_PUMP_NOTIONAL,
                                         risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0, min_turnover=0.0,
                                         hold_h=config.PAPER_PUMP_HOLD_H, cooldown_min=0.0, max_positions=config.PAPER_PUMP_MAX_POSITIONS,
                                         pressed_long=0.0, pressed_short=0.0),
                    log=self.log, notify=notify_p, prefix="paper_pump", title="разгон", journal=self.journal)
                last = {}                                   # пауза по монете считается от последнего входа и переживает перезапуск
                for q in list(self.paper_pump.positions.values()) + list(self.paper_pump.trades):
                    last[q.symbol] = max(last.get(q.symbol, 0.0), q.entry_ts)
                try:                                        # ...и от начала разгона, пропущенного по форме (12.11): тот же разгон позже не берём
                    for sym, ts in self.db.execute("SELECT symbol, MAX(ts) FROM paper_skips WHERE book='pump' GROUP BY symbol"):
                        last[sym] = max(last.get(sym, 0.0), ts or 0.0)
                except sqlite3.Error:
                    pass
                self.pump = PumpFade(PumpParams(rise=config.PAPER_PUMP_RISE, mult=config.PAPER_PUMP_MULT, min_base=config.PAPER_PUMP_MIN_BASE,
                                                max_base=config.PAPER_PUMP_MAX_BASE, cooldown_h=config.PAPER_PUMP_COOLDOWN_H,
                                                max_high_age_h=config.PAPER_PUMP_HIGH_AGE_H, hot_mult=config.PAPER_PUMP_HOT_MULT,
                                                max_hot_hours=config.PAPER_PUMP_MAX_HOT, skip_shape=config.PAPER_PUMP_SHAPE_SKIP,
                                                watch_rise=config.PAPER_PUMP_WATCH_RISE,
                                                watch_mult=config.PAPER_PUMP_WATCH_MULT if config.PAPER_PUMP_BOOK else 0.0),
                                     last_signal=last, on_skip=self._pump_skipped)
                if config.PAPER_SPIKE:    # шестая книга: ранний вход в тот же разгон по обороту последнего часа (12.11, случай TAIKO)
                    notify_k = (lambda text: send_telegram(text)) if (telegram and config.PAPER_SPIKE_TELEGRAM and tg_enabled()) else None
                    self.paper_spike = PaperScalp(
                        self.db, ScalpParams(setups={}, fixed_stop=config.PAPER_PUMP_STOP, fixed_tp=config.PAPER_PUMP_TP, notional=config.PAPER_SPIKE_NOTIONAL,
                                             risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0, min_turnover=0.0,
                                             hold_h=config.PAPER_PUMP_HOLD_H, cooldown_min=0.0, max_positions=0,
                                             pressed_long=0.0, pressed_short=0.0),
                        log=self.log, notify=notify_k, prefix="paper_spike", title="всплеск часа", journal=self.journal)
                    last_k = {}
                    for q in list(self.paper_spike.positions.values()) + list(self.paper_spike.trades):
                        last_k[q.symbol] = max(last_k.get(q.symbol, 0.0), q.entry_ts)
                    self.spike = SpikeFade(SpikeParams(rise=config.PAPER_SPIKE_RISE, hour_mult=config.PAPER_SPIKE_HOUR_MULT, day_mult=config.PAPER_PUMP_MULT,
                                                       min_base=config.PAPER_PUMP_MIN_BASE, max_base=config.PAPER_PUMP_MAX_BASE,
                                                       cooldown_h=config.PAPER_PUMP_COOLDOWN_H, watch_rise=config.PAPER_PUMP_WATCH_RISE,
                                                       watch_hour_mult=config.PAPER_SPIKE_WATCH_HOUR_MULT if config.PAPER_PUMP_BOOK else 0.0),
                                           pump=self.pump.p, last_signal=last_k)
                if config.PAPER_PUMP_BOOK:                  # стакан открытых сделок пишем дальше; записи уже закрытых — не чистим
                    after = config.PAPER_PUMP_KEEP_AFTER_H * 3600
                    for book, why in ((self.paper_pump, "сделка книги разгона"), (self.paper_spike, "сделка книги всплеска")):
                        for q in (book.positions.values() if book else ()):
                            self._pump_case(q.symbol, q.entry_ts, q.deadline + after, why)
                        for q in (book.trades if book else ()):
                            self._pump_todo.append((q.symbol, q.entry_ts - config.PAPER_PUMP_KEEP_BEFORE_H * 3600, q.exit_ts + after))
                    self._pump_watch_load()                 # кандидаты переживают перезапуск: их стакан пишем дальше (12.11, TAIKO)
            if config.PAPER_LIQP:     # седьмая книга: проверка вперёд находки 01.12 — разгон, в котором уже ликвидируют лонгов (liq_pump.py)
                notify_q = (lambda text: send_telegram(text)) if (telegram and config.PAPER_LIQP_TELEGRAM and tg_enabled()) else None
                self.paper_liqp = PaperScalp(
                    self.db, ScalpParams(setups={}, fixed_stop=config.PAPER_LIQP_STOP, fixed_tp=config.PAPER_LIQP_TP, notional=config.PAPER_LIQP_NOTIONAL,
                                         risk_usd=0.0, max_notional=0.0, min_atr=0.0, max_atr=0.0, min_turnover=0.0,
                                         hold_h=config.PAPER_LIQP_HOLD_H, cooldown_min=0.0, max_positions=0,
                                         pressed_long=0.0, pressed_short=0.0),
                    log=self.log, notify=notify_q, prefix="paper_liqp", title="разгон с ликвидациями", journal=self.journal)
                self.liqp_log = LiqPumpLog(self.db)
                lp = LiqPumpParams(rise=config.PAPER_LIQP_RISE, window_min=config.PAPER_LIQP_WINDOW_MIN, quiet_h=config.PAPER_LIQP_QUIET_H,
                                   liq_min=config.PAPER_LIQP_LIQ_MIN,
                                   liq_window_min=config.PAPER_LIQP_LIQ_WINDOW_MIN, venues=config.PAPER_LIQP_VENUES)
                # тот же разгон после перезапуска второй раз не берём; начало, за которое детектор не может поручиться своей
                # памятью (первые часы после старта), подтверждают свечи биржи — поток liqp_worker
                self.liqp = LiqPump(lp, last_hot=self.liqp_log.last_hot(time.time(), lp.quiet_h), confirm=True)
                self._liqp_todo = queue.Queue()

        # Реальный счёт (24.11):
        # повторяет входы книг разгона и всплеска на бирже монеты. По умолчанию пробный режим — заявки не отправляются.
        # При LIVE_PUMP=0 книга всё равно создаётся, если остались боевые позиции: их надо довести до выхода по сроку.
        if paper and self.paper_pump:
            mode = config.LIVE_PUMP if config.LIVE_PUMP in ("dry", "live") else "off"
            try:
                held = self.db.execute("SELECT COUNT(*) FROM live_positions WHERE mode='live'").fetchone()[0]
            except sqlite3.Error:
                held = 0
            if mode != "off" or held:
                notify_l = tg_owner if (telegram and config.LIVE_PUMP_TELEGRAM and tg_enabled()) else None
                self.live = LiveBook(self.db, LiveParams(
                    mode=mode, notional=config.LIVE_PUMP_NOTIONAL, dry_notional=config.PAPER_PUMP_NOTIONAL, books=config.LIVE_PUMP_BOOKS,
                    skip_shapes=config.LIVE_PUMP_SKIP_SHAPES, venues=config.LIVE_PUMP_VENUES, stop=config.PAPER_PUMP_STOP, tp=config.PAPER_PUMP_TP,
                    hold_h=config.PAPER_PUMP_HOLD_H, leverage=config.LIVE_PUMP_LEVERAGE, margin=config.LIVE_PUMP_MARGIN,
                    max_positions=config.LIVE_PUMP_MAX_POSITIONS, day_loss=config.LIVE_PUMP_DAY_LOSS, stop_by=config.LIVE_PUMP_STOP_BY),
                    price_of=self._last_price, log=self.log, notify=notify_l)

        if paper and config.PAPER_MULTI and self.paper:   # мульти-бот (18.11, автор): сигналы четырёх книг, свои фильтры
            from dataclasses import replace
            sets, meta = load_filters(config.DATA_DIR / "research" / "multibot_filters.json")
            notify_m = (lambda text: send_telegram(text)) if (telegram and config.PAPER_MULTI_TELEGRAM and tg_enabled()) else None
            self.paper_multi = MultiBot(
                self.db, sets, meta, range_p=self.paper.p,
                setup_p=self.paper_setups.p if self.paper_setups else None,
                scalp_p=replace(self.paper_scalp.p) if self.paper_scalp else None,
                log=self.log, notify=notify_m, journal=self.journal,
                range_notional=self.paper.notional, setup_notional=config.PAPER_SETUP_NOTIONAL,
                risk_usd=config.PAPER_MULTI_RISK_USD, max_notional=config.PAPER_MULTI_MAX_NOTIONAL)
            self.log("🧩 мульти-бот: фильтры (" + meta.get("source", "") + ", по дням " + str(meta.get("days", "")) + "): "
                     + "; ".join(f"{k} — {', '.join(sorted(v)) or 'без фильтров'}" for k, v in self.paper_multi.filters.items())
                     + (f" · риск ${self.paper_multi.risk_usd:g} на сделку, сумма до ${self.paper_multi.max_notional:g}" if self.paper_multi.risk_usd
                        else " · суммы как у источников"))
        # Реальный счёт для скальпа мульти-бота (24.11, автор): повторяет сделки мульти-бота от источника «скальп» — лонги и
        # шорты, стоп и цель из сигнала, сумма от риска. Свои таблицы (live_scalp_*) и своя кнопка; по умолчанию пробный режим.
        if paper and self.paper_multi:
            mode = config.LIVE_SCALP if config.LIVE_SCALP in ("dry", "live") else "off"
            try:
                held = self.db.execute("SELECT COUNT(*) FROM live_scalp_positions WHERE mode='live'").fetchone()[0]
            except sqlite3.Error:
                held = 0
            if mode != "off" or held:
                sp = self.paper_multi.p
                notify_ls = tg_owner if (telegram and config.LIVE_SCALP_TELEGRAM and tg_enabled()) else None
                self.live_scalp = LiveBook(self.db, LiveParams(
                    mode=mode, books=("scalp",), skip_shapes=(), venues=config.LIVE_SCALP_VENUES, stop=getattr(sp, "stop_max", 0.05) or 0.05,
                    tp=getattr(sp, "tp_max", 0.03) or 0.03, hold_h=getattr(sp, "hold_h", 24.0) or 24.0, leverage=config.LIVE_SCALP_LEVERAGE,
                    margin=config.LIVE_SCALP_MARGIN, max_positions=config.LIVE_SCALP_MAX_POSITIONS, day_loss=config.LIVE_SCALP_DAY_LOSS,
                    stop_by=config.LIVE_SCALP_STOP_BY, prefix="live_scalp", title="скальп", env="LIVE_SCALP", sum_env="RISK",
                    risk_usd=config.LIVE_SCALP_RISK, max_notional=config.LIVE_SCALP_MAX_NOTIONAL),
                    price_of=self._last_price, log=self.log, notify=notify_ls)
                if self.live is not None:                 # два блока не держат одну монету: в одностороннем режиме позиции слились бы
                    self.live.peers.append(self.live_scalp)
                    self.live_scalp.peers.append(self.live)
        # Реальный счёт для ренж-скальпа мульти-бота (07.12, автор): третий блок, повторяет
        # сделки мульти-бота от источника «ренж-скальп» — снятие хая или лоя у края коридора, лонг или шорт. Уровни и срок — как у
        # бумажной сделки (у мульти-бота они те же, что у скальпа), сумма от риска. Свои таблицы (live_rscalp_*) и своя кнопка;
        # по умолчанию пробный режим.
        if paper and self.paper_multi:
            mode = config.LIVE_RSCALP if config.LIVE_RSCALP in ("dry", "live") else "off"
            try:
                held = self.db.execute("SELECT COUNT(*) FROM live_rscalp_positions WHERE mode='live'").fetchone()[0]
            except sqlite3.Error:
                held = 0
            if mode != "off" or held:
                sp = self.paper_multi.p
                notify_lr = tg_owner if (telegram and config.LIVE_RSCALP_TELEGRAM and tg_enabled()) else None
                self.live_rscalp = LiveBook(self.db, LiveParams(
                    mode=mode, books=("rscalp",), skip_shapes=(), venues=config.LIVE_RSCALP_VENUES, stop=getattr(sp, "stop_max", 0.05) or 0.05,
                    tp=getattr(sp, "tp_max", 0.03) or 0.03, hold_h=getattr(sp, "hold_h", 24.0) or 24.0, leverage=config.LIVE_RSCALP_LEVERAGE,
                    margin=config.LIVE_RSCALP_MARGIN, max_positions=config.LIVE_RSCALP_MAX_POSITIONS, day_loss=config.LIVE_RSCALP_DAY_LOSS,
                    stop_by=config.LIVE_RSCALP_STOP_BY, prefix="live_rscalp", title="ренж-скальп", env="LIVE_RSCALP", sum_env="RISK",
                    risk_usd=config.LIVE_RSCALP_RISK, max_notional=config.LIVE_RSCALP_MAX_NOTIONAL),
                    price_of=self._last_price, log=self.log, notify=notify_lr)
                for other in (self.live, self.live_scalp):   # блоки не держат одну монету на одной бирже
                    if other is not None:
                        other.peers.append(self.live_rscalp)
                        self.live_rscalp.peers.append(other)
        if paper and config.PAPER_WICKS:          # фитили: с какого времени досматривать минутки по позициям, пережившим перезапуск
            self.wick_stats = {"stop": 0, "tp": 0, "errors": 0, "skipped": 0, "cycle_s": 0.0, "symbols": 0, "ts": 0.0}
            self._wick_seen: dict[str, float] = {}
            self._wick_boot: dict[str, float] = {}
            for b in self._paper_books():
                for sym, pos in b.positions.items():
                    seen = getattr(pos, "last_check", 0.0) or pos.entry_ts
                    self._wick_boot[sym] = min(self._wick_boot.get(sym, seen), seen)
        if paper:                                 # ручной переключатель сторон — один на все книги; состояние переживает перезапуск
            self.direction = DirectionSwitch(self.db, log=self.log)
            for b in (self.paper, self.paper_setups, self.paper_scalp, self.paper_rscalp, self.paper_pump, self.paper_spike, self.paper_liqp, self.paper_multi):
                if b is not None:
                    b.direction = self.direction
            if self.direction.off:
                self.log(f"⚙ переключатель сторон: {self.direction.text()}")
        if paper and self.paper_multi is not None:   # стороны по источникам мульти-бота + строка реального счёта скальпа (07.12)
            self.multi_sides = SourceSides(self.db, tuple(MULTI_SOURCES) + (SIDES_LIVE_SCALP, SIDES_LIVE_RSCALP), log=self.log)
            self.paper_multi.sides = self.multi_sides
            if self.multi_sides.any_off():
                self.log(f"⚙ стороны мульти-бота: {self.multi_sides.text(self._sides_names())}")

    @staticmethod
    def _sides_names() -> dict:
        return {**MULTI_SOURCES, SIDES_LIVE_SCALP: "реальный счёт скальпа", SIDES_LIVE_RSCALP: "реальный счёт ренж-скальпа"}

    def set_multi_sides(self, source: str, long: bool | None = None, short: bool | None = None) -> dict:
        """Кнопки сторон у источников мульти-бота (range, setups, scalp, rscalp) и у блоков реального счёта (live_scalp, live_rscalp):
        False выключает новые входы источника в эту сторону, True включает, None — не менять. Открытые позиции не трогаются."""
        if self.multi_sides is None:
            return {"ok": False, "error": "мульти-бот в этом процессе не запущен"}
        if source not in self.multi_sides.off:
            return {"ok": False, "error": f"нет такого источника: {source!r}; есть {', '.join(self.multi_sides.sources)}"}
        with self.lock:
            before = set(self.multi_sides.off[source])
            st = self.multi_sides.set(source, long=long, short=short)
            if self.multi_sides.off[source] != before:
                self.log(f"{time.strftime('%H:%M:%S')} ⚙ стороны мульти-бота: {self.multi_sides.text(self._sides_names())}")
        return {"ok": True, "source": source, **st}

    def set_direction(self, long: bool | None = None, short: bool | None = None) -> dict:
        """Кнопки «лонги» и «шорты» на дашборде: False выключает новые входы в эту сторону во всех книгах, True включает,
        None — не менять. Открытые позиции не трогаются. Невзятые сигналы идут в журнал пропусков с причиной manual."""
        if self.direction is None:
            return {"ok": False, "error": "бумажные книги в этом процессе не запущены"}
        with self.lock:
            before = set(self.direction.off)
            st = self.direction.set(long=long, short=short)
            if set(self.direction.off) != before:
                self.log(f"{time.strftime('%H:%M:%S')} ⚙ переключатель сторон: {self.direction.text()}")
        return {"ok": True, **st}

    def _edge_sweep(self, st: SymbolState, t, now: float) -> None:
        """Ренж-скальп: снятие у края коридора → вход сразу на возврате. Вызывать под self.lock."""
        rp = self.paper.p if self.paper else RangeParams()
        sig = self.edge_sweeps.on_tick(st.symbol, t.last, now, st.range, good_range(st.range, rp), st.bars)
        if not sig:
            return
        what = "снят хай у верха коридора" if sig["side"] < 0 else "снят лой у низа коридора"
        if self.paper_multi:
            mpos = self._multi(self.paper_multi.on_edge, st.symbol, what, sig["side"], t.last, now, atr=self._atr(st), turnover=t.turnover24h, bars=st.bars)
            self._live_rscalp_submit(mpos, st, now, t)     # мульти-бот взял сделку от ренж-скальпа → тот же вход на реальном (или пробном) счёте
        if not self.paper_rscalp:
            return
        atr = self._atr(st)
        # форма входа (23.11): монета, подход к уровню, глубина снятия — только метки в снимке сделки, книга берёт всё
        shape = edge_shape(sig["level"], sig["ext"], t.last, st.bars[:-1], atr, sig.get("dur", 0.0))
        note = (f"уровень {sig['level']:.6g}, вынос до {sig['ext']:.6g}, коридор {sig['lo']:.6g}–{sig['hi']:.6g}, "
                f"место {sig['place']:.2f}" + (f"; {shape_text(shape)}" if shape else ""))
        self.paper_rscalp.on_signal(st.symbol, what, sig["side"], t.last, now, atr=atr, turnover=t.turnover24h, note=note, bars=st.bars,
                                    extra={"edge": shape} if shape else None)

    def _multi(self, fn, *a, **kw):
        """Вызов мульти-бота так, чтобы его ошибка не задела основные книги; в лог — не чаще раза в минуту."""
        try:
            return fn(*a, **kw)
        except Exception as e:
            now = time.time()
            if now - getattr(self, "_multi_err_ts", 0.0) >= 60:
                self._multi_err_ts = now
                self.log(f"! мульти-бот: {type(e).__name__}: {str(e)[:120]}")
            return None

    def _refresh_tradfi(self, now: float) -> None:
        """Раз в 6 часов: какие контракты — токены акций и сырья (разметка Bybit). Не получилось — остаётся прежний список."""
        if now - self.tradfi_ts < 6 * 3600:
            return
        self.tradfi_ts = now
        try:
            types = getattr(self.api, "bybit", self.api).symbol_types()
            self.tradfi = {s for s, t in types.items() if t in ("stock", "ETF", "commodity", "forex")}
        except Exception as e:
            self.log(f"! типы инструментов Bybit: {type(e).__name__}: {str(e)[:80]}")

    def _pump_fade(self, st: SymbolState, t, now: float) -> None:
        """Книга «разгон тихой монеты»: обычно тихую монету разогнали на аномальном объёме → шорт. Вызывать под self.lock."""
        spike = getattr(self, "spike", None)
        if spike:
            spike.note(st.symbol, t.turnover24h, now)       # оборот из тикера копим по всем монетам с первого тика
        if st.symbol in self.tradfi or not self.tradfi:   # токены акций не берём; пока разметки нет — не торгуем вслепую
            return
        m = pump_measure(st.bars, t.last, t.turnover24h, now, self.pump.p)   # один замер на обе книги
        sig = self.pump.on_tick(st.symbol, st.bars, t.last, t.turnover24h, now, m=m)
        if self.pump.watch.get(st.symbol) == now:          # близко к условию: стакан кандидата берём на запись заранее
            self._pump_candidate(st.symbol, now)
        if spike and getattr(self, "paper_spike", None):
            try:
                self._spike_fade(st, t, now, m)
            except Exception as e:                         # новая книга не должна ронять тик и вход книги разгона
                if now - getattr(self, "_spike_err_ts", 0.0) >= 60:
                    self._spike_err_ts = now
                    self.log(f"! всплеск часа {st.symbol}: {type(e).__name__}: {str(e)[:120]}")
        if not sig:
            return
        self._pump_case(st.symbol, now, now + (config.PAPER_PUMP_HOLD_H + config.PAPER_PUMP_KEEP_AFTER_H) * 3600)
        shape = {"stale": f"поздний: хай суток был {sig.get('high_age', 0.0):.1f} ч назад",
                 "creep": f"ползучий: горячих часов {sig.get('hot', 0)}"}.get(sig.get("shape", ""), f"резкий: горячих часов {sig.get('hot', 0)}")
        note = (f"за сутки {sig['r24'] * 100:+.0f}%, оборот ${t.turnover24h / 1e6:.1f} млн — в {sig['mult']:.0f} раз выше нормы "
                f"(${sig['base'] / 1e6:.2f} млн в сутки); разгон {shape}")
        pos = self.paper_pump.on_signal(st.symbol, "разгон тихой монеты", -1, t.last, now, atr=self._atr(st), turnover=t.turnover24h, note=note,
                                        bars=st.bars, extra={"pump": {**self._pump_extra(sig), **atr_reading(st.bars, now, t.last),
                                                                        **self._pump_tape(st.symbol, now)}})
        self._live_submit("pump", pos, t, now, sig)

    def _spike_fade(self, st: SymbolState, t, now: float, m) -> None:
        """Книга «всплеск часа»: оборот последних 60 минут от PAPER_SPIKE_HOUR_MULT норм часа при росте за сутки от 10%, пока
        суточный ×10 не набран → шорт. Книгу разгона не трогает: та войдёт позже по своему правилу, если разгон пойдёт дальше.
        Вызывать под self.lock, после детектора книги разгона (общая пауза считается и от его сигнала)."""
        sig = self.spike.on_tick(st.symbol, st.bars, t.last, t.turnover24h, now, m=m, also_last=self.pump.last.get(st.symbol, 0.0))
        if self.spike.watch.get(st.symbol) == now:         # час уже большой: стакан берём на запись, не дожидаясь суточного оборота
            self._pump_candidate(st.symbol, now)
        if not sig:
            return
        self._pump_case(st.symbol, now, now + (config.PAPER_PUMP_HOLD_H + config.PAPER_PUMP_KEEP_AFTER_H) * 3600, "сделка книги всплеска")
        note = (f"за сутки {sig['r24'] * 100:+.0f}%, за последний час ${sig['hour'] / 1e6:.2f} млн — в {sig['k']:.0f} раз выше нормы часа "
                f"(${sig['base'] / 24 / 1e3:.0f} тыс); оборот суток ×{sig['mult']:.1f} из ×{self.spike.p.day_mult:g}")
        pos = self.paper_spike.on_signal(st.symbol, "всплеск часа", -1, t.last, now, atr=self._atr(st), turnover=t.turnover24h, note=note, bars=st.bars,
                                         extra={"pump": {**self._pump_extra(sig), "entry": "spike", "hour": round(sig["hour"]),
                                                         "hour_mult": round(sig["k"], 1), **atr_reading(st.bars, now, t.last),
                                                         **self._pump_tape(st.symbol, now)}})
        self._live_submit("spike", pos, t, now, sig)

    def _liqp_safe(self, fn, *a):
        """Вызов книги «разгон с ликвидациями» и её журнала так, чтобы их ошибка не уронила тик; в лог — не чаще раза в минуту."""
        try:
            return fn(*a)
        except Exception as e:
            now = time.time()
            if now - getattr(self, "_liqp_err_ts", 0.0) >= 60:
                self._liqp_err_ts = now
                self.log(f"! разгон с ликвидациями: {type(e).__name__}: {str(e)[:120]}")
            return None

    def _liqp_flow_db(self, venue: str):
        """База сборщика ленты, где лежат ликвидации этой биржи."""
        from pathlib import Path
        base = Path(config.PAPER_LIQP_FLOW_DIR) if config.PAPER_LIQP_FLOW_DIR else config.LEARN_DIR
        return base / FLOW_DB.get(venue, FLOW_DB["bybit"])

    def _liq_pump(self, st: SymbolState, t, now: float) -> None:
        """Книга «разгон с ликвидациями лонгов» (01.12): монета выросла на PAPER_LIQP_RISE за час → в журнал; если за последние
        полчаса уже ликвидировали лонгов на PAPER_LIQP_LIQ_MIN и больше — шорт на час. В журнал идёт каждый разгон: гипотеза —
        это разница между помеченными и остальными. Вызывать под self.lock."""
        det = self.liqp
        if st.symbol in self.tradfi or not self.tradfi:    # токены акций не берём; пока разметки нет — не пишем вслепую
            return
        # Границу пятиминутки и окно ликвидаций считаем по времени биржи: ликвидации в базе стоят в её времени, а часы ноутбука
        # отставали на 6–34 с (22.11, 27.11) — без поправки последние секунды перед входом выпадали бы из окна.
        off = getattr(getattr(self, "api", None), "clock_offset", None) or 0.0
        tx = now + off if abs(off) < 300 else now
        if not det.due(st.symbol, tx):                      # монету проверяем раз в пятиминутку, остальные тики — мимо
            return
        # только по своей поминутной истории: первый час после старта оценки нет, с дырой в истории после простоя — тоже
        rise = st.ret_strict(det.p.window_min)
        if not det.on_tick(st.symbol, rise, tx):
            return
        job = {"st": st, "now": now, "tx": tx, "rise": rise, "price": t.last, "turnover": t.turnover24h, "mono": time.monotonic()}
        if det.confirm and det.cold(st.symbol, tx):         # своей памяти у детектора мало: начало подтвердят свечи биржи, вне тика
            if self._liqp_todo is None:
                self._liqp_todo = queue.Queue()
            self._liqp_todo.put(job)
            return
        self._liqp_take(job)

    def _liqp_venue(self, symbol: str) -> str:
        venue_of = getattr(getattr(self, "api", None), "venue", None)
        return venue_of(symbol) if venue_of is not None else "bybit"

    def _liqp_head(self, job: dict, venue: str) -> str:
        """Начало строки лога о разгоне: время проверки, монета, биржа, рост."""
        p = self.liqp.p
        win = "за час" if p.window_min == 60 else f"за {p.window_min} мин"
        return (f"{time.strftime('%H:%M:%S', time.localtime(job['now']))} 🧨 разгон {job['st'].symbol} "
                f"({'Binance' if venue == 'binance_fut' else 'Bybit'}): {win} {job['rise'] * 100:+.1f}%")

    def _liqp_take(self, job: dict) -> None:
        """Начало разгона: суммы ликвидаций, пометка, вход книги (если разгон помечен) и строка журнала — по цене и времени
        той проверки, на которой условие сработало. Вызывать под self.lock."""
        det, st = self.liqp, job["st"]
        now, tx, rise, price, turnover = job["now"], job["tx"], job["rise"], job["price"], job["turnover"]
        venue = self._liqp_venue(st.symbol)
        liq = liq_sums(self._liqp_flow_db(venue), st.symbol, tx - det.p.liq_window_min * 60, tx, now=tx, fresh_s=det.p.fresh_s)
        c = (getattr(self, "flows", None) or {}).get(venue)
        if c is not None and st.symbol not in c.trades:     # сборщик этой биржи работает, но монету не слушает: её ликвидаций в базе нет
            liq = None
        marked = None if liq is None else liq[0] >= det.p.liq_min
        det.note(marked)
        pos = None
        win = "за час" if det.p.window_min == 60 else f"за {det.p.window_min} мин"
        if marked is None:
            taken = "nodata"
        elif not marked:
            taken = "unmarked"
        elif venue not in det.p.venues:
            taken = "venue"
        else:
            note = (f"{win} {rise * 100:+.1f}%, за {det.p.liq_window_min} мин ликвидировано лонгов на ${liq[0] / 1e3:.1f} тыс, "
                    f"шортов на ${liq[1] / 1e3:.1f} тыс")
            pos = self.paper_liqp.on_signal(st.symbol, "разгон с ликвидациями", -1, price, now, atr=self._atr(st), turnover=turnover,
                                            note=note, bars=st.bars, extra={"liqp": {"r60": round(rise, 4), "liq_long": round(liq[0]),
                                                                                     "liq_short": round(liq[1]), "venue": venue}})
            taken = "yes" if pos is not None else "busy"
        self.liqp_log.add(now, st.symbol, venue, price, rise, liq, marked, taken, turnover)
        if pos is None:                                     # вход книга пишет в журнал сама; здесь — разгоны, которые она не взяла
            sums = "записи ликвидаций нет" if liq is None else f"ликвидации лонгов ${liq[0] / 1e3:.1f} тыс, шортов ${liq[1] / 1e3:.1f} тыс"
            self.log(f"{self._liqp_head(job, venue)}, {sums} — в журнал, без входа")

    def _liqp_confirm(self, jobs: list[dict]) -> None:
        """Начала разгона, за которые детектор не может поручиться своей памятью (наблюдает монету меньше quiet_h — первые часы
        после перезапуска или простоя): выполнялось ли условие раньше, смотрим по пятиминуткам биржи. Запросы идут подряд вне
        блокировки (около 0.3 с каждый), итог по всей пачке пишется за один её захват: 01.12 на тестовой копии восемь начал
        одной пятиминутки по очереди ждали блокировку, и два последних ждали дольше 15 секунд. Если раньше условие не
        выполнялось, это начало: дальше всё как обычно, по цене и времени той проверки, на которой оно сработало. Срок
        LIQP_CONFIRM_S считается до ответа биржи — когда решение уже принято; ожидание блокировки цену входа не меняет.
        Вызывать БЕЗ self.lock."""
        p = self.liqp.p
        n = int((p.quiet_h * 3600 + p.window_min * 60) // p.step_s) + 2    # 62 пятиминутки: у Binance это запрос весом 1
        todo, done = list(jobs), []
        while todo:
            job = todo.pop(0)
            was, why = None, "свечи биржи не получены"
            try:
                was = was_hot(self.api.klines(job["st"].symbol, str(int(p.step_s // 60)), n), job["tx"], p)
                if was is None:
                    why = "свечи биржи не доходят до этой пятиминутки"
            except Exception as e:
                why = f"свечи биржи не получены: {type(e).__name__}: {str(e)[:60]}"
            lag = time.monotonic() - job["mono"]
            if was is False and lag > LIQP_CONFIRM_S:
                was, why = None, f"ответ биржи пришёл через {lag:.0f} с — цена проверки уже не цена входа"
            done.append((job, was, why, lag))
            while not todo and self._liqp_todo is not None:     # пока шёл запрос, тик мог поставить в очередь ещё: их свечи — тоже до блокировки
                try:
                    todo.append(self._liqp_todo.get_nowait())
                except queue.Empty:
                    break
        with self.lock:
            for item in done:
                self._liqp_safe(self._liqp_settle, *item)       # ошибка на одном начале не должна съесть остальные

    def _liqp_settle(self, job: dict, was: bool | None, why: str, lag: float) -> None:
        """Итог проверки одного начала по свечам биржи. Вызывать под self.lock."""
        det = self.liqp
        det.settle(was)
        if was is False:
            self._liqp_take(job)
            return
        head = self._liqp_head(job, self._liqp_venue(job["st"].symbol))
        if was:
            self.log(f"{head} — по свечам биржи такой рост уже был в последние {det.p.quiet_h:g} ч: это не начало разгона, "
                     f"пропуск (ответ через {lag:.1f} с)")
        else:
            self.log(f"{head} — начало не подтверждено ({why}), пропуск")

    def liqp_worker(self, stop: threading.Event) -> None:
        """Поток книги «разгон с ликвидациями»: подтверждает начала разгона по свечам биржи (см. _liqp_confirm), чтобы запрос
        к бирже не держал тик. Берёт всё, что накопилось в очереди, одной пачкой."""
        while not stop.is_set():
            try:
                jobs = [self._liqp_todo.get(timeout=1.0)]
            except queue.Empty:
                continue
            while True:
                try:
                    jobs.append(self._liqp_todo.get_nowait())
                except queue.Empty:
                    break
            self._liqp_safe(self._liqp_confirm, jobs)

    def _liqp_state(self, now: float) -> dict:
        """Книга «разгон с ликвидациями» для дашборда: сводка книги, счётчики детектора, последние разгоны из журнала и
        сравнение помеченных с остальными. Вызывать под self.lock."""
        prices = {s: self.symbols[s].last.last for s in self.paper_liqp.positions if s in self.symbols and self.symbols[s].last}
        out = self.paper_liqp.summary(prices)
        p = self.liqp.p
        out["detector"] = {**self.liqp.stats, "active": self.liqp.active(now), "tradfi": len(self.tradfi),
                           "params": {"rise": p.rise, "window_min": p.window_min, "quiet_h": p.quiet_h, "liq_min": p.liq_min,
                                      "liq_window_min": p.liq_window_min, "venues": list(p.venues)}}
        out["events"] = self.liqp_log.rows(60)
        out["compare"] = self.liqp_log.compare(p.venues)    # сравнение — по биржам книги: расчёт сделан по монетам Binance
        return out

    def _last_price(self, symbol: str) -> float:
        st = self.symbols.get(symbol)
        return st.last.last if st is not None and st.last else 0.0

    def _live_submit(self, book: str, pos, t, now: float, sig: dict) -> None:
        """Бумажная книга разгона или всплеска открыла шорт (pos) — передаём сигнал книге реального счёта. Она берёт его в
        очередь и решает сама (форма, лимиты, кнопка); сети здесь нет, тик не задерживается. Вызывать под self.lock."""
        live = getattr(self, "live", None)
        if live is None or pos is None:
            return
        try:
            venue_of = getattr(getattr(self, "api", None), "venue", None)
            venue = "binance" if (venue_of is not None and venue_of(pos.symbol) == "binance_fut") else "bybit"
            live.submit(book, pos.symbol, venue, t.last, now, shape=sig.get("shape", ""), funding=getattr(t, "funding", 0.0),
                        next_funding=getattr(t, "next_funding", 0.0))
        except Exception as e:                         # реальный счёт не должен ронять тик и бумажные книги
            self.log(f"! реальный счёт {pos.symbol}: {type(e).__name__}: {str(e)[:120]}")

    # блоки реального счёта, которые повторяют сделки мульти-бота: атрибут сканера → (книга блока и источник мульти-бота, имя
    # источника, ключ кнопок сторон блока, имя настроек)
    LIVE_FOLLOW = {"live_scalp": ("scalp", "скальп", SIDES_LIVE_SCALP, "LIVE_SCALP"),
                   "live_rscalp": ("rscalp", "ренж-скальп", SIDES_LIVE_RSCALP, "LIVE_RSCALP")}

    def _live_follow_submit(self, attr: str, pos, st, now: float, t=None) -> None:
        """Мульти-бот открыл сделку от своего источника (pos) — передаём её блоку реального счёта, который этот источник повторяет:
        сторона, расстояния до стопа и цели и срок — как у бумажной сделки, сумму блок считает сам от риска. Сети здесь нет.
        Вызывать под self.lock."""
        live = getattr(self, attr, None)
        if live is None or pos is None:
            return
        book, name, key, _ = self.LIVE_FOLLOW[attr]
        try:
            venue_of = getattr(getattr(self, "api", None), "venue", None)
            venue = "binance" if (venue_of is not None and venue_of(pos.symbol) == "binance_fut") else "bybit"
            t = t if t is not None else st.last
            sides = getattr(self, "multi_sides", None)        # сторона на реальном счёте выключена кнопкой: бумажная сделка есть, настоящей не будет
            off = sides is not None and sides.blocked(key, pos.side)
            extra = {"blocked": f"{'лонги' if pos.side > 0 else 'шорты'} на реальном счёте выключены кнопкой"} if off else {}
            live.submit(book, pos.symbol, venue, t.last, now, shape=(pos.setup or "").split(": ", 1)[-1], funding=getattr(t, "funding", 0.0),
                        next_funding=getattr(t, "next_funding", 0.0), side=pos.side, sd=abs(pos.entry - pos.stop) / pos.entry,
                        td=abs(pos.tp / pos.entry - 1) if pos.tp else 0.0, hold_h=max(0.0, (pos.deadline - now) / 3600), **extra)
        except Exception as e:                         # реальный счёт не должен ронять пересчёт карточек и бумажные книги
            self.log(f"! реальный счёт · {name} {getattr(pos, 'symbol', '')}: {type(e).__name__}: {str(e)[:120]}")

    def _live_scalp_submit(self, pos, st, now: float) -> None:
        """Сделка мульти-бота от источника «скальп» → блок реального счёта скальпа."""
        self._live_follow_submit("live_scalp", pos, st, now)

    def _live_rscalp_submit(self, pos, st, now: float, t=None) -> None:
        """Сделка мульти-бота от источника «ренж-скальп» → блок реального счёта ренж-скальпа (07.12)."""
        self._live_follow_submit("live_rscalp", pos, st, now, t)

    def set_live(self, armed: bool, book: str = "pump") -> dict:
        """Кнопка «Торговля» на дашборде: в боевом режиме новые сделки на реальном счёте открываются, только когда она
        включена. Открытые позиции сопровождаются в любом случае. book: pump — блок разгона, scalp — блок скальпа мульти-бота,
        rscalp — блок ренж-скальпа мульти-бота."""
        attr, env = {"scalp": ("live_scalp", "LIVE_SCALP"), "rscalp": ("live_rscalp", "LIVE_RSCALP")}.get(book, ("live", "LIVE_PUMP"))
        live = getattr(self, attr, None)
        if live is None:
            return {"ok": False, "error": f"книга реального счёта в этом процессе не запущена ({env}=0)"}
        return live.set_armed(bool(armed))

    @staticmethod
    def _lev_text(p) -> str:
        """Плечо и маржа блока реального счёта — для строки запуска."""
        lev = "как есть" if not p.leverage else "наибольшее для монеты" if p.leverage < 0 else str(p.leverage)
        return f"плечо {lev}" + {"isolated": ", изолированная маржа", "cross": ", кросс-маржа"}.get(p.margin, "")

    def _live_follow_sides(self, attr: str) -> str:
        """Какие стороны дойдут до блока реального счёта: сторону может выключить общая кнопка, кнопка источника мульти-бота
        (тогда нет и бумажной сделки) или кнопка самого блока."""
        book, _, key, _ = self.LIVE_FOLLOW[attr]
        sw, d = getattr(self, "multi_sides", None), getattr(self, "direction", None)
        on = [name for side, name in ((1, "лонги"), (-1, "шорты"))
              if not (d is not None and d.blocked(side)) and not (sw is not None and (sw.blocked(book, side) or sw.blocked(key, side)))]
        return {2: "лонги и шорты", 1: f"только {on[0] if on else ''} (вторая сторона выключена кнопкой)", 0: "обе стороны выключены кнопками"}[len(on)]

    def _live_scalp_sides(self) -> str:
        return self._live_follow_sides("live_scalp")

    def _live_follow_banner(self, attr: str) -> str:
        _, name, _, env = self.LIVE_FOLLOW[attr]
        live = getattr(self, attr)
        p = live.p
        mode = {"dry": "пробный режим — заявки на биржу НЕ отправляются", "off": f"новые сделки выключены ({env}=0), открытые сопровождаются",
                "live": "БОЕВОЙ режим, торговля " + ("включена" if live.armed else "выключена кнопкой — новые сделки не открываются")}[p.mode]
        return (f"💵 реальный счёт · {name}: {mode}; сделки мульти-бота от источника «{name}», {self._live_follow_sides(attr)}; риск ${p.risk_usd:g} на сделку"
                f"{f', сумма до ${p.max_notional:g}' if p.max_notional else ''}, {self._lev_text(p)}, "
                f"стоп и цель из сигнала — на бирже, до {p.hold_h:g} ч, "
                f"одновременно до {p.max_positions or '∞'}; открыто {sum(1 for q in live.positions.values() if q.qty > 0)}")

    def _live_scalp_banner(self) -> str:
        return self._live_follow_banner("live_scalp")

    def _live_banner(self) -> str:
        p, live = self.live.p, self.live
        mode = {"dry": "пробный режим — заявки на биржу НЕ отправляются", "off": "новые сделки выключены (LIVE_PUMP=0), открытые сопровождаются",
                "live": "БОЕВОЙ режим, торговля " + ("включена" if live.armed else "выключена кнопкой — новые сделки не открываются")}[p.mode]
        size = f"${p.notional:g}" if p.notional > 0 else ("не задана" if p.mode == "live" else f"${p.dry_notional:g}")
        skip = ", ".join({"creep": "ползучие", "stale": "поздние"}.get(x, x) for x in p.skip_shapes) or "нет"
        books = ", ".join({"pump": "разгон", "spike": "всплеск часа"}.get(b, b) for b in p.books)
        return (f"💵 реальный счёт: {mode}; книги: {books}; не берём: {skip}; сумма сделки {size}, {self._lev_text(p)}, "
                f"стоп +{p.stop * 100:g}% и цель −{p.tp * 100:g}% на бирже, "
                f"до {p.hold_h:g} ч, одновременно до {p.max_positions or '∞'}; открыто {sum(1 for q in live.positions.values() if q.qty > 0)}")

    def _spike_fate(self, symbol: str, entry_ts: float, now: float) -> dict:
        """Что книга разгона сделала с той же монетой после входа книги всплеска. state: 'open' | 'closed' — вошла за сутки
        (after_h — через сколько часов, pnl — её результат), 'none' — за сутки не вошла (всплеск погас), 'wait' — сутки ещё не
        прошли. Ради этого сравнения книга и заведена отдельно. Вызывать под self.lock."""
        book = getattr(self, "paper_pump", None)
        hi = entry_ts + 24 * 3600
        if book is not None:
            q = book.positions.get(symbol)
            if q is not None and entry_ts <= q.entry_ts <= hi:
                st = self.symbols.get(symbol)
                price = st.last.last if st and st.last else q.entry
                return {"state": "open", "after_h": (q.entry_ts - entry_ts) / 3600, "pnl": q.unrealized(price), "entry": q.entry}
            for tr in book.trades:
                if tr.symbol == symbol and entry_ts <= tr.entry_ts <= hi:
                    return {"state": "closed", "after_h": (tr.entry_ts - entry_ts) / 3600, "pnl": tr.pnl, "entry": tr.entry, "reason": tr.reason}
        return {"state": "wait" if now < hi else "none"}

    def _spike_fates(self, open_rows: list[dict], now: float) -> dict:
        """Итог сравнения с книгой разгона: 'faded' — всплеск погас (книга разгона за сутки не вошла), 'early' — разгон пошёл
        дальше (вошла; рядом её результат на тех же монетах), 'wait' — ещё не ясно. В строки открытых позиций пишет 'pump'."""
        zero = lambda: {"n": 0, "pnl": 0.0, "wins": 0, "open": 0, "open_pnl": 0.0, "pump_n": 0, "pump_pnl": 0.0, "pump_open": 0, "pump_open_pnl": 0.0}
        out = {"faded": zero(), "early": zero(), "wait": zero()}
        key = {"none": "faded", "open": "early", "closed": "early", "wait": "wait"}

        def other(b, f):
            if f["state"] == "closed":
                b["pump_n"] += 1
                b["pump_pnl"] += f["pnl"]
            elif f["state"] == "open":
                b["pump_open"] += 1
                b["pump_open_pnl"] += f["pnl"]

        for tr in self.paper_spike.trades:
            f = self._spike_fate(tr.symbol, tr.entry_ts, now)
            b = out[key[f["state"]]]
            b["n"] += 1
            b["pnl"] += tr.pnl
            b["wins"] += tr.pnl > 0
            other(b, f)
        for row in open_rows:
            f = row["pump"] = self._spike_fate(row["symbol"], row["entry_ts"], now)
            b = out[key[f["state"]]]
            b["open"] += 1
            b["open_pnl"] += row["pnl"]
            other(b, f)
        return out

    def _pump_tape(self, symbol: str, now: float) -> dict:
        """Лента перед входом — в снимок сделки: дельта (покупки по рынку минус продажи) к обороту за 15 минут и за час и сам
        оборот за час, по тому сборщику, который слушает монету. На годе истории (отчёт, раздел 37) вход, перед которым
        15 минут давили продажами (дельта ниже −10%), убыточен, а резкий разгон с перевесом покупок — лучший. Пока это только
        запись для проверки на живых сделках, на вход не влияет. Нет сборщика или ленты — пустой словарь."""
        try:
            c = self.collector_for(symbol) if getattr(self, "flows", None) else None
            if c is None:
                return {}
            with c.lock:
                agg = c.trades.get(symbol)
                if agg is None:
                    return {}
                b15, s15 = agg.flow_between(now - 15 * 60, now)
                b60, s60 = agg.flow_between(now - 60 * 60, now)
            if b60 + s60 <= 0:
                return {}
            return {"d15": round((b15 - s15) / (b15 + s15), 3) if b15 + s15 > 0 else None, "d60": round((b60 - s60) / (b60 + s60), 3),
                    "tape60": round(b60 + s60), "tape": c.exchange}
        except Exception as e:                              # лента — не причина не открыть сделку
            self.log(f"! лента для книги разгона {symbol}: {type(e).__name__}: {str(e)[:80]}")
            return {}

    @staticmethod
    def _pump_extra(m: dict) -> dict:
        """Размер и форма разгона для снимка сделки или пропуска. shape: '' — резкий, 'stale' — поздний, 'creep' — ползучий."""
        return {"r24": round(m["r24"], 4), "mult": round(m["mult"], 1), "base": round(m["base"]),
                "high_age": round(m.get("high_age", 0.0), 2), "hot": int(m.get("hot", 0)), "shape": m.get("shape", "")}

    # --- запись стакана по монетам разгона (12.11): подробную историю стакана биржа не отдаёт, только записать самим ---
    def _pump_candidate(self, symbol: str, now: float) -> None:
        """Монета близко к условию разгона → закрепить её в сборщике стакана на PAPER_PUMP_WATCH_H часов (продлевается, пока
        она близко). Кандидатов не больше PAPER_PUMP_WATCH_MAX; сделки книги в этот счёт не входят. Вызывать под self.lock."""
        pins = getattr(self, "pump_pins", None)
        if pins is None or not config.PAPER_PUMP_BOOK:
            return
        until = now + config.PAPER_PUMP_WATCH_H * 3600
        old = pins.get(symbol)
        if old and old[0] > now:                           # уже закреплена: кандидату продлеваем, сделку не трогаем
            if old[1] == "кандидат в разгон":
                pins[symbol] = (until, old[1])
                self._pump_watch_save(symbol, until)
            return
        if sum(1 for u, w in pins.values() if u > now and w == "кандидат в разгон") >= config.PAPER_PUMP_WATCH_MAX:
            return
        pins[symbol] = (until, "кандидат в разгон")
        self._pump_watch_save(symbol, until, force=True)
        self._flow_dirty = True

    def _cand_info(self, symbol: str) -> dict | None:
        """Что детекторы видели у кандидата в последний раз (самый свежий замер из двух книг; до перезапуска — из базы)."""
        infos = [d.watch_info[symbol] for d in (getattr(self, "pump", None), getattr(self, "spike", None)) if d is not None and symbol in d.watch_info]
        old = getattr(self, "_watch_restored", {}).get(symbol)
        if old:
            infos.append(old)
        return max(infos, key=lambda i: i.get("ts", 0.0)) if infos else None

    def _pump_watch_save(self, symbol: str, until: float, force: bool = False) -> None:
        """Кандидата — в базу, чтобы закрепление пережило перезапуск (12.11: лестница TAIKO оборвалась на перезапуске, а рост
        к тому времени был уже ниже порога, и кандидатом монета снова не стала). Продление пишем не чаще раза в 5 минут."""
        db, saved = getattr(self, "db", None), getattr(self, "_watch_saved", None)
        if db is None or saved is None or (not force and until - saved.get(symbol, 0.0) < 300):
            return
        saved[symbol] = until
        try:
            db.execute("INSERT OR REPLACE INTO pump_watch(symbol, until, info) VALUES (?,?,?)",
                       (symbol, until, json.dumps(self._cand_info(symbol) or {}, ensure_ascii=False)))
            db.commit()
        except sqlite3.Error as e:
            self.log(f"! кандидат {symbol} не записан: {type(e).__name__}: {str(e)[:80]}")

    def _pump_watch_load(self) -> None:
        """На старте: кандидаты, закреплённые до перезапуска и ещё не истёкшие, — снова в запись стакана."""
        now = time.time()
        try:
            self.db.execute("DELETE FROM pump_watch WHERE until <= ?", (now,))
            self.db.commit()
            rows = [tuple(r) for r in self.db.execute("SELECT symbol, until, info FROM pump_watch")]
        except sqlite3.Error as e:
            self.log(f"! кандидаты из базы не прочитаны: {type(e).__name__}: {str(e)[:80]}")
            return
        for sym, until, info in rows:
            if sym in self.pump_pins:                       # уже закреплена как сделка
                continue
            self.pump_pins[sym] = (until, "кандидат в разгон")
            self._watch_saved[sym] = until
            try:
                info = json.loads(info) if info else {}
            except ValueError:
                info = {}
            if info.get("ts"):
                self._watch_restored[sym] = info
            self._flow_dirty = True

    def _pump_case(self, symbol: str, start: float, until: float, why: str = "сделка книги разгона") -> None:
        """Начало разгона (вход или пропуск по форме): стакан монеты пишем до `until`, а всё записанное по ней с суток до начала
        и до `until` сборщики не чистят («дело»). Вызывать под self.lock; до сборщиков дело доходит в _pump_book_sync."""
        pins = getattr(self, "pump_pins", None)
        if pins is None or not config.PAPER_PUMP_BOOK:
            return
        old = pins.get(symbol)
        if old and old[0] > until and old[1] not in ("кандидат в разгон", why):
            why = old[1]                                    # монета уже в сделке другой книги, и та кончится позже
        pins[symbol] = (max(until, old[0] if old else 0.0), why)
        self._pump_todo.append((symbol, start - config.PAPER_PUMP_KEEP_BEFORE_H * 3600, until))
        self._flow_dirty = True

    def pump_book_symbols(self, now: float | None = None) -> dict[str, str]:
        """Монеты, чей стакан сейчас пишется из-за разгона: символ → причина."""
        now = now or time.time()
        return {s: w for s, (u, w) in list(getattr(self, "pump_pins", {}).items()) if u > now}   # list(): словарь меняет поток тиков

    def pump_candidates(self, now: float | None = None) -> list[dict]:
        """Кандидаты в разгон для дашборда (12.11, автор): монеты, закреплённые в стакане как кандидаты,
        с тем, что детектор видел у них в последний раз, и с ответом, что будет, если условие выполнится: вход, пауза после
        прошлого сигнала или пропуск (разгон уже шёл, когда сканер стартовал). По убыванию оборота к норме."""
        now = now or time.time()
        det, book = getattr(self, "pump", None), getattr(self, "paper_pump", None)
        if det is None:
            return []
        spike, sbook = getattr(self, "spike", None), getattr(self, "paper_spike", None)
        rows = []
        for sym, why in self.pump_book_symbols(now).items():
            info = self._cand_info(sym)
            if not info or why == "сделка книги разгона":
                continue
            # Монета в сделке книги всплеска для книги разгона остаётся кандидатом, пока близка к её условию (12.11, DODOX:
            # после входа книги всплеска монета пропала из таблицы, хотя суточный оборот шёл к ×10 — «почему не в кандидатах»).
            if why != "кандидат в разгон" and now - info.get("ts", 0.0) > config.PAPER_PUMP_WATCH_H * 3600:
                continue
            pause = max(0.0, det.p.cooldown_h - (now - det.last.get(sym, 0.0)) / 3600)
            if book is not None and sym in book.positions:
                status = "уже в сделке"
            elif pause > 0:
                status = f"пауза после прошлого сигнала, ещё {pause:.0f} ч"
            elif sym in det.active:
                status = "условие выполнено, входа не будет: разгон уже шёл на старте сканера"
            else:
                status = "ждём условие"
            row = {"symbol": sym, "r24": info["r24"], "mult": info["mult"], "base": info["base"], "hot": info.get("hot", 0),
                   "high_age": info.get("high_age", 0.0), "shape": {"stale": "stale", "creep": "creep"}.get(info.get("shape", ""), "sharp"),
                   "price": info.get("price"), "seen": max(0.0, now - info["ts"]), "status": status}
            if spike is not None:                           # книга «всплеск часа»: оборот последнего часа к норме часа и что будет у неё
                row["k"] = spike.k.get(sym, info.get("k"))
                pause_k = max(0.0, spike.p.cooldown_h - (now - max(spike.last.get(sym, 0.0), det.last.get(sym, 0.0))) / 3600)
                if sbook is not None and sym in sbook.positions:
                    row["spike_status"] = "уже в сделке"
                elif pause_k > 0:
                    row["spike_status"] = f"пауза, ещё {pause_k:.0f} ч"
                elif info["mult"] >= spike.p.day_mult:
                    row["spike_status"] = "оборот суток набран — это вход книги разгона"
                elif sym in spike.active:
                    row["spike_status"] = "условие выполнено, входа не будет: всплеск уже шёл на старте сканера"
                else:
                    row["spike_status"] = "ждём всплеск часа"
            rows.append(row)
        rows.sort(key=lambda r: -r["mult"])
        return rows

    def _pump_book_sync(self) -> None:
        """После тика, уже без self.lock: пересмотреть подписки на стакан, если набор закреплённых изменился, и передать
        сборщикам новые «дела». Сборщик ещё не открыл базу — дело остаётся в очереди до следующего тика."""
        if not getattr(self, "flows", None) or not (getattr(self, "_flow_dirty", False) or getattr(self, "_pump_todo", None)):
            return
        with self.lock:
            todo, self._pump_todo = self._pump_todo, []
            dirty, self._flow_dirty = self._flow_dirty, False
            now = time.time()
            for s in [s for s, (u, _) in self.pump_pins.items() if u <= now]:   # истёкшие закрепления больше не нужны
                del self.pump_pins[s]
                getattr(self, "_watch_restored", {}).pop(s, None)
                if getattr(self, "_watch_saved", {}).pop(s, None) is not None and getattr(self, "db", None) is not None:
                    try:
                        self.db.execute("DELETE FROM pump_watch WHERE symbol=?", (s,))
                        self.db.commit()
                    except sqlite3.Error:
                        pass
        if dirty:
            self._refresh_flow()
        left = []
        for sym, t0, t1 in todo:
            ok = [c.keep_range(sym, t0, t1, "разгон") for c in self.flows.values()]
            if not all(ok):
                left.append((sym, t0, t1))
        if left:
            with self.lock:
                self._pump_todo = left + self._pump_todo

    def _pump_skipped(self, symbol: str, reason: str, m: dict, price: float, now: float) -> None:
        """Начало разгона, пропущенное по форме (stale — хай суток старый, creep — ползучий): в лог и в журнал пропусков."""
        self._pump_case(symbol, now, now + (config.PAPER_PUMP_HOLD_H + config.PAPER_PUMP_KEEP_AFTER_H) * 3600)
        why = (f"хай суток был {m.get('high_age', 0.0):.1f} ч назад" if reason == "stale"
               else f"ползучий разгон: горячих часов {m.get('hot', 0)}")
        self.log(f"· разгон: {symbol} пропущен ({why}; за сутки {m['r24'] * 100:+.0f}%, оборот ×{m['mult']:.0f} к норме)")
        journal = getattr(self, "journal", None)
        if journal:
            st = self.symbols.get(symbol) if hasattr(self, "symbols") else None
            turnover = getattr(getattr(st, "last", None), "turnover24h", 0.0) or 0.0
            journal.skip("pump", symbol, -1, price, now, reason, setup="разгон тихой монеты",
                         extra={"turnover": turnover, "pump": self._pump_extra(m)})

    def _paper_reset_if_requested(self) -> None:
        """Файл-запрос paper_reset.request (`pa paper --reset`) → сохранить все сделки и позиции бумажных книг в
        data/archive/paper-<время>/ и начать учёт заново. Открытые позиции в архиве оцениваются по текущим ценам."""
        req = config.DATA_DIR / PAPER_RESET_REQUEST
        if not req.exists():
            return
        try:
            label = req.read_text(encoding="utf-8", errors="replace").strip()[:80]
        except OSError:
            label = ""
        prices: dict[str, float] = {}
        try:
            prices = {s: t.last for s, t in self.api.tickers().items() if getattr(t, "last", 0)}
        except Exception as e:
            self.log(f"! сброс бумаги: цены для оценки открытых позиций не получены ({type(e).__name__}: {str(e)[:80]}) — сохраню позиции без оценки")
        try:
            res = archive_and_reset(self.db, config.DATA_DIR / "archive", prices, label=label)
        except Exception as e:
            self.log(f"! сброс бумаги не выполнен, книги не тронуты: {type(e).__name__}: {str(e)[:200]}")
            req.replace(req.with_suffix(".failed"))
            return
        req.replace(req.with_suffix(".done"))
        self.log(f"{time.strftime('%H:%M:%S')} {res['text']}")

    def _ctx_patch_if_requested(self) -> None:
        """Файл ctx_patch.request → дописать поле в снимки сделок и открытых позиций (ctx). Только до загрузки книг."""
        req = config.DATA_DIR / CTX_PATCH_REQUEST
        if not req.exists():
            return
        try:
            res = apply_ctx_patch(self.db, req)
        except Exception as e:
            self.log(f"! дозапись в снимки не выполнена, книги не тронуты: {type(e).__name__}: {str(e)[:200]}")
            req.replace(req.with_suffix(".failed"))
            return
        req.replace(req.with_suffix(".done"))
        self.log(f"{time.strftime('%H:%M:%S')} {res['text']}")

    def _funding_fix_if_requested(self) -> None:
        """Файл funding_fix.request (его пишет reports/2026-11-22-scripts/e4_make_fix.py) → исправить записанный фандинг сделок и
        открытых позиций по истории выплат биржи. Только до загрузки книг: потом их состояние живёт в памяти."""
        req = config.DATA_DIR / FUNDING_FIX_REQUEST
        if not req.exists():
            return
        try:
            res = apply_funding_fix(self.db, req)
        except Exception as e:
            self.log(f"! правка фандинга не выполнена, книги не тронуты: {type(e).__name__}: {str(e)[:200]}")
            req.replace(req.with_suffix(".failed"))
            return
        req.replace(req.with_suffix(".done"))
        self.log(f"{time.strftime('%H:%M:%S')} {res['text']}")

    def trades_list(self, book: str) -> list[dict] | None:
        """Все закрытые сделки книги, новые сверху (вкладки «закрыто» на дашборде); None — книги нет."""
        b = {"paper": self.paper, "setups": self.paper_setups, "scalp": self.paper_scalp, "rscalp": self.paper_rscalp,
             "pump": self.paper_pump, "spike": self.paper_spike, "liqp": self.paper_liqp, "multi": self.paper_multi}.get(book)
        if b is None:
            return None
        with self.lock:
            rows = b.closed_rows()
            if book == "spike":
                now = time.time()
                for r in rows:
                    r["pump"] = self._spike_fate(r["symbol"], r["entry_ts"], now)
            return rows

    def _new_state(self, sym: str) -> SymbolState:
        """Состояние монеты при первом появлении в тикерах; кулдауны алертов — из базы (см. _alert_seed в __init__)."""
        st = self.symbols[sym] = SymbolState(sym)
        st.alert_ts.update(getattr(self, "_alert_seed", {}).pop(sym, {}))
        return st

    # ---------- быстрый контур ----------
    def tick(self) -> None:
        try:
            tickers = self.api.tickers()
        except Exception as e:
            self.errors += 1
            self.log(f"! тикеры: {type(e).__name__}: {str(e)[:120]}")
            return
        self.ticks += 1
        check_clock = getattr(self.api, "check_clock", None)
        if check_clock:
            check_clock()                                     # расхождение часов с биржей: раз в 10 минут, остальные вызовы пустые
        now = time.time()
        with self.lock:
            for sym, t in tickers.items():
                st = self.symbols.get(sym)
                if st is None:
                    st = self._new_state(sym)
                st.add(t)
                # открытые бумажные позиции сопровождаем всегда — даже если оборот монеты упал ниже порогов (иначе стоп,
                # выход по времени и фандинг замирают; так застряла позиция по ONE, 09.11)
                if self.paper_setups and sym in self.paper_setups.positions:   # сопровождение позиций по сетапам
                    self.paper_setups.on_tick(sym, t.last, t.funding, now, t.next_funding)
                if self.paper_scalp and sym in self.paper_scalp.positions:     # и скальп-позиций
                    self.paper_scalp.on_tick(sym, t.last, t.funding, now, t.next_funding)
                if self.paper_rscalp and sym in self.paper_rscalp.positions:   # и ренж-скальпа
                    self.paper_rscalp.on_tick(sym, t.last, t.funding, now, t.next_funding)
                if self.paper_pump and sym in self.paper_pump.positions:       # и книги разгона
                    self.paper_pump.on_tick(sym, t.last, t.funding, now, t.next_funding)
                if self.paper_spike and sym in self.paper_spike.positions:
                    self.paper_spike.on_tick(sym, t.last, t.funding, now, t.next_funding)
                if self.paper_liqp and sym in self.paper_liqp.positions:       # и книги «разгон с ликвидациями»
                    self._liqp_safe(self.paper_liqp.on_tick, sym, t.last, t.funding, now, t.next_funding)
                if self.liqp_log and sym in self.liqp_log.pending:             # исходы разгонов из журнала: цена через 1, 4 и 24 часа
                    self._liqp_safe(self.liqp_log.on_tick, sym, t.last, now)
                if self.paper_multi and sym in self.paper_multi.positions:     # и мульти-бота
                    self._multi(self.paper_multi.on_tick, sym, t.last, t.funding, now, t.next_funding)
                held = bool(self.paper and sym in self.paper.positions)
                if held:
                    self.paper.on_tick(st, now)
                if t.turnover24h < config.MARKET_MIN_TURNOVER:
                    continue
                self._check_spike(st, now)
                self._check_zone(st, now)
                self._check_sweep(st, t.last, now)
                if self.edge_sweeps:
                    self._edge_sweep(st, t, now)
                if self.pump and self.paper_pump:
                    self._pump_fade(st, t, now)
                if self.liqp and self.paper_liqp and self.liqp_log:
                    self._liqp_safe(self._liq_pump, st, t, now)
                if self.paper_multi:          # мульти-бот: вход цены в зону коридора видит сам, независимо от позиций ренж-бота
                    self._multi(self.paper_multi.on_range, st, now, atr=lambda st=st: self._atr(st))
                if self.paper and not held:   # ренж-бот: порог оборота PAPER_MIN_TURNOVER проверяет сама книга и пишет пропуск в журнал
                    self.paper.on_tick(st, now)
            self._close_delisted(tickers, now)
        self._pump_book_sync()                # стакан монет разгона: подписки и «дела» — уже без блокировки

    # ---------- фитили между снимками цены ----------
    def _paper_books(self) -> list:
        return [b for b in (self.paper, self.paper_setups, self.paper_scalp, self.paper_rscalp, self.paper_pump, self.paper_spike, self.paper_liqp,
                            self.paper_multi) if b]

    def wick_worker(self, stop: threading.Event) -> None:
        """Стоп и цель по касанию (18.11, автор).
        Тик видит только последнюю цену раз в ~5 секунд; фитиль, который задел уровень и вернулся между двумя снимками,
        ему не виден. Этот поток по кругу берёт минутные свечи биржи по монетам с открытыми позициями (вес 1 за запрос) и
        закрывает позицию по уровню, если ход свечи его задел. Свеча, в которой позиция открыта, не смотрится — в ней есть
        цены до входа; её остаток закрывают обычные тики. После перезапуска минутки досматриваются с последней проверки
        позиции (до 1000 минут) — простой сканера тоже перестаёт прятать касания."""
        stats, err_ts = self.wick_stats, 0.0
        while not stop.is_set():
            t0 = time.time()
            with self.lock:
                held = sorted({s for b in self._paper_books() for s in b.positions})
            self._wick_seen = {s: t for s, t in self._wick_seen.items() if s in held}
            for sym in held:
                if stop.is_set():
                    return
                try:
                    self._wick_check(sym)
                except Exception as e:
                    stats["errors"] += 1
                    if time.time() - err_ts >= 60:
                        err_ts = time.time()
                        self.log(f"! фитили {sym}: {type(e).__name__}: {str(e)[:100]}")
            stats["cycle_s"], stats["symbols"], stats["ts"] = round(time.time() - t0, 1), len(held), time.time()
            stop.wait(max(1.0, config.PAPER_WICK_SEC - (time.time() - t0)))

    def _wick_check(self, sym: str) -> None:
        now = time.time()
        since = self._wick_seen.get(sym) or self._wick_boot.get(sym) or now
        bars = self.api.klines(sym, "1", int(min(1000, max(3, (now - since) // 60 + 3))))
        with self.lock:
            self._wick_apply(sym, bars, time.time())
        self._wick_seen[sym] = now
        self._wick_boot.pop(sym, None)

    def _wick_apply(self, sym: str, bars: list, now: float) -> None:
        """Минутки монеты → книги. Вызывать под self.lock."""
        st = self.symbols.get(sym)
        ref = st.last.last if st is not None and st.last else 0.0
        bars = [b for b in bars if b.l > 0 and b.h >= b.l]
        if not bars or not ref:
            return
        if abs(bars[-1].c / ref - 1) > 0.15:      # свечи не от той цены, по которой ведём позицию (другой актив под тем же именем, сбой) — не трогаем
            self.wick_stats["skipped"] += 1
            return
        for book in self._paper_books():
            pos = book.positions.get(sym)
            if pos is None:
                continue
            for b in bars:
                if b.ts < pos.entry_ts:           # свеча открылась до входа: в ней цены, которых позиция не видела
                    continue
                ts = min(now, b.ts + 60)
                reason = self._multi(book.on_wick, sym, b.l, b.h, ts) if book is self.paper_multi else book.on_wick(sym, b.l, b.h, ts)
                if reason:
                    self.wick_stats[reason] = self.wick_stats.get(reason, 0) + 1
                    break

    def _close_delisted(self, tickers: dict, now: float) -> None:
        """Контракт пропал из тикеров (делистинг, как ONEUSDT 09.11): позиция по нему иначе висит вечно с застывшей ценой и
        занимает место в лимите. Пропал дольше PAPER_DELIST_MIN минут — закрываем по последней известной цене («delisted»).
        Вызывать под self.lock."""
        if len(tickers) < 100:                                    # пустой/обрезанный ответ биржи — не повод закрывать всё
            return
        books = self._paper_books()
        held = {s for b in books for s in b.positions}
        for sym in list(self._missing):
            if sym in tickers or sym not in held:
                self._missing.pop(sym, None)
        for sym in held - set(tickers):
            first = self._missing.setdefault(sym, now)
            if now - first < config.PAPER_DELIST_MIN * 60:
                continue
            st = self.symbols.get(sym)
            price = st.last.last if st and st.last and st.last.last else self._fallback_price(sym)
            if not price:                                         # цены нет нигде — по входу не закрываем, ждём
                continue
            for b in books:
                if sym in b.positions:
                    b.close_delisted(sym, price, now)
            self._missing.pop(sym, None)

    def _fallback_price(self, sym: str) -> float:
        """После рестарта делистнутую монету сканер ни разу не видел — берём цену с фьючерсов Binance (там те же имена)."""
        try:
            import requests
            r = requests.get("https://fapi.binance.com/fapi/v1/ticker/price", params={"symbol": sym}, timeout=5)
            return float(r.json().get("price") or 0) if r.ok else 0.0
        except Exception:
            return 0.0

    def _check_spike(self, st: SymbolState, now: float) -> None:
        m = st.metrics()
        kind = spike_kind(m)
        if not kind:
            return
        if now - st.spike_ts < config.MARKET_SPIKE_COOLDOWN and st.spike.get("kind") == kind:
            st.spike = {**m, "kind": kind, "score": activity_score(m)}   # обновляем цифры, не время
            return
        st.spike_ts = now
        st.spike = {**m, "kind": kind, "score": activity_score(m)}
        detail = (f"{kind}: 5м {pct(m['r5'])} (z={m['z5']:.1f}) 15м {pct(m['r15'])} · OI 15м {pct(m['o15'])} "
                  f"1ч {pct(m['o60'])} · фандинг {pct(m['funding'], 3)}" if m["z5"] is not None else
                  f"{kind}: 5м {pct(m['r5'])} 15м {pct(m['r15'])} · OI 15м {pct(m['o15'])} 1ч {pct(m['o60'])} · "
                  f"фандинг {pct(m['funding'], 3)}")
        self._alert(st, "spike", detail, m, cooldown=config.MARKET_SPIKE_COOLDOWN, tg=self._tg_spike(st))

    def _check_zone(self, st: SymbolState, now: float) -> None:
        r = st.range
        if not r:
            st.zone = None
            return
        zone = r.zone(st.last.last, config.MARKET_ZONE)
        prev, st.zone = st.zone, zone
        if prev in ("break_up", "break_down") and zone not in (prev, None):   # вернулась в коридор после пробоя — ложный пробой, считаем сразу
            self._fast(st, "возврат в коридор после пробоя", now)
        if prev is None or zone == prev or zone == "middle":
            return
        names = {"top": "верхняя зона", "bottom": "нижняя зона", "break_up": "пробой вверх", "break_down": "пробой вниз"}
        detail = (f"{names[zone]}: {r.pos(st.last.last):.2f} коридора {fmt_price(r.lo)}–{fmt_price(r.hi)} "
                  f"({r.width * 100:.0f}%, {r.bars / 24:.0f} дн, касаний {r.top_touches}/{r.bot_touches})")
        good = min(r.top_touches, r.bot_touches) >= 2 and r.bars >= 72
        self._alert(st, f"zone_{zone}", detail, {"pos": r.pos(st.last.last), "lo": r.lo, "hi": r.hi},
                    cooldown=config.MARKET_ZONE_COOLDOWN, tg=good and st.last.turnover24h >= config.MARKET_ALERT_TURNOVER)

    def _alert(self, st: SymbolState, kind: str, detail: str, data: dict, cooldown: int, tg: bool) -> bool:
        """True, если алерт сработал (не подавлен кулдауном)."""
        now = time.time()
        if now - st.alert_ts.get(kind, 0) < cooldown:
            return False
        st.alert_ts[kind] = now
        a = {"ts": now, "symbol": st.symbol, "kind": kind, "detail": detail}
        self.alerts.appendleft(a)
        self.db.execute("INSERT INTO alerts(ts, symbol, kind, detail, data) VALUES (?,?,?,?,?)",
                        (now, st.symbol, kind, detail, json.dumps(data, default=str)))
        self.db.commit()
        self.log(f"{time.strftime('%H:%M:%S')} {st.symbol:<14} {kind:<12} {detail}")
        if tg and self.telegram and tg_enabled():
            icon = ("⚡" if kind == "spike" else "🧩" if kind.startswith("setup") else
                    "🌊" if kind in ("flow:burst", "flow:big_trade", "flow:big_cluster") else "🧱" if kind.startswith("flow:") else "📐")
            send_telegram(f"{icon} <b>{st.symbol}</b> {detail}\nцена {fmt_price(st.last.last)}, "
                          f"оборот ${st.last.turnover24h / 1e6:.0f}M")
        return True

    # ---------- медленный контур: боковики ----------
    def range_worker(self, stop: threading.Event) -> None:
        while not stop.is_set():
            with self.lock:  # сначала самые ликвидные
                syms = [s for s, st in sorted(self.symbols.items(), key=lambda kv: -(kv[1].last.turnover24h if kv[1].last else 0))
                        if st.last and st.last.turnover24h >= config.MARKET_MIN_TURNOVER]
            if not syms:
                stop.wait(5)
                continue
            t0 = time.time()
            if self.pump or self.liqp:
                self._refresh_tradfi(t0)       # сетевой запрос — здесь, вне self.lock (книги разгона не берут токены акций)
            n_setups = 0
            for i, sym in enumerate(syms):
                if stop.is_set():
                    return
                self.range_progress = (i + 1, len(syms))
                try:
                    bars = self.api.klines(sym, "60", 336)
                    r = detect_range(bars)
                except Exception as e:
                    self.log(f"! свечи {sym}: {type(e).__name__}: {str(e)[:100]}")
                    stop.wait(2)
                    continue
                with self.lock:
                    st = self.symbols[sym]
                    st.range, st.range_ts, st.bars = r, time.time(), bars
                    st.levels = level_refs(bars)
                    price = st.last.last if st.last else 0
                    if self.paper_setups and price and sym in self.paper_setups.positions:   # позициям без цели (открыты до 11.11) ставим её задним числом
                        self.paper_setups.ensure_targets(sym, self._atr(st), price, time.time())
                    if r:
                        self.db.execute("INSERT OR REPLACE INTO ranges VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                        (sym, r.lo, r.hi, r.bars, r.top_touches, r.bot_touches, r.drift, time.time(),
                                         price, r.pos(price), r.zone(price, config.MARKET_ZONE)))
                    else:
                        self.db.execute("DELETE FROM ranges WHERE symbol=?", (sym,))
                stop.wait(self._pace(sym))
                if st.last and st.last.turnover24h >= config.SETUP_MIN_TURNOVER:
                    n_setups += self._update_setups(st, stop)
            self.db.commit()
            self.range_cycle_ts = time.time()
            self._refresh_flow()   # после каждого цикла пересматриваем, какие монеты слушать в стакане
            self.log(f"{time.strftime('%H:%M:%S')} медленный цикл: боковиков {sum(1 for s in syms if self.symbols[s].range)} "
                     f"из {len(syms)}, сетапов {n_setups}, за {time.time() - t0:.0f}s")
            stop.wait(max(0, config.MARKET_RANGE_CYCLE - (time.time() - t0)))

    # ---------- сетапы: сходимость факторов ----------
    def _update_setups(self, st: SymbolState, stop: threading.Event) -> int:
        """Тянет OI и long/short, считает факторы; для кандидатов добирает дельту сделок. Возвращает число сетапов.
        Один поток за раз: медленный цикл и быстрый пересчёт по тику не должны считать одну монету одновременно."""
        with self.setups_lock:
            return self._update_setups_locked(st, stop)

    def _update_setups_locked(self, st: SymbolState, stop: threading.Event) -> int:
        sym = st.symbol
        try:
            st.oi_hist = self.api.open_interest_hist(sym)
            stop.wait(self._pace(sym))
            st.buy_ratio = self.api.account_ratio(sym)
            stop.wait(self._pace(sym))
        except Exception as e:
            self.log(f"! OI/LS {sym}: {type(e).__name__}: {str(e)[:100]}")
            return 0
        now = time.time()
        spike_text = None
        if st.spike_ts and now - st.spike_ts <= 3600:
            spike_text = f"всплеск {st.spike.get('kind')} {(now - st.spike_ts) / 60:.0f} мин назад"
        inp = Inputs(st.bars, st.oi_hist, st.last.funding, st.buy_ratio, None, st.range, spike_text)
        factors = compute_factors(inp)
        if sum(f.weight for f in factors) >= config.SETUP_MIN_SCORE - 1.5:   # кандидат — добираем дельту сделок
            try:
                inp.delta = self._tape_delta(sym)
                if inp.delta is None:                                            # ленты по монете нет — REST (у Binance это вес 20)
                    inp.delta = self.api.recent_trades(sym)
                    stop.wait(self._pace(sym))
                factors = compute_factors(inp)
            except Exception as e:
                self.log(f"! сделки {sym}: {type(e).__name__}: {str(e)[:100]}")
        setups = find_setups(sym, factors, st.last.last, now, config.SETUP_MIN_SCORE, lean_min=config.SETUP_LEAN_MIN, rng=inp.rng)
        if setups:
            self._score_setups(st, setups, factors)
        tg_ok = st.last.turnover24h >= config.SETUP_TG_MIN_TURNOVER   # в Telegram: оборот и балл от порогов SETUP_TG_*
        with self.lock:
            st.setups, st.setups_ts = setups, now
            names = {s.name for s in setups}
            for key in [k for k in self.setup_rows if k[0] == sym and k[1] not in names]:   # пропавшие — закрываем
                self.db.execute("UPDATE setups SET active=0, last_ts=? WHERE id=?", (now, self.setup_rows[key]["id"]))
                del self.setup_rows[key]
            for_setups: list = []   # карточки этого пересчёта, по которым должна действовать бумага по сетапам (балл от порога Telegram)
            for_scalp: list = []    # все сработавшие карточки со стрелкой — скальп-бот сам отберёт свои виды
            for s in setups:
                row = self.setup_rows.get((sym, s.name))
                factors_json = json.dumps([f.text for f in s.factors], ensure_ascii=False)
                arrow = {1: "↑", -1: "↓"}.get(s.bias, "·")
                hint = self._lean_hint(s)
                to_tg = tg_ok and s.score >= config.SETUP_TG_MIN_SCORE
                if row is None:   # появился
                    cur = self.db.execute(
                        "INSERT INTO setups(symbol, name, bias, score, factors, price, first_ts, last_ts, last_price) VALUES (?,?,?,?,?,?,?,?,?)",
                        (sym, s.name, s.bias, s.score, factors_json, s.price, now, now, s.price))
                    row = self.setup_rows[(sym, s.name)] = {"id": cur.lastrowid, "first_ts": now, "first_price": s.price,
                                                            "score": s.score, "tg_ts": None, "bias": s.bias, "bias_ts": now}
                    fired = self._alert(st, f"setup:{s.name}", f"{s.name} {arrow}{hint} балл {s.score}: " + "; ".join(s.texts[:4]),
                                        {"score": s.score, "factors": s.texts}, cooldown=config.SETUP_COOLDOWN, tg=to_tg)
                    if fired and s.bias:
                        for_scalp.append(s)
                    if fired and to_tg:   # карточка ушла в Telegram → бумажный бот по сетапам входит
                        for_setups.append(s)
                else:
                    old_bias = row.get("bias")
                    if old_bias and s.bias != old_bias and not getattr(s, "fixed", False):   # направление липкое (структурные карточки — нет: их стрелка от уровня): уровни — старшие ТФ, стрелка не должна дёргаться
                        held = now - row.get("bias_ts", row["first_ts"])   # на каждом импульсе внутри проторговки (мысль автора по MET)
                        if abs(s.lean) < config.SETUP_LEAN_FLIP or held < config.SETUP_BIAS_HOLD_H * 3600:
                            s.bias = old_bias                              # слабый или ранний перевес — оставляем прежнее
                            arrow = {1: "↑", -1: "↓"}.get(s.bias, "·")
                            hint = self._lean_hint(s)
                        else:
                            row["bias_ts"] = now
                    self.db.execute("UPDATE setups SET bias=?, score=?, factors=?, last_ts=?, last_price=? WHERE id=?",
                                    (s.bias, s.score, factors_json, now, s.price, row["id"]))
                    if to_tg and row["tg_ts"] is None:   # появился слабым и дорос до порога (или не был отправлен до рестарта)
                        grew = f" (вырос с {row['score']:g})" if s.score > row["score"] else ""
                        fired = self._alert(st, f"setup+:{s.name}", f"{s.name} {arrow}{hint} балл {s.score}{grew}: " + "; ".join(s.texts[:4]),
                                            {"score": s.score, "factors": s.texts, "from": row["score"]}, cooldown=config.SETUP_COOLDOWN, tg=True)
                        if fired:
                            for_setups.append(s)
                            if s.bias:
                                for_scalp.append(s)
                    elif to_tg and s.bias and old_bias not in (None, s.bias):   # карточка жива, но уклон сменился: для бумаги это новый сигнал
                        old_arrow = {1: "↑", -1: "↓"}.get(old_bias, "·")
                        if self._alert(st, f"setup~:{s.name}", f"{s.name}: уклон сменился {old_arrow}→{arrow}{hint}, балл {s.score}: " + "; ".join(s.texts[:4]),
                                       {"score": s.score, "factors": s.texts, "from_bias": old_bias}, cooldown=config.SETUP_COOLDOWN, tg=False):
                            for_scalp.append(s)
                        for_setups.append(s)
                    row["score"] = s.score
                    row["bias"] = s.bias
                if to_tg and row["tg_ts"] is None:   # отправлено (или подавлено кулдауном — второй раз не пробуем)
                    row["tg_ts"] = now
                    self.db.execute("UPDATE setups SET tg_ts=? WHERE id=?", (now, row["id"]))
            self.db.commit()
            self._paper_on_cards(st, for_setups, for_scalp, now, current=setups)
            if self.paper_setups and sym not in self._reconciled:   # после рестарта один раз: позиция против живой карточки → переворот
                self._reconciled.add(sym)
                pos = self.paper_setups.positions.get(sym)
                against = [s for s in setups if pos is not None and s.bias == -pos.side and tg_ok and s.score >= config.SETUP_TG_MIN_SCORE]
                if against:
                    s = max(against, key=lambda x: x.score)
                    self.paper_setups.on_setup(sym, s.name, s.bias, s.score, st.last.last, now, atr=self._atr(st), bars=st.bars, turnover=st.last.turnover24h)
        return len(setups)

    def _paper_on_cards(self, st: SymbolState, for_setups: list, for_scalp: list, now: float, current: list | None = None) -> None:
        """Карточки одного пересчёта монеты → бумажные книги. Вызывать под self.lock.
        current — все текущие карточки монеты (не только сработавшие сейчас). Если среди них есть и вверх, и вниз, сигнал
        противоречивый: бумага по сетапам не входит и не переворачивается (раньше открывала позицию по первой карточке и в ту же
        секунду закрывала по второй: 22 такие сделки за 08–10.11), скальп-бот тоже не входит (11.11, автор по INJ: лонг по
        «Ложному пробою вниз» в ту же секунду, что «Снят хай ↓» у верха коридора)."""
        price, atr, turnover = st.last.last, self._atr(st), st.last.turnover24h
        cards = [s for s in (current or []) + for_setups + for_scalp if s.bias]
        arrows = lambda bias: ", ".join(sorted({f"{s.name} {'↑' if s.bias > 0 else '↓'}" for s in cards if bias is None or s.bias == bias}))   # noqa: E731
        if self.paper_multi:                  # мульти-бот получает каждую карточку — встречные и прочее отсеивает своими фильтрами
            for s in for_setups:
                self._multi(self.paper_multi.on_setup, st.symbol, s.name, s.bias, s.score, price, now, atr=atr, bars=st.bars, turnover=turnover)
            for s in for_scalp:
                mpos = self._multi(self.paper_multi.on_card, st.symbol, s.name, s.bias, s.score, price, now, atr=atr, turnover=turnover, bars=st.bars)
                self._live_scalp_submit(mpos, st, now)     # мульти-бот взял сделку от скальпа → тот же вход на реальном (или пробном) счёте
        if self.paper_setups and for_setups:
            if config.PAPER_SETUP_SKIP_CONFLICT and len({s.bias for s in cards}) > 1:
                self.log(f"{time.strftime('%H:%M:%S')} 🧾 {st.symbol}: у монеты карточки в обе стороны ({arrows(None)}) — бумага по сетапам не действует")
                journal = getattr(self, "journal", None)
                for s in for_setups if journal else []:
                    journal.skip("setups", st.symbol, 1 if s.bias > 0 else -1, price, now, "conflict", s.name)
            else:
                for s in for_setups:
                    self.paper_setups.on_setup(st.symbol, s.name, s.bias, s.score, price, now, atr=atr, bars=st.bars, turnover=turnover)
        if self.paper_scalp:
            for s in for_scalp:
                conflict = arrows(-s.bias) if config.PAPER_SCALP_SKIP_CONFLICT else ""
                self.paper_scalp.on_card(st.symbol, s.name, s.bias, s.score, price, now, atr=atr, turnover=turnover, conflict=conflict, bars=st.bars)

    @staticmethod
    def _atr(st: SymbolState) -> float | None:
        """ATR(14) по закрытым часовым свечам монеты (последняя свеча st.bars — текущая, незакрытая)."""
        closed = st.bars[:-1]
        return atr14(closed) if len(closed) >= 20 else None

    # ---------- лента и стакан (learn.flow) ----------
    def flow_symbols(self) -> tuple[list[str], dict[str, str]]:
        """Кого слушать: ядро по обороту + проснувшиеся монеты (всплеск за LEARN_FLOW_WAKE_H часов или живой сетап с баллом
        от порога Telegram). Проснулся игрок — самое время смотреть его стакан и ленту."""
        now = time.time()
        why: dict[str, str] = {}
        with self.lock:
            liquid = [st for st in self.symbols.values()
                      if st.last and config.MARKET_MIN_TURNOVER <= st.last.turnover24h <= config.LEARN_FLOW_MAX_TURNOVER
                      and st.symbol not in config.LEARN_FLOW_EXCLUDE]   # без тяжей
            seeds = {st.symbol: st.last.turnover24h for st in self.symbols.values() if st.last}
            core = [st.symbol for st in sorted(liquid, key=lambda s: -s.last.turnover24h)[:config.LEARN_FLOW_TOP]]
            awake = []
            for st in liquid:
                spike = st.spike_ts and now - st.spike_ts <= config.LEARN_FLOW_WAKE_H * 3600
                hot = [s for s in st.setups if s.score >= config.SETUP_TG_MIN_SCORE]
                if spike or hot:
                    why[st.symbol] = (f"всплеск {st.spike.get('kind', '')} {(now - st.spike_ts) / 60:.0f} мин назад" if spike
                                      else f"сетап {hot[0].name} балл {hot[0].score:g}")
                    awake.append((max(st.spike_ts or 0, max((s.ts for s in hot), default=0)), st.symbol))
        awake.sort(reverse=True)
        pinned = [s for s, until in self.flow_pins.items() if until > now]
        for s in pinned:
            why.setdefault(s, "по кнопке «следить»")
        pump = self.pump_book_symbols(now)                # монеты разгона: сначала сделки книги, потом кандидаты
        for s, w in pump.items():
            why[s] = w
        pinned = list(dict.fromkeys([s for s, w in pump.items() if w != "кандидат в разгон"] + pinned + list(pump)))
        chosen = list(dict.fromkeys(core + pinned + [s for _, s in awake]))[: config.LEARN_FLOW_TOP + config.LEARN_FLOW_DYNAMIC]
        self._flow_seeds = seeds                      # обороты по всем монетам: у ленты без стакана пороги тоже свои
        return chosen, why

    def tape_symbols(self, collector) -> list[str]:
        """Лента без стакана по всем монетам, кроме тяжей: крупные сделки, выносы и перетягивания видны на любом графике
        (мысль автора по MET).
        Binance Futures берёт всё, что у него торгуется (фильтр по бирже делает коллектор), Bybit — остальное (акции, золото,
        мелочь), спот без этого. По убыванию оборота: если упрёмся в LEARN_FLOW_TAPE_MAX, отпадает самое мелкое."""
        if not config.LEARN_FLOW_TAPE_ALL or collector.exchange == "binance_spot":
            return []
        with self.lock:
            syms = [st.symbol for st in sorted(self.symbols.values(), key=lambda s: -(s.last.turnover24h if s.last else 0.0))
                    if st.symbol not in config.LEARN_FLOW_EXCLUDE]
        fut = self.flows.get("binance_fut")
        if collector.exchange == "bybit" and fut is not None:
            syms = [s for s in syms if not fut.adapter.supports(s)]
        return syms

    @property
    def flow(self):
        """Основной коллектор (Binance Futures, если включён, иначе Binance Spot, иначе Bybit) — для совместимости."""
        return self.flows.get("binance_fut") or self.flows.get("binance_spot") or self.flows.get("bybit")

    def collector_for(self, symbol: str):
        """Какой коллектор слушает монету: Binance (перпы, потом спот) в приоритете, Bybit — если на Binance её нет."""
        for name in ("binance_fut", "binance_spot", "bybit"):
            c = self.flows.get(name)
            if c is not None and symbol in c.trades:
                return c
        return None

    def pin_flow(self, symbol: str, hours: float | None = None) -> dict:
        """Кнопка «следить в стакане»: монета попадает в коллекторы на hours часов, подписка сразу."""
        symbol = symbol.upper()
        if symbol not in self.symbols:
            return {"ok": False, "error": "монета неизвестна"}
        if not self.flows:
            return {"ok": False, "error": "коллектор ленты в этом процессе не запущен"}
        self.flow_pins[symbol] = time.time() + (hours or config.LEARN_FLOW_PIN_H) * 3600
        self._refresh_flow()
        c = self.collector_for(symbol)
        return {"ok": True, "symbol": symbol, "until": self.flow_pins[symbol], "collected": c is not None, "exchange": c.exchange if c else None}

    @staticmethod
    def _tg_spike(st: SymbolState) -> bool:
        """Всплески цены/OI в Telegram только при MARKET_SPIKE_TELEGRAM=1 (08.11: спам, 296 штук за день); в дашборде и ленте алертов они остаются."""
        return config.MARKET_SPIKE_TELEGRAM and st.last.turnover24h >= config.MARKET_ALERT_TURNOVER

    @staticmethod
    def _tg_flow(ev: dict) -> bool:
        """Сигнал ленты в Telegram: включено, уровень от порога и вид из LEARN_FLOW_TG_KINDS. Перетягивания и одиночные крупные
        сделки по умолчанию не идут (08.11: за день 166 перетягиваний и 52 сделки)."""
        return (config.LEARN_FLOW_TELEGRAM and ev.get("strength", 1) >= config.LEARN_FLOW_ALERT_MIN_STRENGTH
                and ev.get("kind") in config.LEARN_FLOW_TG_KINDS)

    def on_flow_event(self, ev: dict) -> None:
        """Сигнал ленты/стакана от коллектора → алерт (раздел «Сигналы», лента алертов, сильные — в Telegram)."""
        with self.lock:
            st = self.symbols.get(ev["symbol"])
        if st is None or st.last is None:
            return
        now = time.time()
        dkey = f"flowtg:{ev['kind']}:{ev.get('side', '')}"                           # то же событие с другой биржи в Telegram не дублируем
        dup = now - st.alert_ts.get(dkey, 0) < 180
        tg = self._tg_flow(ev) and not dup
        if tg:
            st.alert_ts[dkey] = now
        self._alert(st, f"flow:{ev['kind']}", ev["text"], {k: v for k, v in ev.items() if k != "text"}, cooldown=0, tg=tg)

    def _refresh_flow(self) -> None:
        if not self.flows:
            return
        try:
            chosen, why = self.flow_symbols()
            detail = set(self.pump_book_symbols())         # у монет разгона к срезу стакана пишется лестница уровней
            for c in self.flows.values():
                added, removed = c.set_symbols(chosen, why, getattr(self, "_flow_seeds", None), tape=self.tape_symbols(c))
                c.set_detail(detail)
                if added or removed:
                    self.log(f"{time.strftime('%H:%M:%S')} лента {c.label}: стакан по {len(c.symbols)} монетам, лента ещё по {len(c.tape)}"
                             + (" · +" + ", ".join(f"{s} ({why.get(s, 'ядро')})" for s in added) if added else "")
                             + (" · −" + ", ".join(removed) if removed else ""))
        except Exception as e:
            self.log(f"! лента: {type(e).__name__}: {str(e)[:100]}")

    def flow_state(self) -> dict:
        """Для вкладки «Лента»: таблицы — с основного источника, сигналы и перетягивания — со всех, статус по каждому."""
        from ..learn.flow import flow_recent
        primary = self.flow
        out = flow_recent(primary.db_path if primary else config.LEARN_DIR / "flow.db")
        tables = {"bursts": lambda r: -r["ts"], "big_trades": lambda r: -r["ts"], "walls": lambda r: -r["first_ts"],
                  "delta": lambda r: -abs(r["buy"] - r["sell"])}
        for key in tables:
            for r in out.get(key, []):
                r["exchange"] = primary.exchange if primary else "bybit"
        signals, camps, statuses, walls = [], [], [], []
        now = time.time()
        for c in self.flows.values():
            if c is not primary:                                          # вторая биржа: те же таблицы, строки с пометкой биржи
                sec = flow_recent(c.db_path)
                signals += sec.get("signals", [])
                for key, order in tables.items():
                    extra = [{**r, "exchange": c.exchange} for r in sec.get(key, [])]
                    if extra:
                        out[key] = sorted(out.get(key, []) + extra, key=order)[:80]
            st = c.status()
            statuses.append(st)
            camps += st.get("campaigns", [])
            with c.lock:
                walls += [{"symbol": w.symbol, "exchange": c.exchange, "side": w.side, "price": w.price, "usd": w.usd_max, "age_s": now - w.first_ts}
                          for tr in c.walls.values() for w in tr.active.values() if now - w.first_ts >= 60]
        out["signals"] = sorted(out.get("signals", []) + signals, key=lambda x: -x["ts"])[:60]
        out["statuses"] = statuses
        out["status"] = statuses[0] if statuses else None
        if out["status"] is not None:
            out["status"] = {**out["status"], "campaigns": camps}
        out["active_walls"] = sorted(walls, key=lambda w: -w["usd"])[:40]
        return out

    # ---------- learn-модель: строка «модель» на карточках ----------
    def _maybe_reload_model(self) -> None:
        """Раз в 10 минут смотрим, не переобучили ли модель (pa learn train пишет новый model.pkl)."""
        now = time.time()
        if now - self.model_checked < 600:
            return
        self.model_checked = now
        try:
            mtime = self.model_path.stat().st_mtime if self.model_path.exists() else 0.0
        except OSError:
            return
        if mtime != self.model_mtime:
            self.model, self.model_mtime = load_model(self.model_path, log=self.log), mtime
            self.log(f"{time.strftime('%H:%M:%S')} модель {'перечитана' if self.model else 'убрана'}: {self.model_path}")

    def _score_setups(self, st: SymbolState, setups: list[Setup], factors) -> None:
        self._maybe_reload_model()
        if not self.model or len(st.bars) < 48:
            return
        try:
            btc = self.symbols.get("BTCUSDT")
            bb = btc.bars if btc else []
            b4 = bb[-1].c / bb[-5].c - 1 if len(bb) > 5 else 0.0
            b24 = bb[-1].c / bb[-25].c - 1 if len(bb) > 25 else 0.0
            feats = make_features(st.bars, factors, st.range, st.oi_hist, st.buy_ratio, None, st.last.funding, st.last.funding,
                                  b4, b24, time.time())
            for s in setups:
                s.model = self.model.predict({**feats, "score": s.score, "bias": float(s.bias)}, s.name)
        except Exception as e:
            self.log(f"! модель {st.symbol}: {type(e).__name__}: {str(e)[:80]}")

    # ---------- состояние для дашборда ----------
    def state(self) -> dict:
        now = time.time()
        with self.lock:
            liquid = [st for st in self.symbols.values()
                      if st.last and st.last.turnover24h >= config.MARKET_MIN_TURNOVER]
            activity = []
            for st in liquid:
                if st.spike_ts and now - st.spike_ts <= 3600:
                    m = st.metrics()
                    activity.append({"symbol": st.symbol, "age_min": (now - st.spike_ts) / 60, "kind": st.spike["kind"],
                                     "score": activity_score(m), **m})
            activity.sort(key=lambda a: (-a["score"], a["age_min"]))
            allm = [st.metrics() | {"symbol": st.symbol} for st in liquid]
            # пока истории меньше 15 мин — ранжируем по часу (из тикера) и по 5 мин OI
            movers = sorted(allm, key=lambda m: -abs(m["r15"] if m["r15"] is not None else (m["r60"] or 0) / 2))[:15]
            oi_movers = sorted((m for m in allm if (m["o15"] if m["o15"] is not None else m["o5"]) is not None),
                               key=lambda m: -abs(m["o15"] if m["o15"] is not None else m["o5"]))[:15]
            ranges = []
            for st in liquid:
                r = st.range
                if not r:
                    continue
                p = st.last.last
                ranges.append({"symbol": st.symbol, "price": p, "lo": r.lo, "hi": r.hi, "width": r.width,
                               "days": r.bars / 24, "top": r.top_touches, "bot": r.bot_touches, "drift": r.drift,
                               "pos": r.pos(p), "zone": r.zone(p, config.MARKET_ZONE), "quality": r.quality,
                               "turnover": st.last.turnover24h, "funding": st.last.funding, "r60": st.metrics()["r60"]})
            ranges.sort(key=lambda r: -r["quality"])
            hist = max((len(st.minutes) for st in liquid), default=0)
            setups = []
            for st in liquid:
                for s in st.setups:
                    row = self.setup_rows.get((st.symbol, s.name), {})
                    first_price = row.get("first_price") or s.price
                    setups.append({"symbol": st.symbol, "name": s.name, "bias": s.bias, "score": s.score,
                                   "factors": s.texts, "model": s.model, "price": st.last.last, "first_ts": row.get("first_ts", s.ts),
                                   "first_price": first_price, "since": st.last.last / first_price - 1 if first_price else 0,
                                   "turnover": st.last.turnover24h, "ts": s.ts})
            setups.sort(key=lambda s: (-s["score"], -s["first_ts"]))
            paper = paper_setups = paper_scalp = paper_rscalp = paper_pump = paper_spike = None
            paper_multi = None
            if self.paper_multi:
                prices = {s: self.symbols[s].last.last for s in self.paper_multi.positions if s in self.symbols and self.symbols[s].last}
                paper_multi = self._multi(self.paper_multi.summary, prices)
            if self.paper:
                prices = {s: self.symbols[s].last.last for s in self.paper.positions if s in self.symbols and self.symbols[s].last}
                paper = self.paper.summary(prices)
            if self.paper_setups:
                prices = {s: self.symbols[s].last.last for s in self.paper_setups.positions if s in self.symbols and self.symbols[s].last}
                paper_setups = self.paper_setups.summary(prices)
            if self.paper_scalp:
                prices = {s: self.symbols[s].last.last for s in self.paper_scalp.positions if s in self.symbols and self.symbols[s].last}
                paper_scalp = self.paper_scalp.summary(prices)
            if self.paper_rscalp:
                prices = {s: self.symbols[s].last.last for s in self.paper_rscalp.positions if s in self.symbols and self.symbols[s].last}
                paper_rscalp = self.paper_rscalp.summary(prices)
                paper_rscalp["by_edge"] = edge_stats(self.paper_rscalp.trades, paper_rscalp["open"])   # итог по форме входа
                paper_rscalp["edge_params"] = vars(ShapeParams())
            if self.paper_pump:
                prices = {s: self.symbols[s].last.last for s in self.paper_pump.positions if s in self.symbols and self.symbols[s].last}
                paper_pump = self.paper_pump.summary(prices)
                paper_pump["by_shape"] = shape_stats(self.paper_pump.trades, paper_pump["open"])   # две теории на одних сделках
                paper_pump["book_watch"] = sorted(({"symbol": s, "why": w} for s, w in self.pump_book_symbols(now).items()),
                                                  key=lambda r: (r["why"] == "кандидат в разгон", r["symbol"]))   # чей стакан пишется
                paper_pump["candidates"] = self.pump_candidates(now)   # кто близко к разгону и что с ним будет
                paper_pump["detector"] = {**self.pump.stats, "params": {"rise": self.pump.p.rise, "mult": self.pump.p.mult,
                                                                         "min_base": self.pump.p.min_base, "max_base": self.pump.p.max_base,
                                                                         "cooldown_h": self.pump.p.cooldown_h,
                                                                         "max_high_age_h": self.pump.p.max_high_age_h,
                                                                         "hot_mult": self.pump.p.hot_mult, "max_hot_hours": self.pump.p.max_hot_hours,
                                                                         "skip_shape": self.pump.p.skip_shape,
                                                                         "watch_rise": self.pump.p.watch_rise, "watch_mult": self.pump.p.watch_mult,
                                                                         "calm_atr": config.PAPER_PUMP_CALM_ATR},
                                          "active": len(self.pump.active), "tradfi": len(self.tradfi)}
            if self.paper_spike and self.spike:
                prices = {s: self.symbols[s].last.last for s in self.paper_spike.positions if s in self.symbols and self.symbols[s].last}
                paper_spike = self.paper_spike.summary(prices)
                paper_spike["by_fate"] = self._spike_fates(paper_spike["open"], now)
                for r in paper_spike["closed"]:
                    r["pump"] = self._spike_fate(r["symbol"], r["entry_ts"], now)
                paper_spike["detector"] = {**self.spike.stats, "active": len(self.spike.active),
                                           "params": {"rise": self.spike.p.rise, "hour_mult": self.spike.p.hour_mult, "day_mult": self.spike.p.day_mult,
                                                      "cooldown_h": self.spike.p.cooldown_h, "watch_hour_mult": self.spike.p.watch_hour_mult}}
            paper_liqp = self._liqp_safe(self._liqp_state, now) if (self.paper_liqp and self.liqp and self.liqp_log) else None
            return {"ts": now, "uptime_min": (now - self.started) / 60, "ticks": self.ticks, "errors": self.errors,
                    "paper": paper, "paper_setups": paper_setups, "paper_scalp": paper_scalp, "paper_rscalp": paper_rscalp,
                    "paper_pump": paper_pump, "paper_spike": paper_spike, "paper_liqp": paper_liqp, "paper_multi": paper_multi,
                    "paper_since": self.paper_since,
                    "wicks": dict(self.wick_stats) if self.wick_stats is not None else None,
                    "clock_offset": getattr(self.api, "clock_offset", None),
                    "direction": self.direction.state() if self.direction else None,
                    "multi_sides": self.multi_sides.state() if self.multi_sides else None,
                    "live": self.live.summary() if getattr(self, "live", None) else None,
                    "live_scalp": self.live_scalp.summary() if getattr(self, "live_scalp", None) else None,
                    "live_rscalp": self.live_rscalp.summary() if getattr(self, "live_rscalp", None) else None,
                    "symbols": len(self.symbols), "liquid": len(liquid), "history_min": hist,
                    "range_cycle_ts": self.range_cycle_ts, "range_progress": self.range_progress,
                    "setups": setups,
                    "activity": activity, "movers": movers, "oi_movers": oi_movers, "ranges": ranges, "min_turnover": config.MARKET_MIN_TURNOVER,
                    "review_left": self.review_left(),
                    "alerts": list(self.alerts)[:60]}

    # ---------- данные для графика одной монеты ----------
    def chart_data(self, symbol: str, interval: str = "60", limit: int = 400) -> dict | None:
        symbol = symbol.upper()
        with self.lock:
            st = self.symbols.get(symbol)
        if st is None or st.last is None:
            return None
        cache = getattr(self, "_chart_cache", None)
        if cache is None:
            cache = self._chart_cache = {}
        key = (symbol, interval)
        now = time.time()
        venue, ex_sym, scale = self.chart_venue(symbol)
        if key not in cache or now - cache[key][0] > 30:
            cache[key] = (now, self._chart_bars(symbol, interval, limit, venue))
        bars = cache[key][1]
        with self.lock:
            r = st.range
            price = st.last.last
            m = st.metrics()
            setups = []
            for s in st.setups:
                row = self.setup_rows.get((symbol, s.name), {})
                setups.append({"name": s.name, "bias": s.bias, "score": s.score, "factors": s.texts, "model": s.model,
                               "first_ts": row.get("first_ts", s.ts), "first_price": row.get("first_price", s.price)})
            paper = None
            if self.paper and symbol in self.paper.positions:
                p = self.paper.positions[symbol]
                paper = {"side": "long" if p.side > 0 else "short", "entry": p.entry, "entry_ts": p.entry_ts,
                         "stop": p.stop, "tp": p.tp, "pnl": p.unrealized(price)}
            trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                       "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason}
                      for t in (self.paper.trades if self.paper else []) if t.symbol == symbol]
            paper_setup = None
            if self.paper_setups and symbol in self.paper_setups.positions:
                q = self.paper_setups.positions[symbol]
                paper_setup = {"side": "long" if q.side > 0 else "short", "entry": q.entry, "entry_ts": q.entry_ts,
                               "stop": q.stop, "tp": q.tp, "pnl": q.unrealized(price), "setup": q.setup, "score": q.score}
            setup_trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                             "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason, "setup": t.setup}
                            for t in (self.paper_setups.trades if self.paper_setups else []) if t.symbol == symbol]
            paper_scalp = None
            if self.paper_scalp and symbol in self.paper_scalp.positions:
                q = self.paper_scalp.positions[symbol]
                paper_scalp = {"side": "long" if q.side > 0 else "short", "entry": q.entry, "entry_ts": q.entry_ts,
                               "stop": q.stop, "tp": q.tp, "pnl": q.unrealized(price), "setup": q.setup, "score": q.score}
            scalp_trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                             "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason, "setup": t.setup}
                            for t in (self.paper_scalp.trades if self.paper_scalp else []) if t.symbol == symbol]
            paper_rscalp = None
            if self.paper_rscalp and symbol in self.paper_rscalp.positions:
                q = self.paper_rscalp.positions[symbol]
                paper_rscalp = {"side": "long" if q.side > 0 else "short", "entry": q.entry, "entry_ts": q.entry_ts,
                                "stop": q.stop, "tp": q.tp, "pnl": q.unrealized(price), "setup": q.setup, "score": q.score}
            rscalp_trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                              "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason, "setup": t.setup}
                             for t in (self.paper_rscalp.trades if self.paper_rscalp else []) if t.symbol == symbol]
            paper_pump = None
            if self.paper_pump and symbol in self.paper_pump.positions:
                q = self.paper_pump.positions[symbol]
                paper_pump = {"side": "long" if q.side > 0 else "short", "entry": q.entry, "entry_ts": q.entry_ts,
                              "stop": q.stop, "tp": q.tp, "pnl": q.unrealized(price), "setup": q.setup, "score": q.score}
            pump_trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                            "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason, "setup": t.setup}
                           for t in (self.paper_pump.trades if self.paper_pump else []) if t.symbol == symbol]
            paper_spike = None
            if self.paper_spike and symbol in self.paper_spike.positions:
                q = self.paper_spike.positions[symbol]
                paper_spike = {"side": "long" if q.side > 0 else "short", "entry": q.entry, "entry_ts": q.entry_ts,
                               "stop": q.stop, "tp": q.tp, "pnl": q.unrealized(price), "setup": q.setup, "score": q.score}
            spike_trades = [{"side": "long" if t.side > 0 else "short", "entry_ts": t.entry_ts, "exit_ts": t.exit_ts,
                             "entry": t.entry, "exit": t.exit, "pnl": t.pnl, "ret": t.ret, "reason": t.reason, "setup": t.setup}
                            for t in (self.paper_spike.trades if self.paper_spike else []) if t.symbol == symbol]
            alerts = [a for a in self.alerts if a["symbol"] == symbol][:15]
        from ..learn.flow import flow_for_chart
        since = bars[0].ts if bars else time.time() - 86400
        listening = [c for c in self.flows.values() if symbol in c.trades]           # кто слушает монету: Binance и/или Bybit
        sources = listening or list(self.flows.values())
        flow: dict = {"collected": bool(listening), "exchange_label": " + ".join(c.label for c in listening),
                      "book_label": " + ".join(c.label for c in listening if symbol in c.books),   # пусто — у монеты только лента
                      "active_walls": [], "campaign": None, "typical_minute": None}
        merged: dict[str, list] = {}
        delta: dict[int, dict] = {}
        for path, ex in ([(c.db_path, c.exchange) for c in sources] or [(config.LEARN_DIR / "flow.db", "bybit")]):
            part = flow_for_chart(path, symbol, since)
            for key in ("big_trades", "bursts", "walls", "signals", "liqs"):
                merged[key] = merged.get(key, []) + [{**row, "exchange": ex} for row in part.get(key, [])]
            for row in part.get("delta", []):                                         # дельта по минутам — сумма по биржам
                d = delta.setdefault(row["ts"], {"ts": row["ts"], "buy": 0.0, "sell": 0.0})
                d["buy"] += row["buy"]
                d["sell"] += row["sell"]
        flow["big_trades"] = sorted(merged.get("big_trades", []), key=lambda r: -r["ts"])[:120]
        # выносы: самые крупные за весь график (раньше — последние 60, и на часовом графике метки были только у правого края);
        # страница сама собирает соседние в одну метку и оставляет на видимом участке несколько крупнейших
        flow["bursts"] = sorted(sorted(merged.get("bursts", []), key=lambda r: -r["usd"])[:600], key=lambda r: -r["ts"])
        flow["walls"] = sorted(merged.get("walls", []), key=lambda r: -r["usd"])[:40]
        flow["signals"] = sorted(merged.get("signals", []), key=lambda r: -r["ts"])[:60]
        flow["liqs"] = sorted(merged.get("liqs", []), key=lambda r: -r["ts"])[:80]
        flow["delta"] = [delta[k] for k in sorted(delta)]
        now = time.time()
        flow.update(self._flow_live(symbol, listening, now, venue))
        flow["pinned_until"] = self.flow_pins.get(symbol)
        marks = self.marks.list(symbol, limit=100)
        return {"symbol": symbol, "interval": interval, "price": price, "ticker": m, "flow": flow, "marks": marks, "flow_ts": now,
                "zones": self.zones_for(symbol, st), "venue": venue, "ws_symbol": ex_sym, "scale": scale,
                "bars": [[b.ts, b.o, b.h, b.l, b.c, b.v] for b in bars],
                "range": {"lo": r.lo, "hi": r.hi, "bars": r.bars, "top": r.top_touches, "bot": r.bot_touches,
                          "zone": r.zone(price, config.MARKET_ZONE), "pos": r.pos(price)} if r else None,
                "setups": setups, "paper": paper, "trades": trades, "paper_setup": paper_setup, "setup_trades": setup_trades,
                "paper_scalp": paper_scalp, "scalp_trades": scalp_trades,
                "paper_rscalp": paper_rscalp, "rscalp_trades": rscalp_trades,
                "paper_pump": paper_pump, "pump_trades": pump_trades,
                "paper_spike": paper_spike, "spike_trades": spike_trades,
                "alerts": alerts}

    def chart_venue(self, symbol: str) -> tuple[str, str, float]:
        """Откуда графику брать свечи и живой поток (выбор автора 08.11: Binance, где монета там есть): Binance Futures — лента там
        в разы больше и WebSocket открывается прямо из браузера; иначе Bybit (акции, золото, мелочь). Возвращает (биржа, имя пары
        на бирже, множитель цены к нашему имени — для контрактов вида 1000X)."""
        venue_of = getattr(self.api, "venue", None)
        if venue_of is not None:                       # Market: биржа монеты известна по вселенным, имена совпадают
            return venue_of(symbol), symbol, 1.0
        fut = self.flows.get("binance_fut")
        if fut is not None and fut.adapter.supports(symbol):
            ex = fut.adapter.ex_name(symbol)
            return "binance_fut", ex, fut.adapter.our_name(ex)[1]
        return "bybit", symbol, 1.0

    def _chart_bars(self, symbol: str, interval: str, limit: int, venue: str):
        """Свечи для графика с биржи venue; если Binance не ответил — с Bybit (цены те же)."""
        if hasattr(self.api, "venue"):                 # Market сам ходит на биржу монеты; если она не ответила — другая (цены те же)
            try:
                return self.api.klines(symbol, interval, limit)
            except Exception as e:
                other = self.api.bybit if self.api.venue(symbol) == "binance_fut" else self.api.binance
                self.log(f"! график {symbol}: свечи {venue}: {type(e).__name__}: {str(e)[:60]} — пробую другую биржу")
                return other.klines(symbol, interval, limit)
        if venue == "binance_fut":
            try:
                from .binance import BinanceFut
                from .bybit import Bar
                api = getattr(self, "_binance", None) or BinanceFut()
                self._binance = api
                ex_sym = self.flows["binance_fut"].adapter.ex_name(symbol)
                k = self.flows["binance_fut"].adapter.our_name(ex_sym)[1]
                bars = api.klines(ex_sym, interval, limit)
                if k != 1.0:
                    bars = [Bar(b.ts, b.o * k, b.h * k, b.l * k, b.c * k, b.v / k, b.turnover) for b in bars]
                if bars:
                    return bars
            except Exception as e:
                self.log(f"! график {symbol}: свечи Binance: {type(e).__name__}: {str(e)[:60]} — беру Bybit")
        return self.api.klines(symbol, interval, limit)

    # ---------- разбор сделок: тренажёр (09.11) ----------
    def _review_rows(self, sql: str, cols: tuple[str, ...]) -> list[dict]:
        try:
            return [dict(zip(cols, tuple(r))) for r in self.db.execute(sql)]
        except sqlite3.OperationalError:                 # бумага выключена — таблиц нет
            return []

    def review_queue(self, include_done: bool = False) -> list[dict]:
        """Входы обоих бумажных ботов — закрытые сделки и открытые позиции, новые первыми, без уже разобранных."""
        done = set() if include_done else self.reviews.done_keys()
        bots, with_open = config.REVIEW_BOTS, config.REVIEW_INCLUDE_OPEN   # по умолчанию только закрытые сделки бота по сетапам (автор 09.11)
        return merge_queue(
            self._review_rows("SELECT symbol, side, entry_ts, entry, exit, ret, reason, lo, hi FROM paper_trades ORDER BY entry_ts DESC LIMIT 500",
                              ("symbol", "side", "entry_ts", "entry", "exit", "ret", "reason", "lo", "hi")) if "range" in bots else [],
            self._review_rows("SELECT symbol, side, entry_ts, entry, stop, tp, lo, hi FROM paper_positions",
                              ("symbol", "side", "entry_ts", "entry", "stop", "tp", "lo", "hi")) if "range" in bots and with_open else [],
            self._review_rows("SELECT symbol, side, entry_ts, entry, exit, ret, reason, setup, score FROM paper_setup_trades ORDER BY entry_ts DESC LIMIT 500",
                              ("symbol", "side", "entry_ts", "entry", "exit", "ret", "reason", "setup", "score")) if "setups" in bots else [],
            self._review_rows("SELECT symbol, side, entry_ts, entry, stop, tp, setup, score FROM paper_setup_positions",
                              ("symbol", "side", "entry_ts", "entry", "stop", "tp", "setup", "score")) if "setups" in bots and with_open else [], done)

    def review_left(self) -> int:
        now = time.time()
        if now - self._review_left[0] > 30:
            try:
                n = len(self.review_queue())
            except Exception:
                n = 0
            self._review_left = (now, n)
        return self._review_left[1]

    def _bars_range(self, symbol: str, interval: str, start: float, end: float):
        try:
            return self.api.klines_range(symbol, interval, start, end)
        except Exception as e:
            venue = getattr(self.api, "venue", None)
            other = (self.api.bybit if venue(symbol) == "binance_fut" else self.api.binance) if venue is not None else None
            if other is None:
                raise
            self.log(f"! разбор {symbol}: свечи: {type(e).__name__}: {str(e)[:60]} — пробую другую биржу")
            return other.klines_range(symbol, interval, start, end)

    def review_bars(self, symbol: str, interval: str, end_ts: float, n: int = 300) -> list[list]:
        """Свечи «как будто сейчас end_ts»: закрытые до этой секунды плюс текущая, собранная из минуток (будущего нет)."""
        step = REVIEW_STEP.get(interval, 3600)
        key = (symbol, interval, int(end_ts))
        if key in self._review_bars_cache:
            return self._review_bars_cache[key]
        bars = self._bars_range(symbol, interval, end_ts - n * step, end_ts + step)
        mins = self._bars_range(symbol, "1", (int(end_ts) // step) * step, end_ts) if step > 60 else []
        out = bars_until(bars, mins, end_ts, step)
        if len(self._review_bars_cache) > 60:
            self._review_bars_cache.clear()
        self._review_bars_cache[key] = out
        return out

    def _cards_at(self, symbol: str, ts: float) -> list[dict]:
        """Карточки, живые в тот момент — без стрелки: она выдала бы сторону бота до ответа автора."""
        try:
            rows = self.db.execute("SELECT name, score, factors, first_ts FROM setups WHERE symbol=? AND first_ts<=? AND last_ts>=? "
                                   "ORDER BY first_ts DESC LIMIT 4", (symbol, ts, ts - 1800)).fetchall()
        except sqlite3.OperationalError:
            return []
        out = []
        for name, score, factors, first_ts in rows:
            try:
                fl = json.loads(factors or "[]")
            except ValueError:
                fl = []
            out.append({"name": name, "score": score, "factors": fl[:6], "age_min": round((ts - first_ts) / 60)})
        return out

    def review_next(self, interval: str = "15", skip: set[str] | None = None) -> dict:
        queue = self.review_queue()
        sit = next((s for s in queue if s["key"] not in (skip or set())), None)
        if sit is None:
            return {"situation": None, "left": len(queue)}
        bars = self.review_bars(sit["symbol"], interval, sit["ts"])
        pub = {k: sit[k] for k in ("key", "bot", "symbol", "ts", "open", "lo", "hi", "setup", "score")}   # сторону и итог бота — только после «Готово»
        return {"situation": pub, "bars": bars, "price": bars[-1][4] if bars else sit["entry"], "interval": interval,
                "cards": self._cards_at(sit["symbol"], sit["ts"]), "left": len(queue)}

    def review_save(self, body: dict) -> dict:
        bot, symbol, ts = str(body["bot"]), str(body["symbol"]).upper(), float(body["ts"])

        def num(k):
            v = body.get(k)
            return float(v) if v not in (None, "", 0, "0") else None

        info = next((s for s in self.review_queue(include_done=True) if s["key"] == Reviews.key(bot, symbol, ts)), None)
        row = self.reviews.add(bot, symbol, ts, str(body.get("interval", "15")), num("price"), str(body.get("decision", "skip")),
                               str(body.get("order") or "market"), num("limit_price"), num("stop"), num("take"), str(body.get("note") or ""), info)
        self._review_left = (0.0, 0)
        return {"ok": True, "review": row,
                "bot": {k: info.get(k) for k in ("side", "entry", "exit", "ret", "reason", "stop", "tp", "open", "setup", "score")} if info else None}

    def _pace(self, sym: str) -> float:
        """Пауза после запроса медленного цикла: монеты Bybit — по MARKET_RANGE_RPS (его лимит), монеты Binance — символическая,
        их запросы считает общий ограничитель веса (с паузами по трети секунды цикл по 887 монетам шёл бы 45 минут)."""
        venue = getattr(self.api, "venue", None)
        return 0.05 if venue is not None and venue(sym) == "binance_fut" else 1 / config.MARKET_RANGE_RPS

    # ---------- быстрый контур карточек: снятие уровня по тику ----------
    def _check_sweep(self, st: SymbolState, price: float, now: float) -> None:
        """Снятие хая/лоя старших уровней ловим по тику, а не раз в медленный цикл: цена вышла за уровень (прокол) и вернулась —
        карточки монеты пересчитываются сразу (мысль автора)."""
        if not config.SETUP_FAST or not st.levels or not price:
            return
        fire = None
        for days, hi, lo in st.levels:
            if price > hi:
                st.poke[("hi", days)] = now
            elif ("hi", days) in st.poke and price < hi:
                del st.poke[("hi", days)]
                fire = fire or f"снят хай {days}д {hi:g}"
            if price < lo:
                st.poke[("lo", days)] = now
            elif ("lo", days) in st.poke and price > lo:
                del st.poke[("lo", days)]
                fire = fire or f"снят лой {days}д {lo:g}"
        for k in [k for k, ts in st.poke.items() if now - ts > 7 * 3600]:   # прокол, за которым так и не вернулись, — уже пробой
            del st.poke[k]
        if fire:
            self._fast(st, fire, now)

    def _fast(self, st: SymbolState, why: str, now: float) -> bool:
        """Поставить монету на немедленный пересчёт карточек (не чаще раза в SETUP_FAST_COOLDOWN_MIN минут)."""
        if not config.SETUP_FAST or now - st.fast_ts < config.SETUP_FAST_COOLDOWN_MIN * 60:
            return False
        st.fast_ts = now
        self._fast_q.put((st.symbol, why))
        return True

    def fast_worker(self, stop: threading.Event) -> None:
        """Немедленный пересчёт карточек после события по тику: свежие часовые свечи (чтобы прокол попал в них) и те же факторы."""
        while not stop.is_set():
            try:
                sym, why = self._fast_q.get(timeout=1)
            except queue.Empty:
                continue
            with self.lock:
                st = self.symbols.get(sym)
            if st is None or st.last is None or not st.bars:
                continue
            try:
                fresh = self.api.klines(sym, "60", 3)
                with self.lock:
                    st.bars = merge_bars(st.bars, fresh)
                n = self._update_setups(st, stop)
                self.log(f"{time.strftime('%H:%M:%S')} ⚡ {sym}: {why} — карточки пересчитаны сразу, сетапов {n}")
            except Exception as e:
                self.log(f"! быстрый пересчёт {sym}: {type(e).__name__}: {str(e)[:100]}")
            stop.wait(1.0)

    @staticmethod
    def _lean_hint(s) -> str:
        """У «Снят хай/лой» и «Ложный пробой» стрелка структурная: по умолчанию разворот (снят лой → ↑, снят хай → ↓),
        продолжение — только вне боковика при тренде туда же (правило автора 08.11). Пометка показывает именно эти редкие случаи продолжения."""
        if s.name in ("Снят хай", "Ложный пробой вверх") and s.bias > 0:
            return " (продолжение вверх)"
        if s.name in ("Снят лой", "Ложный пробой вниз") and s.bias < 0:
            return " (продолжение вниз)"
        return ""

    def _tape_delta(self, symbol: str, minutes: int = 10) -> tuple[float, float, float] | None:
        """Покупки/продажи по рынку за последние minutes минут из своей ленты (коллекторы слушают все монеты) — вместо REST-запроса
        последних сделок. None, если ленту этой монеты никто не слушает или она ещё пуста."""
        now = time.time()
        best = None
        for c in self.flows.values():
            agg = getattr(c, "trades", {}).get(symbol)
            if agg is None:
                continue
            with c.lock:
                buy, sell = agg.flow_between(now - minutes * 60, now)
            if buy + sell > 0 and (best is None or buy + sell > best[0] + best[1]):
                best = (buy, sell, float(minutes * 60))
        return best

    def _flow_live(self, symbol: str, listening: list, now: float, venue: str = "bybit") -> dict:
        """Живая часть ленты/стакана по монете из памяти коллекторов: активные стены, перетягивание, обычная минута, порог крупной
        сделки (браузер сам помечает сделки с биржи графика — порог её ленты, если она есть) и порог заметной ликвидации."""
        out: dict = {"active_walls": [], "campaign": None, "typical_minute": None, "big_thr": None}
        for c in listening:
            with c.lock:
                tr = c.walls.get(symbol)
                out["active_walls"] += [{"side": w.side, "price": w.price, "usd": w.usd_max, "age_s": now - w.first_ts, "exchange": c.exchange}
                                        for w in (tr.active.values() if tr else [])]
                agg = c.trades.get(symbol)
                if agg is not None:
                    out["typical_minute"] = (out["typical_minute"] or 0.0) + agg.typical_minute()
                    if c.exchange == venue or out["big_thr"] is None:
                        out["big_thr"] = agg.big_threshold()
                    camp = agg.campaign_state(now)
                    if camp and (out["campaign"] is None or camp.get("cum_usd", 0) > out["campaign"].get("cum_usd", 0)):
                        out["campaign"] = {**camp, "exchange": c.exchange}
        out["liq_thr"] = max(5e3, 0.2 * (out["typical_minute"] or 0.0))
        return out

    def zones_for(self, symbol: str, st) -> dict:
        """Расчётные зоны для графика (кэш на минуту): уровни ликвидаций по приросту OI и плечам, стопы за равными хаями/лоями.
        Если у монеты нет часовых свечей или истории OI в памяти (не кандидат медленного цикла) — докачиваем раз в минуту."""
        from .zones import liq_levels, stop_zones
        cache = getattr(self, "_zones_cache", None)
        if cache is None:
            cache = self._zones_cache = {}
        now = time.time()
        hit = cache.get(symbol)
        if hit and now - hit[0] < 60:
            return hit[1]
        with self.lock:
            bars, oi, price = list(st.bars), list(st.oi_hist), st.last.last
        if len(bars) < 48:
            cc = getattr(self, "_chart_cache", {}).get((symbol, "60"))
            try:
                bars = cc[1] if cc and now - cc[0] < 120 else self.api.klines(symbol, "60", 200)
            except Exception as e:
                self.log(f"! зоны {symbol}: свечи: {type(e).__name__}: {str(e)[:60]}")
        venue, ex_sym, _ = self.chart_venue(symbol)
        if len(oi) < 100 or venue == "binance_fut":                 # OI Binance — больший рынок, оценка ликвидаций по нему точнее
            try:
                if hasattr(self.api, "venue"):
                    oi = self.api.open_interest_hist(symbol, "1h", 200) or oi
                elif venue == "binance_fut":
                    from .binance import BinanceFut
                    api = getattr(self, "_binance", None) or BinanceFut()
                    self._binance = api
                    oi = api.open_interest_hist(ex_sym, "1h", 200) or oi
                else:
                    oi = self.api.open_interest_hist(symbol, "1h", 200)
            except Exception as e:
                self.log(f"! зоны {symbol}: OI: {type(e).__name__}: {str(e)[:60]}")
        closed = [b for b in bars if b.ts + 3600 <= now]
        try:
            z = {**liq_levels(closed, oi, price), **stop_zones(closed, price), "version": int(now)}
        except Exception as e:
            self.log(f"! зоны {symbol}: {type(e).__name__}: {str(e)[:80]}")
            z = {"liq_long": [], "liq_short": [], "stops_above": [], "stops_below": [], "version": int(now)}
        cache[symbol] = (now, z)
        return z

    def chart_live(self, symbol: str, since: float = 0.0, follow: bool = False) -> dict | None:
        """Подпитка открытого графика раз в пару секунд: цена, активные стены, перетягивание, пороги, события ленты после since
        (крупные сделки, выносы, сигналы, ликвидации — со всех бирж, которые слушают монету), расчётные зоны. follow — пока график
        открыт, стакан этой монеты подключён (пин на 15 минут, продлевается, когда осталось меньше 5)."""
        symbol = symbol.upper()
        with self.lock:
            st = self.symbols.get(symbol)
        if st is None or st.last is None:
            return None
        now = time.time()
        listening = [c for c in self.flows.values() if symbol in c.trades]
        books = [c for c in listening if symbol in c.books]
        if follow and self.flows and not books and self.flow_pins.get(symbol, 0) - now < 300:
            try:
                self.pin_flow(symbol, hours=0.25)
            except Exception as e:
                self.log(f"! follow {symbol}: {type(e).__name__}: {str(e)[:80]}")
        from ..learn.flow import flow_events_since
        venue = self.chart_venue(symbol)[0]
        out = {"symbol": symbol, "ts": now, "price": st.last.last, "exchange_label": " + ".join(c.label for c in listening),
               "book_label": " + ".join(c.label for c in books), "pinned_until": self.flow_pins.get(symbol), "venue": venue,
               "events": {"big_trades": [], "bursts": [], "signals": [], "liqs": []}, **self._flow_live(symbol, listening, now, venue)}
        if since:
            for c in listening:
                ev = flow_events_since(c.db_path, symbol, since)
                for key in out["events"]:
                    out["events"][key] += [{**row, "exchange": c.exchange} for row in ev.get(key, [])]
        out["zones"] = self.zones_for(symbol, st)
        return out

    # ---------- запуск ----------
    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        worker = threading.Thread(target=self.range_worker, args=(stop,), daemon=True)
        worker.start()
        if config.SETUP_FAST:
            threading.Thread(target=self.fast_worker, args=(stop,), daemon=True, name="setups-fast").start()
        if self.wick_stats is not None:
            threading.Thread(target=self.wick_worker, args=(stop,), daemon=True, name="paper-wicks").start()
        if self.liqp is not None and self._liqp_todo is not None:
            threading.Thread(target=self.liqp_worker, args=(stop,), daemon=True, name="liqp-confirm").start()
        if getattr(self, "live", None) is not None:
            threading.Thread(target=self.live.run, args=(stop,), daemon=True, name="live-pump").start()
            self.log(self._live_banner())
        if getattr(self, "live_scalp", None) is not None:
            threading.Thread(target=self.live_scalp.run, args=(stop,), daemon=True, name="live-scalp").start()
            self.log(self._live_scalp_banner())
        if getattr(self, "live_rscalp", None) is not None:
            threading.Thread(target=self.live_rscalp.run, args=(stop,), daemon=True, name="live-rscalp").start()
            self.log(self._live_follow_banner("live_rscalp"))
        lim = lambda n: f"до {n} позиций" if n else "без лимита позиций"   # noqa: E731
        self.log(f"{time.strftime('%H:%M:%S')} сканер: тик {config.MARKET_TICK_SEC:g}s, оборот ≥ "
                 f"${config.MARKET_MIN_TURNOVER / 1e6:.0f}M, telegram: "
                 f"{'да' if (self.telegram and tg_enabled()) else 'нет'}, бумага: "
                 f"{f'${self.paper.notional:.0f} × {lim(self.paper.max_positions)}, открыто {len(self.paper.positions)}' if self.paper else 'выкл'}, "
                 f"сетапы в Telegram от балла {config.SETUP_TG_MIN_SCORE:g} при обороте ≥ ${config.SETUP_TG_MIN_TURNOVER / 1e6:.0f}M"
                 + (f", бумага по сетапам: ${self.paper_setups.notional:.0f} × {lim(self.paper_setups.p.max_positions)}, "
                    f"стоп {format(self.paper_setups.p.stop_atr, 'g') + ' ATR' if self.paper_setups.p.stop_atr else format(self.paper_setups.p.stop * 100, 'g') + '%'}, "
                    f"цель {format(self.paper_setups.p.tp_atr, 'g') + ' ATR' if self.paper_setups.p.tp_atr else 'нет'}, "
                    f"горизонт {self.paper_setups.p.hold_h:g} ч, открыто "
                    f"{len(self.paper_setups.positions)}" if self.paper_setups else "")
                 + (f", скальп: риск ${self.paper_scalp.p.risk_usd:g}, цель {self.paper_scalp.p.tp_min * 100:g}–{self.paper_scalp.p.tp_max * 100:g}%, "
                    f"открыто {len(self.paper_scalp.positions)}" if self.paper_scalp else "")
                 + (f", ренж-скальп: снятия у края коридора, открыто {len(self.paper_rscalp.positions)}" if self.paper_rscalp else "")
                 + (f", разгон тихих монет: шорт при росте от {self.pump.p.rise * 100:g}% на обороте ×{self.pump.p.mult:g}, "
                    f"поздние и ползучие разгоны {'пропускаем' if self.pump.p.skip_shape else 'берём с пометкой'}, открыто {len(self.paper_pump.positions)}"
                    if self.paper_pump else "")
                 + (f", всплеск часа: шорт при росте от {self.spike.p.rise * 100:g}% и обороте часа ×{self.spike.p.hour_mult:g} к норме часа, "
                    f"пока оборот суток меньше ×{self.spike.p.day_mult:g}, открыто {len(self.paper_spike.positions)}"
                    if self.paper_spike and self.spike else "")
                 + (f", разгон с ликвидациями: шорт на {self.paper_liqp.p.hold_h:g} ч при росте от {self.liqp.p.rise * 100:g}% за {self.liqp.p.window_min} мин и ликвидациях лонгов "
                    f"от ${self.liqp.p.liq_min / 1e3:g} тыс за {self.liqp.p.liq_window_min} мин, открыто {len(self.paper_liqp.positions)}"
                    if self.paper_liqp and self.liqp else "")
                 + f", модель: {'есть (' + time.strftime('%d.%m %H:%M', time.localtime(self.model.meta['trained_at'])) + ')' if self.model else 'нет'}")
        try:
            while not stop.is_set():
                t0 = time.time()
                self.tick()
                stop.wait(max(0.5, config.MARKET_TICK_SEC - (time.time() - t0)))
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


def fmt_price(x: float) -> str:
    if x >= 1000:
        return f"{x:,.0f}"
    if x >= 100:
        return f"{x:.2f}"
    if x >= 1:
        return f"{x:.4g}"
    return f"{x:.6g}"
