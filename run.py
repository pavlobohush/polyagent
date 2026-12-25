"""Точка входа: python run.py <команда>

  check   проверить все источники (без базы и без Claude)
  once    один проход: собрать, отфильтровать, разобрать свежие
  loop    постоянный опрос источников
  stats   статистика по источникам: задержки, ошибки, расход токенов
  show    последние разборы Claude
  events  события быстрого слоя (шаблоны); --replay прогоняет шаблоны по всей базе
  market  сканер всей альты Bybit: всплески цены/OI, боковики, бумажный ренж-бот, дашборд на http://127.0.0.1:8096
  range   боковик по одному символу (range ZECUSDT) или по всем ликвидным (range --all)
  backtest  ренж-бот на истории: backtest --top 40 --days 60
  paper   бумажные позиции и сделки из базы
  setups  сетапы на истории: что делала цена после каждого появления (setups --top 40 --days 60)
  learn   исследовательский контур: learn sync (озеро свечей), learn collect (лента и стакан), learn status
"""
import argparse
import concurrent.futures as cf
import shutil
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from polyagent import config  # noqa: E402
from polyagent.news.fetch import fetch_source  # noqa: E402
from polyagent.news.pipeline import Pipeline, format_analysis, hhmmss  # noqa: E402
from polyagent.news.sources import SOURCES  # noqa: E402
from polyagent.news.store import Store  # noqa: E402


class _Fake:  # для format_analysis из сохранённого json
    def __init__(self, d):
        self.__dict__.update(d)


def make_analyzer(args):
    """api — SDK по ключу; cli — Claude Code по подписке; auto — что есть в .env (ключ важнее токена)."""
    import os
    if getattr(args, "no_analyze", False):
        return None
    from polyagent.news.analyze import Analyzer, CliAnalyzer
    backend = config.NEWS_BACKEND
    if backend == "auto":
        backend = "api" if os.environ.get("ANTHROPIC_API_KEY") else "cli" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else "none"
    try:
        if backend == "api":
            return Analyzer(model=args.model)
        if backend == "cli":
            return CliAnalyzer(model=args.model)
    except Exception as e:  # нет ключа/токена/бинарника → работаем без анализа
        print(f"! анализ выключен: {e}")
        return None
    print("! анализ новостей выключен: в .env нет ни ANTHROPIC_API_KEY, ни CLAUDE_CODE_OAUTH_TOKEN (claude setup-token)")
    return None


def cmd_check(args):
    now = time.time()
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda s: (s, fetch_source(s)), SOURCES))
    print(f"{'источник':18}{'tier':>5}{'http':>5}{'зап.':>6}{'свежая':>8}{'мс':>6}  ошибка")
    ok = 0
    for s, (items, meta) in results:
        ages = [now - i.published for i in items if i.published]
        newest = f"{min(ages) / 60:.0f}m" if ages else "-"
        ok += meta.get("status") == 200 and bool(items)
        print(f"{s.name:18}{s.tier:>5}{meta.get('status', 0):>5}{len(items):>6}{newest:>8}{meta.get('ms', 0):>6}  "
              f"{meta.get('error') or ''}")
    print(f"рабочих источников: {ok} из {len(SOURCES)}")


def cmd_once(args):
    store = Store(config.DB_PATH)
    Pipeline(store, make_analyzer(args), min_score=args.min_score, max_age_min=args.max_age,
             quiet=args.quiet).once(analyze=not args.no_analyze)


def cmd_loop(args):
    store = Store(config.DB_PATH)
    Pipeline(store, make_analyzer(args), min_score=args.min_score, max_age_min=args.max_age,
             quiet=args.quiet).loop(analyze=not args.no_analyze)


