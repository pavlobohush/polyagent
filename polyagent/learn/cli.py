"""pa learn <что>: sync (озеро свечей), collect (лента и стакан), dataset, train, paths, compare, status.

История есть с двух бирж (`--exchange`): Bybit — как было (klines.db, dataset.db, model.pkl — его читает живой сканер),
Binance Futures — те же файлы с суффиксом _binance; `compare` сравнивает датасеты по одним и тем же монетам."""
import threading
import time

from .. import config
from ..market.bybit import Bybit
FLOW_DBS = {"binance_spot": "flow_binance.db", "binance_fut": "flow_binance_fut.db", "bybit": "flow.db"}   # база ленты по источнику
EXCHANGES = {   # биржа истории → файлы в data/learn
    "bybit": {"label": "Bybit", "lake": "klines.db", "dataset": "dataset.db", "model": "model", "report": "model_report"},
    "binance_fut": {"label": "Binance Futures", "lake": "klines_binance.db", "dataset": "dataset_binance.db",
                    "model": "model_binance", "report": "model_report_binance"},
}


def _hms(ts) -> str:
    return time.strftime("%d.%m %H:%M", time.localtime(ts)) if ts else "—"


def _files(exchange: str) -> dict:
    """Пути озера и датасета биржи и базовые имена модели/отчёта (суффикс цели добавляет train)."""
    ex = EXCHANGES[exchange]
    return {k: (config.LEARN_DIR / v if k in ("lake", "dataset") else v) for k, v in ex.items()}


def _api(exchange: str):
    if exchange == "bybit":
        return Bybit()
    from ..market.binance import BinanceFut
    return BinanceFut()


def _turnovers(api) -> dict[str, float]:
    """Оборот за сутки по монетам биржи."""
    if hasattr(api, "turnover24h"):
        return api.turnover24h()
    return {s: x.turnover24h for s, x in api.tickers().items()}


def _universe(api, min_turnover: float) -> list[str]:
    t = _turnovers(api)
    return sorted((s for s, v in t.items() if v >= min_turnover), key=lambda s: -t[s])


def _same_coins(exchange: str, available: set[str]) -> list[str]:
    """Монеты датасета другой биржи (чтобы сравнивать одно и то же) — из тех, что торгуются на этой."""
    other = "binance_fut" if exchange == "bybit" else "bybit"
    path = _files(other)["dataset"]
    if not path.exists():
        raise SystemExit(f"нет датасета {EXCHANGES[other]['label']} ({path}): сначала pa learn dataset"
                         + ("" if other == "bybit" else f" --exchange {other}"))
    from .dataset import Dataset
    syms = [r[0] for r in Dataset(path).db.execute("SELECT DISTINCT symbol FROM samples ORDER BY symbol")]
    have = [s for s in syms if s in available]
    missing = [s for s in syms if s not in available]
    print(f"те же монеты, что в датасете {EXCHANGES[other]['label']}: {len(have)} из {len(syms)}"
          + (f"; нет на {EXCHANGES[exchange]['label']}: {', '.join(missing)}" if missing else ""))
    return have


