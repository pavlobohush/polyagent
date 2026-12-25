"""Быстрый этап (микросекунды): темы по ключевым словам и балл важности.

Балл = вес источника + веса найденных тем + срочные слова (до 2) − штраф за мусор.
Новости с баллом >= NEWS_MIN_SCORE идут в Claude, остальные только сохраняются.
"""
import re

from .fetch import NewsItem

# тема: (вес, паттерны)
TOPICS: dict[str, tuple[int, list[str]]] = {
    "btc": (2, [r"\bbitcoin\b", r"\bbtc\b", r"\bsatoshi\b"]),
    "eth": (1, [r"\bethereum\b", r"\beth\b", r"\bvitalik\b"]),
    "crypto": (1, [r"\bcrypto", r"\bstablecoin", r"\btether\b", r"\busdt\b", r"\busdc\b", r"\bdefi\b",
                   r"\bblockchain\b", r"\bsolana\b", r"\bxrp\b", r"\bripple\b", r"\bmicrostrategy\b",
                   r"\bstrategy\b.*\bbitcoin", r"\bsaylor\b", r"\bminers?\b", r"\bhalving\b"]),
    "fed": (2, [r"\bfed\b", r"\bfederal reserve\b", r"\bfomc\b", r"\bpowell\b", r"\brate (cut|hike|decision)",
                r"\binterest rates?\b", r"\bbasis points\b", r"\bbps\b"]),
    "macro": (1, [r"\bcpi\b", r"\binflation\b", r"\bjobs report\b", r"\bnonfarm\b", r"\bpayrolls\b",
                  r"\bunemployment\b", r"\bgdp\b", r"\bpce\b", r"\brecession\b", r"\btreasur(y|ies)\b",
                  r"\byields?\b", r"\bdollar\b", r"\bdxy\b", r"\bgold\b", r"\boil\b", r"\bopec\b"]),
    "regulation": (2, [r"\bsec\b", r"\bcftc\b", r"\bregulat", r"\blawsuit\b", r"\betf\b", r"\bcongress\b",
                       r"\bsenate\b", r"\bbill\b", r"\bclarity act\b", r"\bgenius act\b", r"\bban(ned)?\b",
                       r"\bindict", r"\bcharges\b", r"\bsettle", r"\bsubpoena\b", r"\bguilty\b"]),
    "trump": (2, [r"\btrump\b", r"\bwhite house\b", r"\bexecutive order\b", r"\bpresident\b",
                  # заявления администрации двигают рынок так же, как сам Трамп (08.11 22:45: Рубио про Иран по Bloomberg → пролив)
                  r"\brubio\b", r"\bvance\b", r"\bhegseth\b", r"\bbessent\b", r"\blutnick\b", r"\bsecretary of state\b",
                  r"\btreasury secretary\b"]),
    "politics": (1, [r"\belection", r"\bpoll(s|ing)?\b", r"\bgovernor\b", r"\bimpeach", r"\bshutdown\b",
                     r"\bsupreme court\b", r"\bdemocrats?\b", r"\brepublicans?\b", r"\bmidterms?\b",
                     r"\bprime minister\b", r"\bparliament\b", r"\bvote[sd]?\b"]),
    "geo": (1, [r"\biran\b", r"\bisrael\b", r"\bgaza\b", r"\brussia", r"\bukrain", r"\bputin\b", r"\bzelensk",
                r"\bchina\b", r"\btaiwan\b", r"\bxi jinping\b", r"\bmissile", r"\bceasefire\b", r"\bwar\b",
                r"\bnato\b", r"\bsanction", r"\bnuclear\b", r"\bstrikes?\b", r"\binvasion\b", r"\btroops\b",
                r"\bvenezuela\b", r"\bnorth korea\b", r"\bchinese\b", r"\btehran\b", r"\bbeijing\b", r"\bkremlin\b",
                r"\bhouthi", r"\bhormuz\b", r"\bdrone", r"\bescalat", r"\bultimatum\b", r"\bairstrike", r"\bretaliat"]),
    "tariffs": (1, [r"\btariff"]),
    "hack": (2, [r"\bhack(ed|er|ers)?\b", r"\bexploit", r"\bdrained\b", r"\bbreach\b", r"\bstolen\b",
                 r"\brug ?pull\b", r"\bfrozen\b"]),
    "exchange": (1, [r"\bbinance\b", r"\bcoinbase\b", r"\bbybit\b", r"\bokx\b", r"\bkraken\b", r"\blisting\b",
                     r"\bwill list\b", r"\bdelist", r"\bhalt(s|ed)?\b", r"\bwithdrawals?\b", r"\boutage\b",
                     r"\bhyperliquid\b"]),
    "polymarket": (2, [r"\bpolymarket\b", r"\bprediction markets?\b", r"\bkalshi\b"]),
    "stocks": (1, [r"\bs&p\b", r"\bnasdaq\b", r"\bdow\b", r"\bwall street\b", r"\bstocks?\b", r"\bearnings\b"]),
    # гиганты и их первые лица: история с CEO Nvidia 08.11 набирала 2 балла из нужных 3 и в разбор не шла
    "megacap": (1, [r"\bnvidia\b", r"\btesla\b", r"\bapple\b", r"\bmicrosoft\b", r"\balphabet\b", r"\bgoogle\b", r"\bamazon\b",
                    r"\bmeta platforms\b", r"\btsmc\b", r"\bbroadcom\b", r"\bamd\b", r"\bopenai\b", r"\bpalantir\b",
                    r"\bjensen huang\b", r"\bmusk\b", r"\bzuckerberg\b", r"\baltman\b"]),
    "corporate": (1, [r"\bceo\b", r"\bboard of directors\b", r"\bespionage\b", r"\bspy\b", r"\bforeign intelligence\b",
                      r"\bintelligence (agency|services?|officials?)\b", r"\bprobe\b", r"\binvestigat", r"\bsteps? down\b",
                      r"\bousted\b", r"\bscandal\b", r"\baffair\b"]),
}