def cmd_stats(args):
    store = Store(config.DB_PATH)
    print(f"{'источник':18}{'tier':>5}{'всего':>7}{'свеж.':>7}{'дубл.':>7}{'разбор':>7}{'lag мед.':>10}"
          f"{'опросов':>8}{'ошиб.':>7}  последняя ошибка")
    for r in store.stats():
        lag = f"{r['lag_med_min']:.1f}m" if r.get("lag_med_min") is not None else "-"
        print(f"{r['source']:18}{r.get('tier') or '-':>5}{r.get('n', 0):>7}{r.get('fresh') or 0:>7}"
              f"{r.get('dups') or 0:>7}{r.get('analyzed') or 0:>7}{lag:>10}{r.get('fetches') or 0:>8}"
              f"{r.get('err_count') or 0:>7}  {r.get('last_error') or ''}")
    t = store.totals()
    lat = f"{(t['lat'] or 0) / 1000:.1f}s"
    print(f"\nвсего новостей {t['n']}, свежих {t['fresh'] or 0}, разобрано {t['analyzed'] or 0}; "
          f"токены: вход {t['tin'] or 0} (+{t['tcache'] or 0} из кэша), выход {t['tout'] or 0}; "
          f"средний ответ {lat}")


def cmd_show(args):
    store = Store(config.DB_PATH)
    rows = store.recent_analyses(args.last, args.min_importance, args.source)
    if not rows:
        print("разборов пока нет")
    for r in reversed(rows):
        a = _Fake(r["analysis"])
        print(f"{hhmmss(r['created'])} {r['source']:<16} s={r['score']:<2}  {r['title'][:110]}\n   {r['url']}")
        print(format_analysis(a))
        print()


def cmd_events(args):
    store = Store(config.DB_PATH)
    if args.replay:
        from polyagent.news.events import match_events
        items = store.all_items()
        found = new = 0
        for it in items:
            for ev in match_events(it):
                found += 1
                is_new = store.save_event(it, ev)
                new += is_new
                if is_new or args.all:
                    print(f"{hhmmss(it.first_seen)} {it.source:<16} {ev.line()}")
        print(f"\nпроверено {len(items)} новостей, событий {found}, новых {new}")
        return
    rows = store.recent_events(args.last, args.min_strength)
    if not rows:
        print("событий пока нет")
    for r in reversed(rows):
        arrow = {"up": "↑", "down": "↓"}.get(r["direction"], "·")
        print(f"{hhmmss(r['created'])} {r['source']:<16} {r['kind']:<16} {r['entity'][:22]:<22} "
              f"{r['asset'] or '-'}{arrow} {'●' * r['strength']}  {r['detail'][:100]}")
        if r["market_hint"]:
            print(f"      → {r['market_hint']}")


def cmd_backtest(args):
    from polyagent.market.backtest import report, run
    from polyagent.market.bybit import Bybit
    from polyagent.market.paper import Costs, Params
    p = Params(zone=args.zone, tp_pos=args.tp, stop_frac=args.stop, max_hold_h=args.hold, min_bars=args.min_bars,
               min_touches=args.min_touches, min_width=args.min_width)
    c = Costs(slip=args.slip)
    if args.symbols:
        symbols = [s.upper() for s in args.symbols]
    else:
        t = Bybit().tickers()
        symbols = [s for s, x in sorted(t.items(), key=lambda kv: -kv[1].turnover24h)
                   if x.turnover24h >= args.min_turnover][:args.top]
    print(f"вселенная: {len(symbols)} символов, {args.days} дней, загрузка свечей и фандинга…")
    results = run(symbols, args.days, p, c, args.notional)
    report(results, p, c, args.notional, args.days)


def _universe(args):
    if getattr(args, "symbols", None):
        return [s.upper() for s in args.symbols]
    from polyagent.market.bybit import Bybit
    t = Bybit().tickers()
    return [s for s, x in sorted(t.items(), key=lambda kv: -kv[1].turnover24h)
            if x.turnover24h >= args.min_turnover][:args.top]


def cmd_setups(args):
    from polyagent.market.setuptest import report, run, write_csv, write_stats
    symbols = _universe(args)
    print(f"вселенная: {len(symbols)} символов, {args.days} дней; свечи, OI, доля лонгов, фандинг…")
    occs, drift = run(symbols, args.days, args.min_score)
    path = config.DATA_DIR / "setups_history.csv"
    write_csv(occs, path)
    report(occs, args.days, len(symbols), drift)
    stats_path = config.DATA_DIR / "setup_stats.json"
    write_stats(occs, stats_path, args.days, len(symbols), drift)
    print(f"\nвсе появления: {path}\nсводка для дашборда: {stats_path}")


