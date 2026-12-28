"""
Near-duplicate detection across sources.

Одну и ту же новость пишут все источники сразу. URL у них разные, поэтому
дедупликация по ссылке такие дубли не ловит в принципе: в дайджест уходит
четыре строки об одном событии, а по важной новости — до четырёх «СРОЧНО!».

Сходство считается по леммам с весом IDF. Голый Жаккар здесь не работает:
анонсы матчей похожи друг на друга шаблонными словами («лига чемпионов»,
«во сколько», «где смотреть»), и разные матчи получают тот же вес, что и
настоящие дубли. Замер на корпусе из 224 заголовков:

    «Барселона — Фейеноорд: счёт» / «Барселона – Фейеноорд»
        Жаккар 0.29 -> IDF 0.61   (дубль, поднялся)
    «Барселона — Фейеноорд: трансляция» / «Наполи — Арсенал: во сколько»
        Жаккар 0.27 -> IDF 0.22   (не дубль, опустился)

Эмбеддинги для этого не нужны: редкие слова (имена, клубы) и так несут почти
весь сигнал, а torch ради этого тянуть в бот несоразмерно.
"""

import logging
import math
from collections import Counter
from typing import NamedTuple

from sqlalchemy import select

from app.core.database import NewsItem
from app.services import relevance

log = logging.getLogger("Dedup")

# Служебные слова: в каждом втором заголовке, сигнала не несут.
STOPWORDS = frozenset(
    {
        "в",
        "и",
        "на",
        "о",
        "об",
        "с",
        "со",
        "не",
        "по",
        "за",
        "из",
        "у",
        "к",
        "что",
        "для",
        "а",
        "но",
        "он",
        "она",
        "это",
        "как",
        "от",
        "до",
        "же",
        "the",
        "of",
        "in",
    }
)

MIN_TOKEN_LENGTH = 3

# Порог сходства, выше которого две новости считаются одним событием.
# Подобран перебором на корпусе из 224 заголовков (склеек / из них ошибочных):
#   0.45 -> 15/2    0.50 -> 11/1    0.55 -> 9/1    0.65 -> 7/1
# На 0.55 ошибок столько же, сколько на 0.65, а полезных склеек больше.
DEFAULT_THRESHOLD = 0.55

# Ниже этого числа ЗАГОЛОВКОВ веса IDF бессмысленны: пока история короткая,
# даже «лига чемпионов» выглядит редким словом. Замерено на корпусе — пара
# заведомо разных анонсов ЛЧ даёт сходство 0.74-0.77 вплоть до 75 заголовков
# и падает до нуля только около сотни:
#   8 док. -> 0.76    50 -> 0.74    75 -> 0.77    100 -> 0.00    224 -> 0.00
# Считать надо именно документы: словарь набирает полсотни слов уже на
# восьмом заголовке, и гейт по его размеру ничего не защищает.
MIN_IDF_DOCS = 100


class Idf(NamedTuple):
    """Веса слов и объём истории, по которой они посчитаны."""

    weights: dict
    documents: int


def tokens(title: str) -> frozenset:
    """Значимые леммы заголовка. Из форм слова берём алфавитно первую (min)."""
    out = set()
    for forms in relevance.lemmatize(title):
        if not forms:
            continue
        word = min(forms)
        if len(word) >= MIN_TOKEN_LENGTH and word not in STOPWORDS:
            out.add(word)
    return frozenset(out)


def build_idf(titles) -> dict:
    """
    Вес слов по редкости на переданном наборе заголовков.

    Чем чаще слово встречается, тем меньше оно значит: «матч» есть везде,
    «Фейеноорд» — примета конкретного события.
    """
    bags = [tokens(t) for t in titles]
    total = len(bags)
    if not total:
        return Idf({}, 0)
    freq = Counter()
    for bag in bags:
        freq.update(bag)
    weights = {word: math.log(total / (1 + count)) + 1.0 for word, count in freq.items()}
    return Idf(weights, total)


def default_weight(idf: dict) -> float:
    """
    Вес слова, которого нет в истории.

    Такое слово ни разу не встречалось, то есть максимально различительно —
    ему полагается вес наравне со словами-одиночками. Раньше подставлялась
    единица, и незнакомые слова считались шаблонными: два одинаковых
    заголовка про свежее событие получали сходство 0.
    """
    return max(idf.weights.values()) if idf.weights else 1.0