def cmd_sync(args) -> None:
    from .lake import KlineLake
    api = _api(args.exchange)
    files = _files(args.exchange)
    lake = KlineLake(files["lake"])
    turn = _turnovers(api)

    def universe(min_t: float) -> list[str]:
        return sorted((s for s, v in turn.items() if v >= min_t), key=lambda s: -turn[s])

    all_syms, liquid5, liquid1 = universe(0), universe(args.min_turnover_5m), universe(args.min_turnover_1m)
    if args.symbols:
        all_syms = liquid5 = liquid1 = [s.upper() for s in args.symbols]
    elif args.same_coins:   # 1ч — по всем монетам (фон рынка для датасета), 5м/1м и OI/доли/фандинг — по монетам датасета другой биржи
        liquid5 = liquid1 = _same_coins(args.exchange, set(all_syms))
    plan = []
    if args.days_1h:
        plan.append((all_syms, "60", args.days_1h))
    if args.days_5m:
        plan.append((liquid5, "5", args.days_5m))
    if args.days_1m:
        plan.append((liquid1, "1", args.days_1m))
    print(f"озеро {lake.path} ({files['label']}): 1ч × {args.days_1h} дн по {len(all_syms)} монетам, 5м × {args.days_5m} дн по {len(liquid5)}, "
          f"1м × {args.days_1m} дн по {len(liquid1)}; {config.LEARN_SYNC_RPS:g} запр/с")
    stop = threading.Event()
    try:
        total = lake.sync(api, plan, rps=config.LEARN_SYNC_RPS, stop=stop, workers=args.workers) if not args.aux_only else {}
        if args.days_aux:
            print(f"OI 1ч, доля лонгов 1ч, фандинг × {args.days_aux} дн по {len(liquid5)} монетам, {args.workers} потоков")
            total["aux"] = lake.sync_aux(api, liquid5, args.days_aux, rps=config.LEARN_SYNC_RPS, stop=stop, workers=args.workers)
    except KeyboardInterrupt:
        stop.set()
        total = {"note": "прервано, продолжится с того же места"}
    print("итого:", total)
    print_status()


def cmd_collect(args) -> None:
    from .flow import BinanceFuturesWS, BinanceSpotWS, FlowCollector
    api = Bybit()
    syms = [s.upper() for s in args.symbols] if args.symbols else _universe(api, 0)[:args.top]
    src = {"binance_spot": (FLOW_DBS["binance_spot"], BinanceSpotWS.load_universe, config.LEARN_BINANCE_WS),
           "binance_fut": (FLOW_DBS["binance_fut"], BinanceFuturesWS.load_universe, config.LEARN_BINANCE_FUT_WS),
           "bybit": (FLOW_DBS["bybit"], None, None)}[args.exchange]
    fc = FlowCollector(config.LEARN_DIR / src[0], syms, depth=config.LEARN_FLOW_DEPTH,
                       big_usd=config.LEARN_BIG_TRADE_USD, wall_usd=config.LEARN_WALL_USD, wall_ratio=config.LEARN_WALL_RATIO,
                       burst_usd=config.LEARN_BURST_USD, burst_ratio=config.LEARN_BURST_RATIO, exchange=args.exchange,
                       universe=src[1]() if src[1] else None, ws_url=src[2],
                       depth_ms=config.LEARN_BINANCE_DEPTH_MS)
    syms = list(fc.symbols)
    print(f"коллектор: {len(syms)} монет ({', '.join(syms[:8])}{'…' if len(syms) > 8 else ''}), стакан {config.LEARN_FLOW_DEPTH}, "
          f"крупная сделка ≥ ${config.LEARN_BIG_TRADE_USD / 1e3:.0f}k, стена ≥ ${config.LEARN_WALL_USD / 1e3:.0f}k, "
          f"вынос ≥ ${config.LEARN_BURST_USD / 1e3:.0f}k/10с; база {fc.db_path}")
    fc.start_thread()
    deadline = time.time() + args.minutes * 60 if args.minutes else None
    try:
        while fc._thread.is_alive():
            time.sleep(30)
            s = fc.status()
            print(f"{time.strftime('%H:%M:%S')} сообщений {s['msgs']}, сделок {s['trades']}, стаканов готово {s['books_ready']}/{s['symbols']}, "
                  f"крупных {s['big']}, выносов {s['bursts']}, стен {s['walls']} (+{s['walls_flicker']} мигнувших, активных {s['walls_active']}), "
                  f"срезов {s['snaps']}, реконнектов {s['reconnects']}")
            if deadline and time.time() >= deadline:
                break
    except KeyboardInterrupt:
        pass
    fc.stop()
    fc._thread.join(timeout=15)
    print_status()