def cmd_paper(args):
    import sqlite3
    from polyagent.market.paper import PaperTrader
    from polyagent.market.paper_archive import REQUEST
    from polyagent.market.scanner import fmt_price
    if args.reset is not None:   # сброс делает сам сканер при старте: книги у него в памяти, трогать базу на ходу нельзя
        req = config.DATA_DIR / REQUEST
        req.write_text(args.reset or time.strftime("%Y-%m-%d %H:%M"), encoding="utf-8")
        running = _port_busy(config.MARKET_HOST, config.MARKET_PORT)
        print(f"запрос на сброс записан: {req}")
        print(f"сканер сохранит все сделки и позиции в {config.DATA_DIR / 'archive'} и начнёт учёт заново "
              + ("при следующем запуске — сейчас он работает, перезапусти его (закрой окно «polyagent market» и запусти market.bat)"
                 if running else "при запуске (market.bat)"))
        return
    db = sqlite3.connect(str(config.MARKET_DB), check_same_thread=False)
    if args.setups:
        return _paper_setups_report(db, args)
    pt = PaperTrader(db)
    s = pt.summary({})
    print(f"открыто {len(s['open'])}, закрыто {s['stats'].get('n', 0)}, ${pt.notional:.0f} на сделку")
    for o in s["open"]:
        print(f"  {o['symbol']:<14} {o['side']:<5} вход {fmt_price(o['entry']):>10}  стоп {fmt_price(o['stop']):>10}  "
              f"цель {fmt_price(o['tp']):>10}  {o['hold_h']:.1f} ч")
    st = s["stats"]
    if st.get("n"):
        print(f"итог {st['total']:+.2f}$, винрейт {st['win_rate'] * 100:.0f}%, средняя {st['avg_ret'] * 100:+.2f}%, "
              f"ПФ {st['pf']:.2f}, просадка {st['max_dd']:.2f}$, причины {st['reasons']}")
        for t in pt.closed_rows(args.last):
            print(f"  {time.strftime('%d.%m %H:%M', time.localtime(t['exit_ts']))} {t['symbol']:<14} {t['side']:<5} "
                  f"{fmt_price(t['entry'])} → {fmt_price(t['exit'])}  {t['pnl']:+.2f}$ ({t['ret'] * 100:+.2f}%)  "
                  f"{t['reason']}  {t['hold_h']:.1f} ч")


def _paper_setups_report(db, args):
    from polyagent.market.paper_setups import PaperSetups
    from polyagent.market.scanner import fmt_price
    ps = PaperSetups(db, log=lambda *a: None)
    s = ps.summary({})
    print(f"бумага по сетапам: открыто {len(s['open'])}, закрыто {s['stats'].get('n', 0)}, ${ps.notional:.0f} на сделку, "
          f"стоп {ps.p.stop * 100:g}%, горизонт {ps.p.hold_h:g} ч")
    for o in s["open"]:
        print(f"  {o['symbol']:<14} {o['side']:<5} {o['setup']:<28} балл {o['score']:<4} вход {fmt_price(o['entry']):>10}  "
              f"стоп {fmt_price(o['stop']):>10}  осталось {o['left_h']:.1f} ч")
    st = s["stats"]
    if st.get("n"):
        print(f"итог {st['total']:+.2f}$, винрейт {st['win_rate'] * 100:.0f}%, средняя {st['avg_ret'] * 100:+.2f}%, "
              f"ПФ {st['pf']:.2f}, просадка {st['max_dd']:.2f}$, причины {st['reasons']}")
        for name, b in sorted(s["by_setup"].items(), key=lambda kv: -kv[1]["n"]):
            print(f"  {name:<30} n={b['n']:<4} {b['pnl']:+.2f}$  винрейт {b['win_rate'] * 100:.0f}%  средняя {b['avg_ret'] * 100:+.2f}%")
        for t in ps.closed_rows(args.last):
            print(f"  {time.strftime('%d.%m %H:%M', time.localtime(t['exit_ts']))} {t['symbol']:<14} {t['side']:<5} "
                  f"{t['setup']:<24} {fmt_price(t['entry'])} → {fmt_price(t['exit'])}  {t['pnl']:+.2f}$ ({t['ret'] * 100:+.2f}%)  "
                  f"{t['reason']}  {t['hold_h']:.1f} ч")


