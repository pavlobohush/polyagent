"""Настройки. Берутся из файла .env в корне проекта (см. .env.example) или из переменных окружения."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.environ.get("POLYAGENT_DATA_DIR", ROOT / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "news.db"

# Модель для разбора новостей. claude-haiku-5-5 — в разы дешевле и быстрее, claude-opus-5-5 — точнее.
MODEL = os.environ.get("NEWS_MODEL", "claude-opus-5-5")
# Чем разбирать: api — SDK с ANTHROPIC_API_KEY (оплата за токены); cli — Claude Code по подписке
# (`claude -p`, токен из `claude setup-token` в CLAUDE_CODE_OAUTH_TOKEN); auto — что есть в окружении.
NEWS_BACKEND = os.environ.get("NEWS_BACKEND", "auto")
NEWS_EFFORT = os.environ.get("NEWS_EFFORT", "medium")   # усилие модели на разбор: low | medium | high (выбор автора: Opus medium)
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
NEWS_CLI_TIMEOUT = int(os.environ.get("NEWS_CLI_TIMEOUT", "180"))   # секунд на один вызов claude -p
# Серверный фолбэк при отказе модели (только Opus 5 / Sonnet 5.5 / Fable). 0 — выключить.
FALLBACKS = os.environ.get("NEWS_FALLBACKS", "1") != "0"

# Быстрый фильтр: новости с баллом ниже порога сохраняются, но в Claude не отправляются.
MIN_SCORE = int(os.environ.get("NEWS_MIN_SCORE", "3"))
# Новости старше этого (минут) считаются несвежими: сохраняются, но не анализируются.
MAX_AGE_MIN = int(os.environ.get("NEWS_MAX_AGE_MIN", "120"))
# Такт цикла (сек): раз в столько секунд проверяем, у каких источников подошёл их интервал (см. sources.py).
POLL_SEC = int(os.environ.get("NEWS_POLL_SEC", "2"))
USER_AGENT = os.environ.get("NEWS_USER_AGENT", "polyagent-news/0.1 (rss reader)")

# Telegram-уведомления (необязательно).
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHATS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]  # можно несколько через запятую
TG_CHAT = TG_CHATS[0] if TG_CHATS else ""
TG_MIN_IMPORTANCE = int(os.environ.get("NEWS_TG_MIN_IMPORTANCE", "4"))   # разборы Claude
TG_MIN_STRENGTH = int(os.environ.get("NEWS_TG_MIN_STRENGTH", "2"))       # события быстрого слоя

# ---- сканер рынка (Bybit, все USDT-перпы) ----
MARKET_DB = DATA_DIR / "market.db"
MARKET_PORT = int(os.environ.get("MARKET_PORT", "8096"))
MARKET_HOST = os.environ.get("MARKET_HOST", "127.0.0.1")          # 0.0.0.0 на сервере — тогда обязателен DASHBOARD_PASSWORD
DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "pa")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")     # пусто = без пароля, дашборд только с этой машины
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "")               # публичный адрес для сообщений в Telegram
MARKET_TICK_SEC = float(os.environ.get("MARKET_TICK_SEC", "5"))              # снимок всех тикеров
MARKET_PRIMARY = os.environ.get("MARKET_PRIMARY", "binance_fut")                # источник данных сканера: binance_fut (Bybit только для монет, которых нет на Binance) | bybit
MARKET_OI_RPS = float(os.environ.get("MARKET_OI_RPS", "2"))                     # Binance: опрос OI по монетам по кругу, запросов в секунду (у Bybit OI в тикерах)
MARKET_MIN_TURNOVER = float(os.environ.get("MARKET_MIN_TURNOVER", "0"))       # оборот/сутки, чтобы вообще смотреть; 0 — все монеты (08.11, автор: малоликвидные ходят на алгоритмах и торгуются неплохо; было $2M)
MARKET_ALERT_TURNOVER = float(os.environ.get("MARKET_ALERT_TURNOVER", "2e7"))  # оборот/сутки для Telegram
MARKET_SPIKE_TELEGRAM = os.environ.get("MARKET_SPIKE_TELEGRAM", "0") == "1"    # всплески цены/OI в Telegram; 0 с 08.11 (296 за день — «просто токен передвигается»)
MARKET_Z5 = float(os.environ.get("MARKET_Z5", "4"))          # всплеск цены: |z| 5-мин доходности к часовой волатильности
MARKET_R5 = float(os.environ.get("MARKET_R5", "0.008"))      # ... и не меньше 0.8% за 5 мин
MARKET_R15 = float(os.environ.get("MARKET_R15", "0.03"))     # или 3% за 15 мин
MARKET_OI15 = float(os.environ.get("MARKET_OI15", "0.04"))   # всплеск OI: 4% за 15 мин
MARKET_OI60 = float(os.environ.get("MARKET_OI60", "0.08"))   # или 8% за час
MARKET_ZONE = float(os.environ.get("MARKET_ZONE", "0.15"))   # верхняя/нижняя зона боковика: 15% высоты от края
MARKET_RANGE_RPS = float(os.environ.get("MARKET_RANGE_RPS", "3"))        # запросов свечей в секунду
MARKET_RANGE_CYCLE = int(os.environ.get("MARKET_RANGE_CYCLE", "600"))    # пересчёт боковиков, сек
MARKET_SPIKE_COOLDOWN = int(os.environ.get("MARKET_SPIKE_COOLDOWN", "1800"))
MARKET_ZONE_COOLDOWN = int(os.environ.get("MARKET_ZONE_COOLDOWN", "7200"))

# ---- сетапы (сходимость факторов) ----
SETUP_MIN_SCORE = float(os.environ.get("SETUP_MIN_SCORE", "4"))     # порог балла, чтобы показать сетап
SETUP_MIN_TURNOVER = float(os.environ.get("SETUP_MIN_TURNOVER", "5e6"))  # оборот/сутки для расчёта сетапов
SETUP_COOLDOWN = int(os.environ.get("SETUP_COOLDOWN", "21600"))     # повтор алерта по той же монете и сетапу, сек
SETUP_TG_MIN_SCORE = float(os.environ.get("SETUP_TG_MIN_SCORE", "7"))  # в Telegram — только сетапы с баллом от этого
SETUP_LEAN_MIN = float(os.environ.get("SETUP_LEAN_MIN", "1.0"))       # направление у карточки только при перевесе факторов ≥ этого (иначе «·», бумага не торгует)
SETUP_LEAN_FLIP = float(os.environ.get("SETUP_LEAN_FLIP", "2.0"))     # живая карточка меняет направление только при обратном перевесе ≥ этого…
SETUP_BIAS_HOLD_H = float(os.environ.get("SETUP_BIAS_HOLD_H", "2"))   # …и не раньше чем через столько часов — уровни смотрим на старших ТФ, не дёргаемся на импульсах
SETUP_FAST = os.environ.get("SETUP_FAST", "1") == "1"                 # снятие хая/лоя и возврат в коридор ловить по тику и пересчитывать карточку сразу
SETUP_FAST_COOLDOWN_MIN = float(os.environ.get("SETUP_FAST_COOLDOWN_MIN", "15"))   # быстрый пересчёт не чаще раза в столько минут на монету
SETUP_TG_MIN_TURNOVER = float(os.environ.get("SETUP_TG_MIN_TURNOVER", "5e6"))  # и с оборотом/сутки от этого

# ---- бумажный ренж-бот ----
PAPER_NOTIONAL = float(os.environ.get("PAPER_NOTIONAL", "100"))        # $ на сделку
PAPER_MAX_POSITIONS = int(os.environ.get("PAPER_MAX_POSITIONS", "0"))        # одновременных позиций; 0 — без лимита (08.11, автор: смысла в лимите нет; было 10)
PAPER_TELEGRAM = os.environ.get("PAPER_TELEGRAM", "0") == "1"           # слать бумажные входы/выходы в Telegram
PAPER_MIN_TURNOVER = float(os.environ.get("PAPER_MIN_TURNOVER", "0"))   # ренж-бот: порог оборота монеты за сутки для новых входов, $. С 18.11 выключен (0; было 2e6 с 11.11, решение автора): в прогоне 11–18.11 при правиле прижатости порог отнимал 211$ (лонги +241$, шорты −452$), в среднем по всем сочетаниям правил — ноль
                                                                          # оборот меньше $2 млн — 508 сделок из 877 и −353$ из −457$); уже открытые позиции ведутся до выхода; 0 — все монеты
PAPER_DELIST_MIN = float(os.environ.get("PAPER_DELIST_MIN", "10"))      # монета с открытой бумажной позицией пропала из тикеров дольше — закрыть («delisted»)
PAPER_RANGE_GONE_EXIT = os.environ.get("PAPER_RANGE_GONE_EXIT", "0") == "1"   # ренж-бот: закрывать позицию, если коридор исчез; 0 — держать до стопа/цели/48 ч (с 11.11)
PAPER_TP_POS = float(os.environ.get("PAPER_TP_POS", "0.5"))              # цель ренж-бота в долях высоты коридора от края входа: 0.5 — середина (с 11.11: на живых данных +220$ к цели 0.85), 0.85 — начало противоположной зоны
PAPER_PRESSED_LONG = float(os.environ.get("PAPER_PRESSED_LONG", "0.5"))        # ренж-бот не берёт лонг, когда цена прижата к лою суток: 3 и больше из 6 последних часов закрылись в нижней трети диапазона суток (18.11, решение автора); пропуск пишется в журнал с причиной pressed; 0 — выключено
PAPER_NEED_CARD_LONG = os.environ.get("PAPER_NEED_CARD_LONG", "1") == "1"          # ренж-бот берёт лонг, только если по монете есть карточка вверх (18.11, решение автора): в полном переборе правило в плюсе во всех 512 сочетаниях остальных фильтров; пропуск пишется в журнал с причиной nocard
PAPER_SETUP_NEED_CARD_LONG = os.environ.get("PAPER_SETUP_NEED_CARD_LONG", "1") == "1"   # то же у сетапов: нужна ещё одна карточка вверх кроме той, по которой входим
PAPER_SCALP_NEED_CARD_LONG = os.environ.get("PAPER_SCALP_NEED_CARD_LONG", "1") == "1"   # то же у скальпа
PAPER_RSCALP_NEED_CARD_LONG = os.environ.get("PAPER_RSCALP_NEED_CARD_LONG", "1") == "1"  # то же у ренж-скальпа
PAPER_SETUP_PRESSED_SHORT = float(os.environ.get("PAPER_SETUP_PRESSED_SHORT", "0.5"))   # сетапы не берут шорт, когда цена прижата к хаю суток (18.11, автор): у сетапов правило в плюсе в 94% сочетаний. У ренж-бота и скальпов зеркальное правило в минусе во всех сочетаниях — там выключено (PAPER_PRESSED_SHORT, PAPER_SCALP_PRESSED_SHORT)
PAPER_PRESSED_SHORT = float(os.environ.get("PAPER_PRESSED_SHORT", "0"))             # ренж-бот: то же для шорта у хая суток; выключено — на 11–18.11 отнимало в среднем 113$
PAPER_SETUP_PRESSED_LONG = float(os.environ.get("PAPER_SETUP_PRESSED_LONG", "0.5"))   # то же у книги сетапов (18.11)
PAPER_SETUP_MAX_CHASE = float(os.environ.get("PAPER_SETUP_MAX_CHASE", "0.05"))  # сетапы не входят вдогонку: за 4 часа цена уже прошла 5% в сторону входа (18.11, решение автора); причина в журнале — chase; 0 — выключено
PAPER_SETUP_MAX_RUN_SIDES = int(os.environ.get("PAPER_SETUP_MAX_RUN_SIDES", "-1"))   # к каким сторонам у сетапов относится правило «против хода суток»: −1 — только шорты (с 18.11: пропущенные лонги дали бы +86$), 0 — обе стороны, 1 — только лонги
PAPER_MAX_RUN = float(os.environ.get("PAPER_MAX_RUN", "0"))            # ренж-бот не входит против хода суток от этой доли; с 18.11 выключено (0): при правиле прижатости оно ничего не добавляет — лонги уже отсечены, пропущенные шорты дали бы +68$. Было 0.10 (11.11, ERA)
PAPER_MAX_STOP = float(os.environ.get("PAPER_MAX_STOP", "0"))              # ренж-бот не берёт коридор, если стоп от входа на этой доле цены или дальше. С 18.11 выключено (0): правило проработало два часа (0.035) — при правиле прижатости любой предел от 2% до 5% хуже, чем без предела; 2.5% не лучше 3.5%
PAPER_RISK_USD = float(os.environ.get("PAPER_RISK_USD", "0"))             # равный риск на сделку, $: сумма позиции = риск / расстояние до стопа; 0 — фиксированные PAPER_NOTIONAL
PAPER_MAX_NOTIONAL = float(os.environ.get("PAPER_MAX_NOTIONAL", "1000"))  # потолок суммы позиции при равном риске (короткий стоп раздувает позицию)

# ---- бумажный бот по сетапам: торгует карточки, которые уходят в Telegram (отдельная книга) ----
PAPER_SETUP_NOTIONAL = float(os.environ.get("PAPER_SETUP_NOTIONAL", "100"))
REVIEW_BOTS = frozenset(k.strip() for k in os.environ.get("REVIEW_BOTS", "setups").split(",") if k.strip())   # чьи входы разбирать в тренажёре: setups, range (09.11 автор: только бот по сетапам)
REVIEW_INCLUDE_OPEN = os.environ.get("REVIEW_INCLUDE_OPEN", "0") == "1"                                       # 1 — и открытые позиции; 0 — только закрытые сделки
PAPER_SETUP_MAX_POSITIONS = int(os.environ.get("PAPER_SETUP_MAX_POSITIONS", "0"))  # 0 — без лимита (08.11; было 10 — оба бота весь день стояли в лимите)
PAPER_SETUP_HOLD_H = float(os.environ.get("PAPER_SETUP_HOLD_H", "48"))     # горизонт, часов
PAPER_SETUP_STOP = float(os.environ.get("PAPER_SETUP_STOP", "0.05"))       # стоп от входа (запасной вариант, если ATR неизвестен)
PAPER_SETUP_STOP_ATR = float(os.environ.get("PAPER_SETUP_STOP_ATR", "2"))  # стоп в ATR(14, часовые); 0 = процентный стоп
PAPER_SETUP_TP = float(os.environ.get("PAPER_SETUP_TP", "0"))              # цель от входа, 0 = без цели
PAPER_SETUP_TELEGRAM = os.environ.get("PAPER_SETUP_TELEGRAM", "0") == "1"
PAPER_SETUP_RESET = os.environ.get("PAPER_SETUP_RESET", "")                 # любая новая метка (например дата) один раз очищает сделки, позиции и перевороты бумаги по сетапам
PAPER_SETUP_REVERSE = os.environ.get("PAPER_SETUP_REVERSE", "1") == "1"            # обратная карточка от порога: закрыть позицию и перевернуться. Проверено 18.11 (автор): 175 переворотов дали −337$, но 63 из них — входы, которые теперь отсекают прижатость и «вдогонку»; на остальных переворот хуже удержания на 29$, а открытые им сделки дали +27$ — сам по себе около нуля, оставлен. 0 — выключить (карточка тогда пишется в журнал с причиной noflip)
PAPER_SETUP_FLIP_COOLDOWN_H = float(os.environ.get("PAPER_SETUP_FLIP_COOLDOWN_H", "2"))   # второй переворот по монете раньше — только закрытие
PAPER_SETUP_STOP_MODE = os.environ.get("PAPER_SETUP_STOP_MODE", "structure")      # structure: стоп за хай/лой последних часов; atr; pct
PAPER_SETUP_STRUCT_H = int(os.environ.get("PAPER_SETUP_STRUCT_H", "24"))           # за сколько часов брать экстремум для стопа
PAPER_SETUP_STRUCT_BUFFER = float(os.environ.get("PAPER_SETUP_STRUCT_BUFFER", "0.003"))  # запас за уровнем, доля цены
PAPER_SETUP_STOP_MIN_ATR = float(os.environ.get("PAPER_SETUP_STOP_MIN_ATR", "1"))  # структурный стоп не ближе стольких ATR
PAPER_SETUP_STOP_MAX_ATR = float(os.environ.get("PAPER_SETUP_STOP_MAX_ATR", "4"))  # и не дальше стольких ATR
PAPER_SETUP_TP_ATR = float(os.environ.get("PAPER_SETUP_TP_ATR", "1.5"))           # цель в ATR(14, часовые) от входа, лимит; 0 — без цели (как было до 11.11)
PAPER_SETUP_LOCK_ATR = float(os.environ.get("PAPER_SETUP_LOCK_ATR", "1"))         # «замок прибыли»: после хода в плюс на столько ATR...
PAPER_SETUP_LOCK_KEEP = float(os.environ.get("PAPER_SETUP_LOCK_KEEP", "0.3"))     # ...стоп держит эту долю лучшего хода; LOCK_ATR=0 выключает
PAPER_SETUP_SYM_STOPS = int(os.environ.get("PAPER_SETUP_SYM_STOPS", "2"))         # после стольких стопов по монете за сутки новые входы по ней пропускаем; 0 — выключено
PAPER_SETUP_MAX_RUN = float(os.environ.get("PAPER_SETUP_MAX_RUN", "0"))        # книга сетапов не берёт карточку против хода суток от этой доли. С 18.11 выключено (0; было 0.10): пропущенные лонги дали бы +86$, а правило для шортов в плюсе только в 4% сочетаний правил
PAPER_SETUP_REENTRY_H = float(os.environ.get("PAPER_SETUP_REENTRY_H", "0"))     # сетапы: пауза по монете после любого выхода, часов. Выключено (0): входы раньше часа 11–18.11 дали −105$ на 77 сделках, но 31 из них отсекают прижатость и «вдогонку» (−122$), а на остальных 46 пауза отняла бы +17$. Причина в журнале — reentry
PAPER_SETUP_SYM_BLOCK_H = float(os.environ.get("PAPER_SETUP_SYM_BLOCK_H", "24"))
PAPER_SETUP_RISK_USD = float(os.environ.get("PAPER_SETUP_RISK_USD", "0"))         # равный риск на сделку, $; 0 — фиксированные PAPER_SETUP_NOTIONAL
PAPER_SETUP_MAX_NOTIONAL = float(os.environ.get("PAPER_SETUP_MAX_NOTIONAL", "1000"))
PAPER_SETUP_SKIP_CONFLICT = os.environ.get("PAPER_SETUP_SKIP_CONFLICT", "1") == "1"   # карточки вверх и вниз у одной монеты в одном пересчёте — не входить и не переворачиваться

# ---- бумажный скальп-бот: 2–3% движения по карточкам «ложный пробой» и «капитуляция лонгов» (третья книга, с 11.11) ----
PAPER_SCALP = os.environ.get("PAPER_SCALP", "1") == "1"
PAPER_SCALP_SETUPS = os.environ.get("PAPER_SCALP_SETUPS", "Ложный пробой вниз:1,Ложный пробой вверх:-1,Капитуляция лонгов:1")   # карточка:сторона (1 лонг, -1 шорт)
PAPER_SCALP_RISK_USD = float(os.environ.get("PAPER_SCALP_RISK_USD", "3"))          # риск на сделку, $ (при стопе 3% это позиция $100)
PAPER_SCALP_MAX_NOTIONAL = float(os.environ.get("PAPER_SCALP_MAX_NOTIONAL", "500"))
PAPER_SCALP_TP_ATR = float(os.environ.get("PAPER_SCALP_TP_ATR", "1.5"))            # цель в ATR(1ч), в пределах TP_MIN..TP_MAX от входа
PAPER_SCALP_TP_MIN = float(os.environ.get("PAPER_SCALP_TP_MIN", "0.02"))
PAPER_SCALP_TP_MAX = float(os.environ.get("PAPER_SCALP_TP_MAX", "0.03"))
PAPER_SCALP_STOP_ATR = float(os.environ.get("PAPER_SCALP_STOP_ATR", "2"))          # стоп в ATR(1ч), в пределах STOP_MIN..STOP_MAX
PAPER_SCALP_STOP_MIN = float(os.environ.get("PAPER_SCALP_STOP_MIN", "0.02"))
PAPER_SCALP_STOP_MAX = float(os.environ.get("PAPER_SCALP_STOP_MAX", "0.05"))
# ренж-скальп (четвёртая книга, 11.11): коридоры ренж-бота, вход прямо на снятии у края, выходы скальп-бота (PAPER_SCALP_* для цели/стопа)
PAPER_RSCALP = os.environ.get("PAPER_RSCALP", "1") == "1"
PAPER_RSCALP_N_HOURS = int(os.environ.get("PAPER_RSCALP_N_HOURS", "6"))              # локальный хай/лой: предыдущие N закрытых часов
PAPER_RSCALP_DELTA = float(os.environ.get("PAPER_RSCALP_DELTA", "0.001"))            # снятие: выход за уровень хотя бы на 0.1%
PAPER_RSCALP_RETURN_MIN = float(os.environ.get("PAPER_RSCALP_RETURN_MIN", "30"))     # возврат за уровень не позже чем через N минут
PAPER_RSCALP_ZONE = float(os.environ.get("PAPER_RSCALP_ZONE", "0.15"))               # только у края: верхние/нижние 15% коридора и за краем
PAPER_RSCALP_BEYOND = float(os.environ.get("PAPER_RSCALP_BEYOND", "0.03"))           # вынос дальше 3% за край — уже не ренж
PAPER_RSCALP_RISK_USD = float(os.environ.get("PAPER_RSCALP_RISK_USD", "3"))
PAPER_RSCALP_MAX_NOTIONAL = float(os.environ.get("PAPER_RSCALP_MAX_NOTIONAL", "500"))
PAPER_RSCALP_MIN_TURNOVER = float(os.environ.get("PAPER_RSCALP_MIN_TURNOVER", "0"))   # как у ренж-бота: все монеты сканера
PAPER_RSCALP_TELEGRAM = os.environ.get("PAPER_RSCALP_TELEGRAM", "0") == "1"
# пятая книга: «разгон тихой монеты» — шорт, когда обычно тихую монету разогнали на аномальном объёме (11.11, отчёт, раздел 24)
PAPER_PUMP = os.environ.get("PAPER_PUMP", "1") == "1"
PAPER_PUMP_RISE = float(os.environ.get("PAPER_PUMP_RISE", "0.10"))              # рост за 24 часа, не меньше
PAPER_PUMP_MULT = float(os.environ.get("PAPER_PUMP_MULT", "10"))                # оборот за сутки к норме монеты, не меньше
PAPER_PUMP_MIN_BASE = float(os.environ.get("PAPER_PUMP_MIN_BASE", "1e5"))       # норма оборота монеты: от $100 тыс в сутки...
PAPER_PUMP_MAX_BASE = float(os.environ.get("PAPER_PUMP_MAX_BASE", "2e6"))       # ...до $2 млн (выше эффекта на истории нет)
PAPER_PUMP_TP = float(os.environ.get("PAPER_PUMP_TP", "0.15"))                  # цель: −15% от входа (лимит)
PAPER_PUMP_STOP = float(os.environ.get("PAPER_PUMP_STOP", "0.25"))              # стоп: +25% от входа (рынок)
PAPER_PUMP_HOLD_H = float(os.environ.get("PAPER_PUMP_HOLD_H", "72"))            # не дольше трёх суток
PAPER_PUMP_COOLDOWN_H = float(os.environ.get("PAPER_PUMP_COOLDOWN_H", "48"))    # между входами по одной монете
# Форма разгона (12.11, замечание автора по BLUAI и KGEN): берём резкий всплеск на кульминации, а не поздний и не ползучий разгон.
PAPER_PUMP_HIGH_AGE_H = float(os.environ.get("PAPER_PUMP_HIGH_AGE_H", "3"))     # хай суток поставлен не раньше стольких часов назад; 0 — не проверять
PAPER_PUMP_HOT_MULT = float(os.environ.get("PAPER_PUMP_HOT_MULT", "20"))        # «горячий» час: оборот часа от стольких норм часа
PAPER_PUMP_MAX_HOT = int(os.environ.get("PAPER_PUMP_MAX_HOT", "3"))             # горячих часов за сутки не больше; 0 — не проверять
# 0 — поздние и ползучие разгоны берём, но помечаем: итоги «все входы» и «только резкие» считаются рядом (автор 12.11); 1 — такие сигналы пропускаем (в журнал пропусков)
PAPER_PUMP_SHAPE_SKIP = os.environ.get("PAPER_PUMP_SHAPE_SKIP", "0") == "1"
PAPER_PUMP_CALM_ATR = float(os.environ.get("PAPER_PUMP_CALM_ATR", "0.035"))    # «бурный» вход: поздний или ползучий разгон с ATR часа на входе от стольких (12.11, третья теория — только метка и итог)
# Запись стакана по монетам разгона (12.11, автор).
# Подробную историю стакана биржа не отдаёт, поэтому кандидата закрепляем в сборщике заранее и держим до конца сделки.
PAPER_PUMP_BOOK = os.environ.get("PAPER_PUMP_BOOK", "1") == "1"                 # 0 — не закреплять и не писать лестницу уровней
PAPER_PUMP_WATCH_RISE = float(os.environ.get("PAPER_PUMP_WATCH_RISE", "0.07"))  # кандидат: рост за сутки от стольких...
PAPER_PUMP_WATCH_MULT = float(os.environ.get("PAPER_PUMP_WATCH_MULT", "5"))     # ...и оборот к норме от стольких
PAPER_PUMP_WATCH_H = float(os.environ.get("PAPER_PUMP_WATCH_H", "6"))           # кандидата держим в стакане столько часов после последнего раза «близко»
PAPER_PUMP_WATCH_MAX = int(os.environ.get("PAPER_PUMP_WATCH_MAX", "15"))        # кандидатов одновременно не больше (сделки книги — сверх этого)
PAPER_PUMP_KEEP_BEFORE_H = float(os.environ.get("PAPER_PUMP_KEEP_BEFORE_H", "24"))   # «дело» разгона: сколько часов до сигнала не чистить
PAPER_PUMP_KEEP_AFTER_H = float(os.environ.get("PAPER_PUMP_KEEP_AFTER_H", "6"))      # ...и сколько после конца сделки писать и хранить
PAPER_PUMP_NOTIONAL = float(os.environ.get("PAPER_PUMP_NOTIONAL", "100"))       # сумма позиции, $ (как в бэктесте: итоги «при $100 на сделку»)
PAPER_PUMP_MAX_POSITIONS = int(os.environ.get("PAPER_PUMP_MAX_POSITIONS", "0")) # 0 — без лимита (в бэктесте одновременно было до 17)
PAPER_PUMP_TELEGRAM = os.environ.get("PAPER_PUMP_TELEGRAM", "0") == "1"
# «Всплеск часа» — шестая бумажная книга (12.11, случай TAIKO): ранний вход в тот же разгон по обороту последнего часа, пока
# суточный ×PAPER_PUMP_MULT ещё не набран. Работает только вместе с книгой разгона: полоса нормы, пауза, цель, стоп и срок —
# её (PAPER_PUMP_*). На истории 250 входов в год, +2.05% на сделку — как у книги разгона; книга нужна для сравнения на живых.
PAPER_SPIKE = os.environ.get("PAPER_SPIKE", "1") == "1"
PAPER_SPIKE_RISE = float(os.environ.get("PAPER_SPIKE_RISE", "0.10"))            # рост за 24 часа, не меньше
# Порог ×120 с 13.11 (было ×80): на минутных свечах 710 разгонов ранний вход при ×80 давал −0.72% на сделку, при ×120 — +1.97%,
# а ниже ×80 только хуже (отчёт, раздел 48)
PAPER_SPIKE_HOUR_MULT = float(os.environ.get("PAPER_SPIKE_HOUR_MULT", "120"))   # оборот последних 60 минут к норме часа, не меньше
PAPER_SPIKE_WATCH_HOUR_MULT = float(os.environ.get("PAPER_SPIKE_WATCH_HOUR_MULT", "40"))   # кандидат: час от стольких норм при росте от PAPER_PUMP_WATCH_RISE
PAPER_SPIKE_NOTIONAL = float(os.environ.get("PAPER_SPIKE_NOTIONAL", "100"))     # сумма позиции, $
PAPER_SPIKE_TELEGRAM = os.environ.get("PAPER_SPIKE_TELEGRAM", "0") == "1"
# «Разгон с ликвидациями лонгов» — бумажная книга для проверки находки 01.12.2026 (market/liq_pump.py): монета выросла на 10% за
# час, и за 30 минут до входа уже ликвидировали лонгов на $5 тыс и больше → шорт на час. В записи 11.11–01.12 такие разгоны дали
# +4.06% за час против +0.38% у остальных (63 и 374 случая), но срез найден задним числом — это гипотеза, не правило. В журнал
# liqp_events пишется каждый разгон, помеченный и нет; книга входит только по помеченным.
PAPER_LIQP = os.environ.get("PAPER_LIQP", "1") == "1"
PAPER_LIQP_RISE = float(os.environ.get("PAPER_LIQP_RISE", "0.10"))              # рост за окно (60 минут), не меньше
PAPER_LIQP_WINDOW_MIN = int(os.environ.get("PAPER_LIQP_WINDOW_MIN", "60"))      # окно роста, минут (в расчёте — час; менять только для проверки на копии)
PAPER_LIQP_QUIET_H = float(os.environ.get("PAPER_LIQP_QUIET_H", "4"))           # перед началом разгона такого роста не было столько часов
PAPER_LIQP_LIQ_MIN = float(os.environ.get("PAPER_LIQP_LIQ_MIN", "5000"))        # ликвидации лонгов за окно до входа, $, не меньше
PAPER_LIQP_LIQ_WINDOW_MIN = int(os.environ.get("PAPER_LIQP_LIQ_WINDOW_MIN", "30"))   # окно ликвидаций, минут
PAPER_LIQP_VENUES = tuple(x.strip() for x in os.environ.get("PAPER_LIQP_VENUES", "binance_fut").split(",") if x.strip())   # где книга входит: binance_fut, bybit
PAPER_LIQP_HOLD_H = float(os.environ.get("PAPER_LIQP_HOLD_H", "1"))             # выход по времени: в расчёте мерился шорт на час
PAPER_LIQP_STOP = float(os.environ.get("PAPER_LIQP_STOP", "0.25"))              # защитный стоп: +25% от входа
PAPER_LIQP_TP = float(os.environ.get("PAPER_LIQP_TP", "0.50"))                  # цель: −50% — нарочно далеко, книга повторяет замер «шорт на час»
PAPER_LIQP_NOTIONAL = float(os.environ.get("PAPER_LIQP_NOTIONAL", "100"))       # сумма позиции, $
PAPER_LIQP_TELEGRAM = os.environ.get("PAPER_LIQP_TELEGRAM", "0") == "1"
PAPER_LIQP_FLOW_DIR = os.environ.get("PAPER_LIQP_FLOW_DIR", "")                 # где лежат базы ленты с ликвидациями; пусто — папка сборщика (LEARN_DIR)
# Реальный счёт для книг разгона и всплеска (24.11.2026, market/live_pump.py): повторяет их входы на бирже монеты.
# dry — пробный режим (по умолчанию): заявки не отправляются, но шаги, минимальные суммы и лимиты настоящие;
# live — боевой: заявки уходят на биржу, новые сделки — только после кнопки «Торговля: вкл» на дашборде; 0 — выключено.
# Ключи — BINANCE_API_KEY / BINANCE_API_SECRET и BYBIT_API_KEY / BYBIT_API_SECRET, их кладёт владелец счёта.
LIVE_PUMP = {"1": "live", "": "0"}.get(os.environ.get("LIVE_PUMP", "dry").strip().lower(), os.environ.get("LIVE_PUMP", "dry").strip().lower())
LIVE_PUMP_NOTIONAL = float(os.environ.get("LIVE_PUMP_NOTIONAL", "0"))           # сумма сделки, $; в боевом режиме без неё входов нет
LIVE_PUMP_BOOKS = tuple(x.strip() for x in os.environ.get("LIVE_PUMP_BOOKS", "pump,spike").split(",") if x.strip())
LIVE_PUMP_SKIP_SHAPES = tuple(x.strip() for x in os.environ.get("LIVE_PUMP_SKIP_SHAPES", "creep").split(",") if x.strip())   # creep — ползучие, stale — поздние
LIVE_PUMP_VENUES = tuple(x.strip() for x in os.environ.get("LIVE_PUMP_VENUES", "binance,bybit").split(",") if x.strip())
_leverage = lambda name, default: (lambda v: -1 if v == "max" else int(v))(os.environ.get(name, default).strip().lower())   # noqa: E731 — число или max
LIVE_PUMP_LEVERAGE = _leverage("LIVE_PUMP_LEVERAGE", "2")                       # плечо монеты; 0 — не трогать; max — наибольшее для монеты (в коде −1)
LIVE_PUMP_MARGIN = os.environ.get("LIVE_PUMP_MARGIN", "isolated").strip().lower()   # Binance: isolated — изолированная маржа на монету, cross — общая, keep — не трогать
LIVE_PUMP_MAX_POSITIONS = int(os.environ.get("LIVE_PUMP_MAX_POSITIONS", "10"))   # одновременно; 0 — без лимита
LIVE_PUMP_DAY_LOSS = float(os.environ.get("LIVE_PUMP_DAY_LOSS", "0"))           # убыток за 24 часа, после которого новые сделки не открываются, $; 0 — выкл
LIVE_PUMP_STOP_BY = os.environ.get("LIVE_PUMP_STOP_BY", "last")                 # цена срабатывания стопа и цели: last — последняя сделка, mark — маркировка
LIVE_PUMP_TELEGRAM = os.environ.get("LIVE_PUMP_TELEGRAM", "1") == "1"           # сообщения о реальных сделках — только первому чату (владельцу)
# Реальный счёт для скальпа мульти-бота (24.11.2026, автор). Повторяет сделки мульти-бота от источника «скальп»: лонги и шорты,
# стоп и цель — как у бумажной сделки, сумма = риск / расстояние до стопа. Свои таблицы (live_scalp_*) и своя кнопка.
# Режимы те же: dry — пробный (по умолчанию), live — боевой, после кнопки «Торговля» в блоке на вкладке «Мульти-бот»; 0 — выключено.
LIVE_SCALP = {"1": "live", "": "0"}.get(os.environ.get("LIVE_SCALP", "dry").strip().lower(), os.environ.get("LIVE_SCALP", "dry").strip().lower())
LIVE_SCALP_RISK = float(os.environ.get("LIVE_SCALP_RISK", "10"))                # сколько заложено в стоп каждой сделки, $ (стоп 2–5% → позиция $500–200)
LIVE_SCALP_MAX_NOTIONAL = float(os.environ.get("LIVE_SCALP_MAX_NOTIONAL", "0")) # потолок суммы позиции, $; 0 — нет
LIVE_SCALP_VENUES = tuple(x.strip() for x in os.environ.get("LIVE_SCALP_VENUES", "binance,bybit").split(",") if x.strip())
LIVE_SCALP_LEVERAGE = _leverage("LIVE_SCALP_LEVERAGE", "5")                     # плечо монеты: число, max — наибольшее для монеты, 0 — не трогать; при изолированной марже не выше того, что держит ликвидацию за стопом
LIVE_SCALP_MARGIN = os.environ.get("LIVE_SCALP_MARGIN", "isolated").strip().lower()   # Binance: isolated | cross (общая маржа; автор 24.11) | keep
LIVE_SCALP_MAX_POSITIONS = int(os.environ.get("LIVE_SCALP_MAX_POSITIONS", "20")) # одновременно; 0 — без лимита
LIVE_SCALP_DAY_LOSS = float(os.environ.get("LIVE_SCALP_DAY_LOSS", "0"))         # убыток за 24 часа, после которого новые сделки не открываются, $; 0 — выкл
LIVE_SCALP_STOP_BY = os.environ.get("LIVE_SCALP_STOP_BY", "last")               # цена срабатывания стопа и цели: last | mark
LIVE_SCALP_TELEGRAM = os.environ.get("LIVE_SCALP_TELEGRAM", "1") == "1"         # сообщения о реальных сделках скальпа — только владельцу
# Реальный счёт для ренж-скальпа мульти-бота (07.12.2026, автор): третий блок, повторяет
# сделки мульти-бота от источника «ренж-скальп» (снятие хая или лоя у края коридора, лонг или шорт). Устроен как блок скальпа:
# стоп, цель и срок — как у бумажной сделки, сумма = риск / расстояние до стопа, свои таблицы (live_rscalp_*) и своя кнопка.
# Режимы те же: dry — пробный (по умолчанию), live — боевой после кнопки «Торговля», 0 — выключен. Настройки — как LIVE_SCALP_*.
LIVE_RSCALP = {"1": "live", "": "0"}.get(os.environ.get("LIVE_RSCALP", "dry").strip().lower(), os.environ.get("LIVE_RSCALP", "dry").strip().lower())
LIVE_RSCALP_RISK = float(os.environ.get("LIVE_RSCALP_RISK", "10"))                # сколько заложено в стоп каждой сделки, $
LIVE_RSCALP_MAX_NOTIONAL = float(os.environ.get("LIVE_RSCALP_MAX_NOTIONAL", "0")) # потолок суммы позиции, $; 0 — нет
LIVE_RSCALP_VENUES = tuple(x.strip() for x in os.environ.get("LIVE_RSCALP_VENUES", "binance,bybit").split(",") if x.strip())
LIVE_RSCALP_LEVERAGE = _leverage("LIVE_RSCALP_LEVERAGE", "5")                     # плечо монеты: число, max — наибольшее для монеты, 0 — не трогать
LIVE_RSCALP_MARGIN = os.environ.get("LIVE_RSCALP_MARGIN", "isolated").strip().lower()   # Binance: isolated | cross | keep
LIVE_RSCALP_MAX_POSITIONS = int(os.environ.get("LIVE_RSCALP_MAX_POSITIONS", "20")) # одновременно; 0 — без лимита
LIVE_RSCALP_DAY_LOSS = float(os.environ.get("LIVE_RSCALP_DAY_LOSS", "0"))         # убыток за 24 часа, после которого новые сделки не открываются, $; 0 — выкл
LIVE_RSCALP_STOP_BY = os.environ.get("LIVE_RSCALP_STOP_BY", "last")               # цена срабатывания стопа и цели: last | mark
LIVE_RSCALP_TELEGRAM = os.environ.get("LIVE_RSCALP_TELEGRAM", "1") == "1"         # сообщения о реальных сделках ренж-скальпа — только владельцу
PAPER_WICKS = os.environ.get("PAPER_WICKS", "1") == "1"                 # фитили (18.11): стоп и цель срабатывают и по касанию минутной свечи биржи между снимками цены
PAPER_WICK_SEC = float(os.environ.get("PAPER_WICK_SEC", "20"))          # не чаще чем раз в столько секунд проходить минутки по монетам с открытыми позициями
PAPER_MULTI = os.environ.get("PAPER_MULTI", "1") == "1"                 # мульти-бот (18.11): седьмая бумажная книга — сигналы ренж-бота, сетапов, скальпа и ренж-скальпа со своим набором фильтров на каждый источник (data/research/multibot_filters.json, выбор полным перебором по прошлым дням); 0 — выключить
PAPER_MULTI_TELEGRAM = os.environ.get("PAPER_MULTI_TELEGRAM", "0") == "1"   # слать сделки мульти-бота в Telegram
PAPER_MULTI_RISK_USD = float(os.environ.get("PAPER_MULTI_RISK_USD", "3"))            # мульти-бот: одинаковый риск на сделку, $ — в стоп каждой сделки заложена одна и та же сумма, от какого бы источника ни пришёл сигнал (сумма позиции = риск / расстояние до стопа; 21.11, автор); 0 — суммы как у книг-источников ($100 у ренжа и сетапов, риск $3 у скальпов)
PAPER_MULTI_MAX_NOTIONAL = float(os.environ.get("PAPER_MULTI_MAX_NOTIONAL", "500"))  # потолок суммы позиции мульти-бота при одинаковом риске: короткий стоп иначе раздувает позицию (стоп 0.03% при риске $3 — это $10 000)
PAPER_SCALP_SKIP_CONFLICT = os.environ.get("PAPER_SCALP_SKIP_CONFLICT", "1") == "1"   # у монеты есть встречная карточка — скальп не входит (11.11, INJ)
PAPER_SCALP_MAX_ATR = float(os.environ.get("PAPER_SCALP_MAX_ATR", "0.045"))        # и с ATR(1ч) от 4.5% цены тоже: стоп 5% для них шум (11.11, вход в INIT); 0 — без потолка
PAPER_SCALP_PRESSED_LONG = float(os.environ.get("PAPER_SCALP_PRESSED_LONG", "0.5"))      # скальп и ренж-скальп: лонг не берём, если от половины последних 6 часов цена закрывалась в нижней трети диапазона суток (прижата к лою); 0 — выключено
PAPER_SCALP_PRESSED_SHORT = float(os.environ.get("PAPER_SCALP_PRESSED_SHORT", "0"))      # то же для шорта у хая суток; выключено: на истории 08–10.11 такие шорты были в плюсе
PAPER_SCALP_MIN_ATR = float(os.environ.get("PAPER_SCALP_MIN_ATR", "0.007"))        # монеты с ATR(1ч) меньше 0.7% цены не скальпим (акции, золото)
PAPER_SCALP_MIN_TURNOVER = float(os.environ.get("PAPER_SCALP_MIN_TURNOVER", "2e6"))
PAPER_SCALP_HOLD_H = float(os.environ.get("PAPER_SCALP_HOLD_H", "24"))
PAPER_SCALP_COOLDOWN_MIN = float(os.environ.get("PAPER_SCALP_COOLDOWN_MIN", "30"))
PAPER_SCALP_MAX_POSITIONS = int(os.environ.get("PAPER_SCALP_MAX_POSITIONS", "0"))
PAPER_SCALP_TELEGRAM = os.environ.get("PAPER_SCALP_TELEGRAM", "0") == "1"

# ---- learn: озеро свечей, лента и стакан, модель (см. polyagent/learn/ROADMAP.md) ----
LEARN_DIR = Path(os.environ.get("POLYAGENT_LEARN_DIR", DATA_DIR / "learn"))
LEARN_DIR.mkdir(parents=True, exist_ok=True)
LEARN_FLOW_TOP = int(os.environ.get("LEARN_FLOW_TOP", "20"))              # ядро коллектора ленты/стакана: столько монет по обороту всегда
LEARN_FLOW_DYNAMIC = int(os.environ.get("LEARN_FLOW_DYNAMIC", "40"))      # плюс столько «проснувшихся» (всплеск, сетап) — там игрок
LEARN_FLOW_WAKE_H = float(os.environ.get("LEARN_FLOW_WAKE_H", "6"))        # сколько часов после всплеска монета считается проснувшейся
LEARN_FLOW_PIN_H = float(os.environ.get("LEARN_FLOW_PIN_H", "12"))         # «следить в стакане» по кнопке — на столько часов
LEARN_FLOW_TAPE_ALL = os.environ.get("LEARN_FLOW_TAPE_ALL", "1") == "1"      # лента (крупные сделки, выносы, перетягивания) по всем монетам, кроме тяжей; стакан — только у ядра и проснувшихся
LEARN_FLOW_TAPE_PER_CONN = int(os.environ.get("LEARN_FLOW_TAPE_PER_CONN", "200"))   # монет на одно соединение ленты без стакана
LEARN_FLOW_TAPE_MAX = int(os.environ.get("LEARN_FLOW_TAPE_MAX", "1000"))
LEARN_FLOW_TAPE_MINUTES_DAYS = int(os.environ.get("LEARN_FLOW_TAPE_MINUTES_DAYS", "3"))   # минутные агрегаты монет без стакана: столько дней (их сотни — год не влезет)
LEARN_BINANCE = os.environ.get("LEARN_BINANCE", "1") == "1"                # Binance Spot как основной источник ленты/стакана
LEARN_BINANCE_WS = os.environ.get("LEARN_BINANCE_WS", "wss://stream.binance.com:443/stream")   # запасной: wss://data-stream.binance.vision/stream
LEARN_BINANCE_DEPTH_MS = int(os.environ.get("LEARN_BINANCE_DEPTH_MS", "1000"))   # 100 или 1000: как часто Binance шлёт дельты стакана (фьючерсы: 100/250/500, 1000 → 500)
LEARN_BINANCE_FUT = os.environ.get("LEARN_BINANCE_FUT", "0") == "1"        # + Binance Futures (перпы USDⓈ-M) третьим источником → flow_binance_fut.db
LEARN_BINANCE_FUT_WS = os.environ.get("LEARN_BINANCE_FUT_WS", "wss://fstream.binance.com")   # база; адаптер сам ходит в /market (лента) и /public (стакан)
LEARN_BINANCE_FUT_REST = os.environ.get("LEARN_BINANCE_FUT_REST", "https://fapi.binance.com")   # REST фьючерсов Binance: история свечей/OI/фандинга для озера (pa learn sync --exchange binance_fut)
LEARN_BINANCE_WEIGHT_PER_MIN = int(os.environ.get("LEARN_BINANCE_WEIGHT_PER_MIN", "1800"))       # бюджет веса запросов к fapi в минуту (лимит Binance 2400 на IP)
LEARN_BINANCE_DATA_PER_MIN = int(os.environ.get("LEARN_BINANCE_DATA_PER_MIN", "150"))             # отдельный бюджет для /futures/data (OI, доля лонгов): у них свой, более жёсткий лимит
LEARN_FLOW_EXCLUDE = set(filter(None, os.environ.get(                        # тяжи: их стены и объёмы — обычное дело, не сигнал
    "LEARN_FLOW_EXCLUDE", "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,BNBUSDT,DOGEUSDT,ADAUSDT,TRXUSDT,LTCUSDT,BCHUSDT,LINKUSDT,AVAXUSDT,XAUUSDT,XAGUSDT").split(",")))
LEARN_FLOW_TELEGRAM = os.environ.get("LEARN_FLOW_TELEGRAM", "1") == "1"    # сильные сигналы ленты/стакана — в Telegram
LEARN_FLOW_TG_KINDS = frozenset(k.strip() for k in os.environ.get("LEARN_FLOW_TG_KINDS", "burst,big_cluster,liq_cascade").split(",") if k.strip())   # виды сигналов ленты для Telegram; перетягивания (campaign_*) и одиночные крупные сделки (big_trade) с 08.11 не идут — спам
LEARN_FLOW_ALERT_MIN_STRENGTH = int(os.environ.get("LEARN_FLOW_ALERT_MIN_STRENGTH", "3"))  # в Telegram: 3 = только «супер важное» (крупное перетягивание и его затухание, экстремальные выносы и сделки), 2 = и сильные, 1 = всё; на дашборде всегда всё
LEARN_CAMPAIGN_BIG_USD = float(os.environ.get("LEARN_CAMPAIGN_BIG_USD", "3e5"))   # перетягивание «крупное» от стольких $ (и ≥ 3 порогов монеты)
LEARN_BURST_TG_USD = float(os.environ.get("LEARN_BURST_TG_USD", "2e5"))            # вынос / серия крупных «супер важные» от стольких $ (и ≥ 3 порогов монеты)
LEARN_BIG_TRADE_TG_USD = float(os.environ.get("LEARN_BIG_TRADE_TG_USD", "2e5"))    # одна сделка «супер важная» от стольких $ (и ≥ 15 крупных монеты)
LEARN_WALL_DEPTH_FRAC = float(os.environ.get("LEARN_WALL_DEPTH_FRAC", "0.08"))     # стена ≥ такой доли всей глубины стороны в 2% от цены (в глубоких книгах Binance отсекает обычные заявки)
LEARN_WALL_QUIET_S = float(os.environ.get("LEARN_WALL_QUIET_S", "90"))             # после подписки стены, что уже стояли, новыми не считаем
LEARN_FLOW_DEPTH = int(os.environ.get("LEARN_FLOW_DEPTH", "200"))         # глубина стакана в подписке: 50 / 200 / 500
# Пороги относительные — у каждой монеты свой обычный оборот и своя обычная сделка; $-значения ниже — только нижние планки.
LEARN_BIG_TRADE_USD = float(os.environ.get("LEARN_BIG_TRADE_USD", "10000"))    # планка крупной сделки по рынку
LEARN_BIG_TRADE_MULT = float(os.environ.get("LEARN_BIG_TRADE_MULT", "15"))     # крупная = во столько раз больше медианной сделки монеты
LEARN_WALL_USD = float(os.environ.get("LEARN_WALL_USD", "20000"))              # планка стены
LEARN_WALL_MINUTES = float(os.environ.get("LEARN_WALL_MINUTES", "20"))         # стена ≥ столько обычных минут оборота монеты
LEARN_WALL_RATIO = float(os.environ.get("LEARN_WALL_RATIO", "8"))              # ... и во столько раз больше медианного уровня стакана
LEARN_BURST_USD = float(os.environ.get("LEARN_BURST_USD", "30000"))            # планка выноса по рынку за 10 с
LEARN_BURST_FLOOR_FRAC = float(os.environ.get("LEARN_BURST_FLOOR_FRAC", "0.005"))  # у тихой монеты планка выноса — такая доля её оборота за сутки
LEARN_BURST_FLOOR_MIN = float(os.environ.get("LEARN_BURST_FLOOR_MIN", "5000"))     # ... но не меньше стольких $ и не больше LEARN_BURST_USD; доля 0 — планка общая
LEARN_BURST_MULT = float(os.environ.get("LEARN_BURST_MULT", "5"))              # вынос ≥ столько обычных минут за 10 с
LEARN_BURST_RATIO = float(os.environ.get("LEARN_BURST_RATIO", "8"))            # ... и во столько раз больше обычных 10 секунд
LEARN_CAMPAIGN_USD = float(os.environ.get("LEARN_CAMPAIGN_USD", "50000"))      # планка перетягивания: односторонний поток за минуту
LEARN_CAMPAIGN_MULT = float(os.environ.get("LEARN_CAMPAIGN_MULT", "10"))       # ... ≥ столько обычных минут
LEARN_FLOW_MAX_TURNOVER = float(os.environ.get("LEARN_FLOW_MAX_TURNOVER", "1.5e8"))  # тяжи (оборот/сутки выше) в стакане не нужны
LEARN_SYNC_RPS = float(os.environ.get("LEARN_SYNC_RPS", "5"))                  # запросов свечей в секунду при докачке
LEARN_FLOW = os.environ.get("LEARN_FLOW", "0") == "1"                          # коллектор ленты/стакана внутри процесса market
LEARN_FLOW_KEEP_SNAP_DAYS = int(os.environ.get("LEARN_FLOW_KEEP_SNAP_DAYS", "30"))      # срезы стакана хранить столько дней
LEARN_FLOW_KEEP_EVENTS_DAYS = int(os.environ.get("LEARN_FLOW_KEEP_EVENTS_DAYS", "120"))  # крупные сделки, выносы, стены
LEARN_FLOW_KEEP_MINUTES_DAYS = int(os.environ.get("LEARN_FLOW_KEEP_MINUTES_DAYS", "365"))  # минутные агрегаты ленты