def print_status() -> None:
    from .flow import flow_status
    from .lake import KlineLake
    for ex, meta in EXCHANGES.items():
        files = _files(ex)
        if files["dataset"].exists():
            from .dataset import Dataset
            st = Dataset(files["dataset"]).status()
            print(f"датасет {meta['label']}: {st['samples']} ситуаций ({st['labeled']} с метками) по {st['symbols']} монетам, "
                  f"{_hms(st['first'])} — {_hms(st['last'])}")
        p = files["lake"]
        if p.exists():
            st = KlineLake(p).status()
            print(f"озеро свечей {meta['label']} {p} ({st.pop('_size_mb')} МБ):")
            for iv, s in sorted(st.items()):
                print(f"  {iv:>3}: {s['symbols']} монет, {s['bars']} свечей, {_hms(s['first'])} — {_hms(s['last'])}")
        elif ex == "bybit":
            print("озера свечей ещё нет: pa learn sync")
    for label, name in (("Binance Spot", FLOW_DBS["binance_spot"]), ("Binance Futures", FLOW_DBS["binance_fut"]), ("Bybit", FLOW_DBS["bybit"])):
        fs = flow_status(config.LEARN_DIR / name)
        if fs:
            print(f"лента и стакан {label} ({fs.pop('_size_mb')} МБ):")
            for t, s in fs.items():
                print(f"  {t:<10} {s['rows']} строк, {s['symbols']} монет, {_hms(s['first'])} — {_hms(s['last'])}")
    if not any((config.LEARN_DIR / name).exists() for name in FLOW_DBS.values()):
        print("ленты ещё нет: pa learn collect")


def cmd_status(args) -> None:
    print_status()


def cmd_dataset(args) -> None:
    from .dataset import build
    from .lake import KlineLake
    files = _files(args.exchange)
    lake = KlineLake(files["lake"])
    syms = [s.upper() for s in args.symbols] if args.symbols else lake.symbols("60")
    if not args.symbols and not args.all:
        with_aux = {r[0] for r in lake.db.execute("SELECT DISTINCT symbol FROM aux WHERE kind='oi'")}
        syms = [s for s in syms if s in with_aux] or syms     # по умолчанию — монеты, у которых есть OI/доля лонгов
    build(lake, files["dataset"], syms, args.days, args.min_score, args.workers, skip_done=args.skip_done)


def cmd_train(args) -> None:
    from .dataset import Dataset
    from .model import print_report, save_report, train_final, walk_forward
    files = _files(args.exchange)
    ds = Dataset(files["dataset"])
    samples = ds.load()
    print(f"датасет {files['label']}: {len(samples)} ситуаций с метками")
    if len(samples) < 300:
        print("мало данных для модели (нужно хотя бы несколько сотен): сначала pa learn sync и pa learn dataset")
        return
    r = walk_forward(samples, test_days=args.test_days, min_train_days=args.min_train_days, target=args.target)
    print_report(r)
    suffix = "" if args.target == "ex24" else f"_{args.target}"
    save_report(r, config.LEARN_DIR / f"{files['report']}{suffix}.json")
    if args.no_save:
        return
    model_path = config.LEARN_DIR / f"{files['model']}{suffix}.pkl"   # живой сканер читает только model.pkl (Bybit, цель ex24)
    meta = train_final(samples, model_path, r, target=args.target)
    print(f"модель сохранена: {model_path} ({meta['n']} строк, признаков {len(meta['features'])}, "
          f"{'годится для карточек' if meta['usable'] else 'на карточки не пойдёт'})")


def cmd_paths(args) -> None:
    from .dataset import Dataset
    from .lake import KlineLake
    from .paths import evaluate, print_report
    files = _files(args.exchange)
    ds = Dataset(files["dataset"])
    lake = KlineLake(files["lake"])
    samples = ds.load(with_labels=False)
    print(f"датасет {files['label']}: {len(samples)} ситуаций; считаю пути со стопом {args.stop_atr:g} ATR…")
    if args.no_stop:
        from .paths import evaluate_nostop, print_nostop
        for h in args.max_h_list or [args.max_h]:
            print_nostop(evaluate_nostop(samples, lake, targets_atr=tuple(args.targets_atr), targets_pct=tuple(x / 100 for x in args.targets_pct),
                                         max_h=h, min_score=args.min_score))
            print()
        return
    for k in args.stop_atr_list or [args.stop_atr]:
        r = evaluate(samples, lake, stop_atr=k, targets=tuple(args.targets), max_h=args.max_h, min_score=args.min_score)
        print_report(r)
        print()