def _seed_data() -> None:
    """Файлы из polyagent/seed (сейчас setup_stats.json — «на истории» для карточек) копируются в DATA_DIR, если там их нет:
    так свежий том на сервере сразу получает статистику, посчитанную на ноуте через `pa setups`."""
    seed = Path(__file__).resolve().parent / "seed"
    if not seed.is_dir():
        return
    for f in seed.iterdir():
        dst = config.DATA_DIR / f.name
        if f.is_file() and not dst.exists():
            shutil.copy(f, dst)
            print(f"seed: {f.name} → {dst}")


class _Tee:
    """stdout в консоль и в файл (data/market.log), чтобы после падения или перезапуска было видно, что было."""

    def __init__(self, console, path, max_bytes=5_000_000):
        import threading
        self.console = console
        if path.exists() and path.stat().st_size > max_bytes:
            path.replace(path.with_name(path.name + ".1"))
        self.f = open(path, "a", encoding="utf-8", errors="replace")
        self.lock = threading.Lock()

    def write(self, s):
        self.console.write(s)
        with self.lock:
            self.f.write(s)
            self.f.flush()
        return len(s)

    def flush(self):
        self.console.flush()
        self.f.flush()

    def __getattr__(self, name):   # encoding, isatty и прочее — от консоли
        return getattr(self.console, name)