URGENT = [r"\bbreaking\b", r"\bjust in\b", r"\bannounce", r"\bapprove", r"\breject", r"\bhalt", r"\bemergency\b",
          r"\bsurge", r"\bplunge", r"\bcrash", r"\brecord\b", r"\ball-time high\b", r"\bath\b", r"\bsigns\b",
          r"\bsigned\b", r"\bofficial", r"\bconfirm", r"\bresign", r"\bfired\b", r"\bdies\b", r"\bdead\b",
          r"\bkilled\b", r"\bexplosion\b", r"\battack", r"\bdeal\b", r"\bagree", r"\bcuts?\b", r"\braises?\b",
          r"\bultimatum\b", r"\bcollapse", r"\bsuspend", r"\bescalat", r"\bimminent\b", r"\bretaliat", r"\bunacceptable\b",
          r"\bwalks? (out|away)\b"]

# заголовки, которые почти всегда мусор для трейдинга
NOISE = [r"^(image|video|quote) post from\b",   # Truth Social без текста (архив trumpstruth)
         r"\bsponsored\b", r"\bpress release\b", r"\bpromo", r"\bgiveaway\b", r"\bprice prediction\b",
         r"\bhow to\b", r"\bopinion\b", r"\bweekly\b", r"\broundup\b", r"\brecap\b", r"\btop \d+\b",
         r"\bbest\b.*\b(wallet|exchange|casino|app)s?\b", r"\bairdrop\b", r"\bmeme ?coin", r"\bpresale\b",
         r"\bcasino\b", r"\bbonus\b", r"\bgift card", r"\blucky draw\b", r"\bcampaign\b", r"\breferral\b",
         r"\b(sells|buys|acquires|disposes)\b.*\$[\d.,]+[mk]?\b.*\b(shares|stock)\b"]

TIER_WEIGHT = {1: 3, 2: 1, 3: 0}

_TOPICS = {name: (w, [re.compile(p) for p in pats]) for name, (w, pats) in TOPICS.items()}
_URGENT = [re.compile(p) for p in URGENT]
_NOISE = [re.compile(p) for p in NOISE]


def score_item(item: NewsItem) -> tuple[int, list[str]]:
    """Возвращает (балл, список тем). Темы 'urgent' и 'noise' служебные."""
    text = f"{item.title} {item.summary[:300]}".lower()
    title = item.title.lower()
    topics: list[str] = []
    score = TIER_WEIGHT.get(item.tier, 0)
    for name, (w, pats) in _TOPICS.items():
        if any(p.search(text) for p in pats):
            topics.append(name)
            # у новых рынков Polymarket тема polymarket есть всегда — балла за неё не даём
            if not (name == "polymarket" and item.source == "polymarket_new"):
                score += w
    urgent = sum(1 for p in _URGENT if p.search(title))
    if urgent:
        topics.append("urgent")
        score += min(urgent, 2)
    if any(p.search(title) for p in _NOISE):
        topics.append("noise")
        score -= 2
    return max(score, 0), topics