def cmd_compare(args) -> None:
    from .compare import compare, paths_side_by_side, print_report
    from .dataset import Dataset
    a, b = _files(args.a), _files(args.b)
    for f in (a, b):
        if not f["dataset"].exists():
            raise SystemExit(f"нет датасета {f['label']}: {f['dataset']}")
    r = compare(Dataset(a["dataset"]).load(), Dataset(b["dataset"]).load(), a["label"], b["label"],
                min_score=args.min_score, loose_h=args.loose_h)
    print_report(r)
    if args.paths:
        from .lake import KlineLake
        from .paths import evaluate
        print()
        ra = evaluate(r["_a"], KlineLake(a["lake"]), stop_atr=args.stop_atr, targets=(0.0,), max_h=args.max_h, min_score=args.min_score)
        rb = evaluate(r["_b"], KlineLake(b["lake"]), stop_atr=args.stop_atr, targets=(0.0,), max_h=args.max_h, min_score=args.min_score)
        paths_side_by_side(ra, rb, a["label"], b["label"])


def cmd_marks(args) -> None:
    from .lake import KlineLake
    from .marks import Marks, export
    marks = Marks(config.LEARN_DIR / "marks.db")
    rows = marks.list(limit=50)
    print(f"меток: {marks.count()}")
    for m in rows:
        print(f"  #{m['id']} {time.strftime('%d.%m %H:%M', time.localtime(m['ts']))} {m['symbol']:<12} {('↑' if m['side'] > 0 else '↓' if m['side'] < 0 else '·')} "
              f"{m['kind']:<24} {m['price']:g}  {m['note'][:60]}")
    if args.export:
        lake = KlineLake(config.LEARN_DIR / "klines.db")
        n = export(marks, lake, config.LEARN_DIR / "marks_features.csv")
        print(f"экспорт с признаками: {n} строк → {config.LEARN_DIR / 'marks_features.csv'}")


def cmd_report(args) -> None:
    import json
    from .model import print_report
    p = config.LEARN_DIR / f"{_files(args.exchange)['report']}.json"
    if not p.exists():
        print("отчёта ещё нет: pa learn train")
        return
    print_report(json.loads(p.read_text(encoding="utf-8")))


def _exchange_arg(p) -> None:
    p.add_argument("--exchange", default="bybit", choices=list(EXCHANGES),
                   help="биржа истории: bybit (klines.db, dataset.db) или binance_fut (klines_binance.db, dataset_binance.db)")