def _port_busy(host: str, port: int) -> bool:
    """Обычный bind без SO_REUSEADDR: на Windows HTTPServer с reuse_address молча встал бы рядом со старой копией."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return True
    return False


def cmd_market(args):
    import threading
    import traceback
    from polyagent.market.scanner import Scanner
    from polyagent.market.web import check_exposure, serve
    from polyagent.news.notify import enabled as tg_enabled, send_telegram_count
    try:
        check_exposure(args.host)   # наружу только с паролем
    except RuntimeError as e:
        print(f"! {e}")
        raise SystemExit(4)
    if _port_busy(args.host, args.port):   # вторая копия слала бы каждый алерт дважды
        print(f"порт {args.port} занят: сканер уже запущен (окно «polyagent market»), вторая копия не нужна")
        raise SystemExit(3)
    url = config.DASHBOARD_URL or f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}/"
    sys.stdout = _Tee(sys.stdout, config.DATA_DIR / "market.log")
    _seed_data()
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} старт: python run.py market {' '.join(sys.argv[2:])}")
    if args.with_news:   # сбор новостей в том же процессе, чтобы дашборд их показывал
        from polyagent.news.pipeline import Pipeline
        analyzer = make_analyzer(args)
        pipe = Pipeline(Store(config.DB_PATH), analyzer, quiet=True)
        threading.Thread(target=pipe.loop, kwargs={"analyze": analyzer is not None}, daemon=True).start()
    api = None
    if config.MARKET_PRIMARY == "binance_fut":   # данные по Binance, с Bybit — только монеты, которых на Binance нет
        from polyagent.market.venues import Market
        try:
            api = Market(oi_rps=config.MARKET_OI_RPS, log=print)
            print(f"данные: Binance Futures — {len(api.universe_b)} перпов, с Bybit только остальные — {len(api.extra_y)}; "
                  f"OI Binance опрашивается по кругу ~{api.oi_rps:g} запр/с (MARKET_PRIMARY=bybit — как раньше)")
        except Exception as e:
            print(f"! Binance как основной источник не поднялся ({type(e).__name__}: {str(e)[:80]}) — работаем на Bybit")
            api = None
    sc = Scanner(api=api, telegram=not args.no_telegram, paper=not args.no_paper)
    if args.with_flow or config.LEARN_FLOW:   # лента и стакан по WebSocket в том же процессе (data/learn/flow.db)
        from polyagent.learn.flow import BinanceFuturesWS, BinanceSpotWS, FlowCollector
        try:
            t = sc.api.tickers()
            syms = sorted((s for s in t if config.MARKET_MIN_TURNOVER <= t[s].turnover24h <= config.LEARN_FLOW_MAX_TURNOVER
                           and s not in config.LEARN_FLOW_EXCLUDE), key=lambda s: -t[s].turnover24h)[:config.LEARN_FLOW_TOP]
            common = dict(depth=config.LEARN_FLOW_DEPTH, big_usd=config.LEARN_BIG_TRADE_USD, wall_usd=config.LEARN_WALL_USD,
                          wall_ratio=config.LEARN_WALL_RATIO, burst_usd=config.LEARN_BURST_USD, burst_ratio=config.LEARN_BURST_RATIO,
                          keep_snap_days=config.LEARN_FLOW_KEEP_SNAP_DAYS, keep_events_days=config.LEARN_FLOW_KEEP_EVENTS_DAYS,
                          keep_minutes_days=config.LEARN_FLOW_KEEP_MINUTES_DAYS, max_symbols=config.LEARN_FLOW_TOP + config.LEARN_FLOW_DYNAMIC,
                          on_event=sc.on_flow_event, big_mult=config.LEARN_BIG_TRADE_MULT, wall_minutes=config.LEARN_WALL_MINUTES,
                          burst_mult=config.LEARN_BURST_MULT, camp_usd=config.LEARN_CAMPAIGN_USD, camp_mult=config.LEARN_CAMPAIGN_MULT,
                          wall_depth_frac=config.LEARN_WALL_DEPTH_FRAC, big_tg=config.LEARN_BIG_TRADE_TG_USD, burst_tg=config.LEARN_BURST_TG_USD,
                          camp_big=config.LEARN_CAMPAIGN_BIG_USD, wall_quiet_s=config.LEARN_WALL_QUIET_S,
                          seeds={s: x.turnover24h for s, x in t.items() if s.endswith("USDT")},   # и монетам ленты без стакана
                          tape_per_conn=config.LEARN_FLOW_TAPE_PER_CONN, max_tape=config.LEARN_FLOW_TAPE_MAX,
                          keep_tape_minutes_days=config.LEARN_FLOW_TAPE_MINUTES_DAYS,
                          burst_floor_min=config.LEARN_BURST_FLOOR_MIN, burst_floor_frac=config.LEARN_BURST_FLOOR_FRAC)
            tape_all = ([s for s in sorted(t, key=lambda s: -t[s].turnover24h) if s.endswith("USDT") and s not in config.LEARN_FLOW_EXCLUDE]
                        if config.LEARN_FLOW_TAPE_ALL else [])   # лента без стакана по всем монетам, кроме тяжей
            fut_universe: set[str] = set()
            if config.LEARN_BINANCE:
                try:
                    universe = BinanceSpotWS.load_universe()
                    sc.flows["binance_spot"] = FlowCollector(config.LEARN_DIR / "flow_binance.db", syms, exchange="binance_spot",
                                                             universe=universe, ws_url=config.LEARN_BINANCE_WS,
                                                             depth_ms=config.LEARN_BINANCE_DEPTH_MS, **common)
                    sc.flows["binance_spot"].start_thread()
                    print(f"лента и стакан Binance Spot{'' if config.LEARN_BINANCE_FUT else ' (основной)'}: {len(sc.flows['binance_spot'].symbols)} из {len(syms)} монет ядра есть на споте, "
                          f"всего пар {len(universe)} → {config.LEARN_DIR / 'flow_binance.db'}")
                except Exception as e:
                    print(f"! Binance не подключился ({type(e).__name__}: {str(e)[:80]}) — работаем на Bybit")
            if config.LEARN_BINANCE_FUT:   # перпы Binance: лента с /market, стакан с /public (два соединения на слот), имена как у Bybit
                try:
                    fut_universe = BinanceFuturesWS.load_universe()
                    sc.flows["binance_fut"] = FlowCollector(config.LEARN_DIR / "flow_binance_fut.db", syms, exchange="binance_fut",
                                                            universe=fut_universe, ws_url=config.LEARN_BINANCE_FUT_WS,
                                                            depth_ms=config.LEARN_BINANCE_DEPTH_MS, tape=tape_all, **common)
                    sc.flows["binance_fut"].start_thread()
                    print(f"лента и стакан Binance Futures (основной): {len(sc.flows['binance_fut'].symbols)} из {len(syms)} монет ядра есть в перпах, "
                          f"лента без стакана ещё по {len(sc.flows['binance_fut'].tape)}, всего контрактов {len(fut_universe)} → {config.LEARN_DIR / 'flow_binance_fut.db'}")
                except Exception as e:
                    print(f"! Binance Futures не подключился ({type(e).__name__}: {str(e)[:80]}) — без него")
            sc.flows["bybit"] = FlowCollector(config.LEARN_DIR / "flow.db", syms, exchange="bybit",
                                              tape=[s for s in tape_all if s not in fut_universe], **common)   # лента: чего нет на Binance
            sc.flows["bybit"].start_thread()
            sc.flows = {k: sc.flows[k] for k in ("binance_fut", "binance_spot", "bybit") if k in sc.flows}   # основной источник — первым
            print(f"лента и стакан Bybit: ядро {len(syms)} монет по обороту (≤ ${config.LEARN_FLOW_MAX_TURNOVER / 1e6:.0f}M/сутки, без тяжей) "
                  f"+ до {config.LEARN_FLOW_DYNAMIC} проснувшихся, глубина {config.LEARN_FLOW_DEPTH} → {config.LEARN_DIR / 'flow.db'}")
        except Exception as e:
            print(f"! коллектор ленты не запустился: {type(e).__name__}: {e}")
    serve(sc, args.port, args.host)
    print(f"дашборд: {url}" + (f" (слушаю {args.host}:{args.port}, пароль {'есть' if config.DASHBOARD_PASSWORD else 'нет'})"
                               if args.host not in ("127.0.0.1", "localhost") else ""))
    if not args.no_telegram and tg_enabled():   # одно сообщение на (пере)запуск — видно, что бот жив
        n = send_telegram_count(f"▶️ сканер запущен{' + новости' if args.with_news else ''}, дашборд {url}")
        print(f"telegram: стартовое сообщение ушло в {n} из {len(config.TG_CHATS)} чатов")
    try:
        sc.run()
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} остановлен")
    except Exception:   # след падения в лог, код 1 → market.bat перезапустит
        traceback.print_exc(file=sys.stdout)
        raise SystemExit(1)


def cmd_range(args):
    from polyagent.market.bybit import Bybit
    from polyagent.market.ranges import detect_range
    from polyagent.market.scanner import fmt_price
    api = Bybit()

    def show(sym):
        bars = api.klines(sym, "60", 336)
        r = detect_range(bars)
        last = bars[-1].c if bars else 0
        if not r:
            return None, f"{sym:<14} {fmt_price(last):>10}  боковика нет"
        return r, (f"{sym:<14} {fmt_price(last):>10}  {r.zone(last, config.MARKET_ZONE):<10} pos {r.pos(last):5.2f}  "
                   f"{fmt_price(r.lo)}–{fmt_price(r.hi)} ({r.width * 100:.1f}%, {r.bars / 24:.1f} дн, "
                   f"касаний {r.top_touches}/{r.bot_touches}, дрейф {r.drift:+.2f}, качество {r.quality:.1f})")

    if args.all:
        t = api.tickers()
        syms = [s for s, x in sorted(t.items(), key=lambda kv: -kv[1].turnover24h) if x.turnover24h >= config.MARKET_MIN_TURNOVER]
        rows = []
        with cf.ThreadPoolExecutor(max_workers=4) as ex:
            for r, line in ex.map(show, syms):
                if r:
                    rows.append((r.quality, line))
        rows.sort(key=lambda x: -x[0])
        print("\n".join(line for _, line in rows))
        print(f"\nбоковиков {len(rows)} из {len(syms)} ликвидных")
    else:
        for sym in args.symbols:
            print(show(sym.upper())[1])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    for name, fn in (("once", cmd_once), ("loop", cmd_loop)):
        sp = sub.add_parser(name)
        sp.add_argument("--no-analyze", action="store_true", help="только собирать, без Claude")
        sp.add_argument("--model", default=config.MODEL)
        sp.add_argument("--min-score", type=int, default=config.MIN_SCORE)
        sp.add_argument("--max-age", type=int, default=config.MAX_AGE_MIN, help="минут")
        sp.add_argument("--quiet", action="store_true", help="печатать только разобранные")
        sp.set_defaults(fn=fn)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    sp = sub.add_parser("show")
    sp.add_argument("--last", type=int, default=20)
    sp.add_argument("--min-importance", type=int, default=1)
    sp.add_argument("--source")
    sp.set_defaults(fn=cmd_show)
    sp = sub.add_parser("events")
    sp.add_argument("--last", type=int, default=30)
    sp.add_argument("--min-strength", type=int, default=1)
    sp.add_argument("--replay", action="store_true", help="прогнать шаблоны по всем новостям в базе")
    sp.add_argument("--all", action="store_true", help="при --replay печатать и уже известные события")
    sp.set_defaults(fn=cmd_events)
    sp = sub.add_parser("market")
    sp.add_argument("--port", type=int, default=config.MARKET_PORT)
    sp.add_argument("--host", default=config.MARKET_HOST, help="0.0.0.0 — снаружи (нужен DASHBOARD_PASSWORD)")
    sp.add_argument("--no-telegram", action="store_true")
    sp.add_argument("--no-paper", action="store_true", help="без бумажного ренж-бота")
    sp.add_argument("--with-news", action="store_true", help="заодно собирать новости (раздел «Новости» в дашборде)")
    sp.add_argument("--with-flow", action="store_true", help="заодно собирать ленту сделок и стакан топ-монет (вкладка «Лента»)")
    sp.add_argument("--no-analyze", action="store_true", help="новости без Claude")
    sp.add_argument("--model", default=config.MODEL)
    sp.set_defaults(fn=cmd_market)
    sp = sub.add_parser("backtest")
    sp.add_argument("--symbols", nargs="*")
    sp.add_argument("--top", type=int, default=40, help="сколько самых ликвидных монет взять")
    sp.add_argument("--min-turnover", type=float, default=config.MARKET_ALERT_TURNOVER)
    sp.add_argument("--days", type=int, default=60)
    sp.add_argument("--zone", type=float, default=0.15)
    sp.add_argument("--tp", type=float, default=0.5, help="цель в долях высоты коридора от края входа")
    sp.add_argument("--stop", type=float, default=0.10, help="стоп в долях высоты за краем")
    sp.add_argument("--hold", type=float, default=48, help="макс. удержание, часов")
    sp.add_argument("--min-bars", type=int, default=72)
    sp.add_argument("--min-touches", type=int, default=2)
    sp.add_argument("--min-width", type=float, default=0.05)
    sp.add_argument("--slip", type=float, default=0.0005)
    sp.add_argument("--notional", type=float, default=100.0)
    sp.set_defaults(fn=cmd_backtest)
    sp = sub.add_parser("paper")
    sp.add_argument("--setups", action="store_true", help="книга бумажного бота по сетапам (а не ренж-бота)")
    sp.add_argument("--last", type=int, default=20)
    sp.add_argument("--reset", nargs="?", const="", default=None, metavar="МЕТКА",
                    help="сохранить все сделки и позиции трёх бумажных книг в data/archive и начать учёт заново "
                         "(выполнит сканер при следующем запуске)")
    sp.set_defaults(fn=cmd_paper)
    sp = sub.add_parser("setups")
    sp.add_argument("--symbols", nargs="*")
    sp.add_argument("--top", type=int, default=40)
    sp.add_argument("--min-turnover", type=float, default=config.MARKET_ALERT_TURNOVER)
    sp.add_argument("--days", type=int, default=60)
    sp.add_argument("--min-score", type=float, default=config.SETUP_MIN_SCORE)
    sp.set_defaults(fn=cmd_setups)
    from polyagent.learn.cli import add_parser as learn_parser
    learn_parser(sub)
    sp = sub.add_parser("range")
    sp.add_argument("symbols", nargs="*", default=["ZECUSDT"])
    sp.add_argument("--all", action="store_true", help="все перпы с оборотом ≥ $2M")
    sp.set_defaults(fn=cmd_range)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