def rare_cutoff(idf: dict) -> float:
    """
    Граница «различительного» слова.

    Медиана берётся только по словам, встречающимся более чем в одном
    заголовке: слова-одиночки имеют максимальный вес, их большинство, и
    медиана по всему словарю оказывается выше любого слова, которое вообще
    может быть общим у двух заголовков — тогда не склеивается ничего.

    Ниже границы лежит шаблонная лексика источника («матч», «лига»,
    «смотреть»), выше — имена, клубы, топонимы.
    """
    if not idf.weights:
        return 0.0
    weights = sorted(idf.weights.values())
    hapax_weight = weights[-1]
    shareable = [w for w in weights if w < hapax_weight] or weights
    return shareable[len(shareable) // 2]


def similarity(a: frozenset, b: frozenset, idf: dict, cutoff: float = None) -> float:
    """
    Косинус между заголовками во взвешенном пространстве лемм (0..1).

    Ноль, если у заголовков нет ни одного общего различительного слова.
    Анонсы матчей состоят почти целиком из шаблона («лига чемпионов»,
    «ориентировочные составы», «во сколько начало», «где смотреть»), и без
    этого условия «Наполи — Арсенал» и «Спортинг — Галатасарай» считались
    одной новостью: общих слов много, но ни одно из них не про событие.
    """
    shared = a & b
    if not shared:
        return 0.0

    if cutoff is None:
        cutoff = rare_cutoff(idf)
    fallback = default_weight(idf)
    if not any(idf.weights.get(w, fallback) >= cutoff for w in shared):
        return 0.0

    def norm(bag):
        return math.sqrt(sum(idf.weights.get(w, fallback) ** 2 for w in bag))

    numerator = sum(idf.weights.get(w, fallback) ** 2 for w in shared)
    denominator = norm(a) * norm(b)
    return numerator / denominator if denominator else 0.0


def cluster(items, idf: dict, threshold: float = DEFAULT_THRESHOLD, key=str):
    """
    Сгруппировать элементы по событию.

    Возвращает список групп в порядке первого появления; порядок внутри группы
    сохраняется, поэтому первый элемент — представитель, если вход отсортирован
    по важности.

    Связывание полное (complete-link): новость попадает в группу, только если
    похожа на КАЖДОГО её участника. Одноуровневое связывание здесь разваливается
    — сводные заголовки вроде «Ливерпуль – Атлетико, Наполи – Арсенал,
    Барселона – Фейеноорд. Превью матчей ЛЧ» похожи сразу на все анонсы и
    работают хабом: на корпусе из 224 заголовков один такой стянул в общую
    группу 17 новостей про разные матчи.
    """
    if idf.documents < MIN_IDF_DOCS:
        # Истории слишком мало, чтобы отличить шаблон от сути события.
        return [[item] for item in items]

    bags = [tokens(key(item)) for item in items]
    cutoff = rare_cutoff(idf)
    groups = []  # списки индексов
    for i in range(len(items)):
        for group in groups:
            if all(similarity(bags[i], bags[j], idf, cutoff) >= threshold for j in group):
                group.append(i)
                break
        else:
            groups.append([i])
    return [[items[i] for i in group] for group in groups]


async def collapse(scored_items, session):
    """
    Схлопнуть дубли между источниками. Возвращает (оставшиеся, {id: [дубли]}).

    Ссылки у одного события разные, поэтому уникальный url его не ловит: об
    одном трансфере пишут все сразу. Представителем группы становится первый, а
    список приходит отсортированным по важности — то есть самая весомая
    формулировка события.

    Весь трёхшаговый ритуал — набрать историю, построить IDF, кластеризовать —
    живёт здесь, а не размазан между дайджестом и этим модулем. В дайджесте он
    производил словарь `duplicates`, который читался через пятьдесят строк, и
    читателю приходилось помнить его устройство, пока он разбирает отправку.
    """
    titles = await recent_titles(session)
    idf = build_idf(titles)
    clusters = cluster(scored_items, idf, key=lambda triple: triple[0].title)

    duplicates, deduped = {}, []
    for group in clusters:
        head = group[0]
        deduped.append(head)
        others = [it for it, _, _ in group[1:]]
        if others:
            duplicates[head[0].id] = others

    if len(deduped) < len(scored_items):
        log.info(f"Dedup: {len(scored_items)} items collapsed into {len(deduped)} events")
    return deduped, duplicates


async def recent_titles(session, limit: int = 1000):
    """
    Заголовки для расчёта весов IDF.

    Считать редкость по одной пачке дайджеста нельзя: в ней десятки строк, и
    любое слово выглядит редким. Берём накопленную историю.
    """
    stmt = select(NewsItem.title).order_by(NewsItem.dt_detect_utc.desc()).limit(limit)
    result = await session.execute(stmt)
    return [row[0] for row in result.all()]