def add_parser(sub) -> None:
    sp = sub.add_parser("learn", help="исследовательский контур: озеро свечей, лента и стакан, модель")
    ss = sp.add_subparsers(dest="what", required=True)
    p = ss.add_parser("sync", help="докачать историю свечей по всем монетам")
    p.add_argument("--symbols", nargs="*", help="только эти монеты (по умолчанию все)")
    p.add_argument("--same-coins", action="store_true",
                   help="OI/доля лонгов/фандинг (и 5м/1м) — по монетам датасета другой биржи, чтобы сравнивать одно и то же; 1ч — по всем")
    p.add_argument("--days-1h", type=int, default=365)
    p.add_argument("--days-5m", type=int, default=90)
    p.add_argument("--days-1m", type=int, default=14)
    p.add_argument("--min-turnover-5m", type=float, default=5e6, help="оборот/сутки для 5м-истории")
    p.add_argument("--min-turnover-1m", type=float, default=2e7, help="оборот/сутки для 1м-истории")
    p.add_argument("--days-aux", type=int, default=365, help="OI/доля лонгов/фандинг за столько дней (монеты как для 5м); 0 = не качать")
    p.add_argument("--aux-only", action="store_true", help="только OI/доля лонгов/фандинг, без свечей")
    p.add_argument("--workers", type=int, default=4, help="параллельных потоков докачки (узкое место — сеть, не CPU)")
    _exchange_arg(p)
    p.set_defaults(fn=cmd_sync)
    p = ss.add_parser("collect", help="лента сделок и стакан по WebSocket")
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--top", type=int, default=config.LEARN_FLOW_TOP, help="сколько монет по обороту")
    p.add_argument("--minutes", type=float, default=0, help="остановиться через N минут (0 = пока не прервут)")
    p.add_argument("--exchange", default="binance_spot", choices=list(FLOW_DBS), help="источник ленты и стакана")
    p.set_defaults(fn=cmd_collect)
    ss.add_parser("status").set_defaults(fn=cmd_status)
    p = ss.add_parser("dataset", help="ситуации → признаки → исходы из озера")
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--all", action="store_true", help="все монеты озера, а не только с историей OI/доли лонгов")
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--min-score", type=float, default=4.0)
    p.add_argument("--workers", type=int, default=max(2, (__import__("os").cpu_count() or 4) - 2), help="процессов для реплея (по умолчанию все ядра минус два)")
    p.add_argument("--skip-done", action="store_true", help="пропустить монеты, которые уже есть в датасете (сборка частями)")
    _exchange_arg(p)
    p.set_defaults(fn=cmd_dataset)
    p = ss.add_parser("train", help="walk-forward проверка и финальная модель")
    p.add_argument("--test-days", type=int, default=30)
    p.add_argument("--min-train-days", type=int, default=120)
    p.add_argument("--target", default="ex24", choices=["ex24", "r4", "r12", "r24", "r48", "asym"],
                   help="что предсказывать: ex24 избыток над рынком за сутки; r4/r12/r24/r48 сырой ход; asym — вверх ходила дальше, чем вниз")
    p.add_argument("--no-save", action="store_true", help="только отчёт, модель не сохранять")
    _exchange_arg(p)
    p.set_defaults(fn=cmd_train)
    p = ss.add_parser("report", help="последний отчёт модели")
    _exchange_arg(p)
    p.set_defaults(fn=cmd_report)
    p = ss.add_parser("marks", help="метки автора на графиках; --export — CSV с признаками на момент метки")
    p.add_argument("--export", action="store_true")
    p.set_defaults(fn=cmd_marks)
    p = ss.add_parser("paths", help="путевая оценка карточек: стоп в ATR, цели в R, что задевается первым")
    p.add_argument("--stop-atr", type=float, default=1.5, help="стоп = столько ATR(14, часовые)")
    p.add_argument("--stop-atr-list", type=float, nargs="*", help="несколько вариантов стопа подряд, например 1 1.5 2 3")
    p.add_argument("--targets", type=float, nargs="*", default=[1.0, 2.0, 3.0, 0.0], help="цели в R; 0 = без цели")
    p.add_argument("--max-h", type=int, default=48)
    p.add_argument("--min-score", type=float, default=4.0)
    p.add_argument("--no-stop", action="store_true", help="без стопа: только тейк (в ATR и в %) или выход по времени, первое плечо")
    p.add_argument("--targets-atr", type=float, nargs="*", default=[1.0, 2.0, 3.0, 5.0])
    p.add_argument("--targets-pct", type=float, nargs="*", default=[3.0, 5.0, 10.0], help="тейки в процентах")
    p.add_argument("--max-h-list", type=int, nargs="*", help="несколько горизонтов подряд, например 48 168")
    _exchange_arg(p)
    p.set_defaults(fn=cmd_paths)
    p = ss.add_parser("compare", help="сравнить датасеты двух бирж по тем же монетам: совпадение карточек, расхождение OI/долей, исходы")
    p.add_argument("--a", default="bybit", choices=list(EXCHANGES))
    p.add_argument("--b", default="binance_fut", choices=list(EXCHANGES))
    p.add_argument("--min-score", type=float, default=4.0)
    p.add_argument("--loose-h", type=int, default=6, help="карточки считаются одной ситуацией, если появились в пределах стольких часов")
    p.add_argument("--paths", action="store_true", help="и путевая оценка рядом (стоп в ATR, без цели) по каждой бирже")
    p.add_argument("--stop-atr", type=float, default=2.0)
    p.add_argument("--max-h", type=int, default=48)
    p.set_defaults(fn=cmd_compare)
