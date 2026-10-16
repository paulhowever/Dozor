"""
Тесты схлопывания дублей между источниками.

Об одном трансфере пишут все источники сразу, но URL у них разные — уникальный
url такие дубли не ловит в принципе. Ошибка здесь видна прямо в канале: либо
четыре строки об одном событии, либо склеенные в одну разные новости.
"""

import json
from pathlib import Path

import pytest

from app.services import dedup

# Реальные заголовки из корпуса data/corpus/labeled-2026-09-09.jsonl
DUPLICATES = [
    (
        "РФС снял с «Ростова» трансферный бан («РБ Спорт»)",
        "РФС снял трансферный бан с «Ростова» — «РБ Спорт»",
    ),
    (
        "Олейников прошел медосмотр для ЦСКА и сегодня подпишет контракт по схеме «3+1»",
        "Sport24: Олейников сегодня прошёл медосмотр и подпишет контракт с ЦСКА",
    ),
    (
        "Гунько покинул пост главного тренера «Арсенала»",
        "Дмитрий Гунько подал в отставку с поста главного тренера «Арсенала»",
    ),
    (
        "Хвича Кварацхелия отреагировал на попадание в список номинантов на «Золотой мяч»",
        "Кварацхелия прокомментировал попадание в список номинантов на «Золотой мяч»",
    ),
]

# Пары, которые похожи шаблоном, но описывают разные события
NOT_DUPLICATES = [
    (
        "«Барселона» — «Фейеноорд»: во сколько начало матча Лиги чемпионов, где смотреть",
        "«Наполи» — «Арсенал»: во сколько начало матча Лиги чемпионов, где смотреть",
    ),
    (
        "«ПСЖ» — «Слован»: ориентировочные составы на матч Лиги чемпионов",
        "«Ливерпуль» — «Атлетико»: ориентировочные составы на матч Лиги чемпионов",
    ),
    (
        "«Ротор» проиграл «Волне» в матче Кубка России",
        "«Урал» не смог вовремя вылететь на матч Кубка России из-за переноса рейса",
    ),
]

ALL_TITLES = [t for pair in DUPLICATES + NOT_DUPLICATES for t in pair]

# Веса IDF имеют смысл только на достаточной истории: на десятке заголовков
# «лига чемпионов» выглядит редким словом. Берём настоящий корпус — так же,
# как в проде, где веса считаются по накопленным новостям.
CORPUS_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "corpus" / "labeled-2026-09-09.jsonl"
)


def _corpus_titles():
    with open(CORPUS_PATH, encoding="utf-8") as f:
        return [json.loads(line)["title"] for line in f if line.strip()]


@pytest.fixture(scope="module")
def idf():
    # Только история, без сравниваемых заголовков: иначе их собственные слова
    # становятся «частыми» и сходство падает. В проде веса тоже считаются по
    # накопленным новостям, а не по текущей пачке.
    return dedup.build_idf(_corpus_titles())


# Абсолютные границы, а не сама настройка. Сравнение с DEFAULT_THRESHOLD было
# тавтологией: порог можно было сдвинуть до 0.01, и тесты оставались зелёными.
# Замер на этих же данных: дубли дают 0.68–1.00, разные события — 0.00.
# Полоса 0.10–0.60 свободна, и держать её пустой — и есть смысл проверки.
DUPLICATE_FLOOR = 0.60
DIFFERENT_CEILING = 0.10


@pytest.mark.parametrize("a, b", DUPLICATES)
def test_duplicates_score_above_threshold(a, b, idf):
    score = dedup.similarity(dedup.tokens(a), dedup.tokens(b), idf)
    assert score >= DUPLICATE_FLOOR, f"{score:.2f} для дубля"
    assert score >= dedup.DEFAULT_THRESHOLD, (
        f"настроенный порог {dedup.DEFAULT_THRESHOLD} выше измеренной полосы дублей"
    )


@pytest.mark.parametrize("a, b", NOT_DUPLICATES)
def test_different_events_score_below_threshold(a, b, idf):
    score = dedup.similarity(dedup.tokens(a), dedup.tokens(b), idf)
    assert score <= DIFFERENT_CEILING, f"{score:.2f} для разных событий"
    assert score < dedup.DEFAULT_THRESHOLD, (
        f"настроенный порог {dedup.DEFAULT_THRESHOLD} ниже измеренной полосы шума"
    )
    assert score < dedup.DEFAULT_THRESHOLD, f"{score:.2f} для разных событий"


def test_boilerplate_only_overlap_scores_zero(idf):
    """
    Общие слова есть, но все шаблонные — значит про разные события.
    Без этого правила анонсы всех матчей тура склеивались в одну группу.
    """
    a = dedup.tokens(
        "«Барселона» — «Фейеноорд»: во сколько начало матча Лиги чемпионов, где смотреть"
    )
    b = dedup.tokens("«Наполи» — «Арсенал»: во сколько начало матча Лиги чемпионов, где смотреть")
    assert a & b, "шаблонные слова обязаны пересекаться, иначе тест ничего не проверяет"
    assert dedup.similarity(a, b, idf) == 0.0


def test_identical_titles_score_one(idf):
    t = dedup.tokens("Зенит подписал контракт с нападающим")
    assert dedup.similarity(t, t, idf) == pytest.approx(1.0)


def test_no_overlap_scores_zero(idf):
    a = dedup.tokens("Зенит подписал нападающего")
    b = dedup.tokens("Теннисистка вышла в четвертьфинал")
    assert dedup.similarity(a, b, idf) == 0.0


# ---------- кластеризация ----------


def test_cluster_groups_duplicates_and_keeps_the_first(idf):
    a, b = DUPLICATES[0]
    groups = dedup.cluster([a, "Совсем другая новость про фигурное катание", b], idf)
    assert [len(g) for g in groups] == [2, 1]
    assert groups[0][0] == a, "представителем остаётся первый — он идёт по важности"


def test_cluster_keeps_different_events_apart(idf):
    a, b = NOT_DUPLICATES[0]
    groups = dedup.cluster([a, b], idf)
    assert len(groups) == 2


def test_cluster_uses_complete_linkage():
    """
    Сводный заголовок похож сразу на несколько анонсов. При одноуровневом
    связывании он работает хабом и стягивает всё в одну группу — на корпусе
    из 224 заголовков так склеилось 17 новостей про разные матчи.
    """
    # Хаб: «продление контракта с „Реалом"» похоже и на ту же новость про
    # Гюлера, и на ДРУГУЮ — про Куртуа, а между собой они не похожи вовсе.
    # Прежние данные (сводка анонсов Лиги чемпионов) хабом не были: все три
    # пары давали ровно 0.00, и тест был верен при любом коде.
    hub = "Гюлер близок к продлению контракта с «Реалом» до 2032 года — Романо"
    same_event = "«Реал» и Гюлер продлят контракт до 2032 года"
    other_event = "Романо: Куртуа договорился с «Реалом» о продлении контракта до 2028 года"

    idf = dedup.build_idf(_corpus_titles())
    bags = {t: dedup.tokens(t) for t in (hub, same_event, other_event)}

    # Без этих трёх утверждений тест — тавтология. Проверял: на прежних данных
    # ВСЕ три пары давали сходство 0.000, и «в группе меньше трёх» было верно
    # при любом связывании, любом пороге и при вовсе выключенной кластеризации.
    hub_same = dedup.similarity(bags[hub], bags[same_event], idf)
    hub_other = dedup.similarity(bags[hub], bags[other_event], idf)
    pair = dedup.similarity(bags[same_event], bags[other_event], idf)

    # Без этих трёх утверждений тест — тавтология.
    assert hub_same >= dedup.DEFAULT_THRESHOLD, (
        f"хаб обязан быть похож на ту же новость ({hub_same:.2f}), иначе хаба нет"
    )
    assert hub_other >= dedup.DEFAULT_THRESHOLD, (
        f"и на чужую тоже ({hub_other:.2f}) — в этом и ловушка"
    )
    assert pair < dedup.DEFAULT_THRESHOLD, (
        f"а две крайние новости похожи быть не должны ({pair:.2f})"
    )

    groups = dedup.cluster([hub, same_event, other_event], idf)
    assert max(len(g) for g in groups) < 3, (
        "одноуровневое связывание стянуло бы через хаб два разных трансфера в "
        "одну группу — на корпусе из 224 заголовков так склеилось 17 новостей"
    )


def test_cluster_of_single_item(idf):
    assert dedup.cluster(["Одна новость про Зенит"], idf) == [["Одна новость про Зенит"]]


def test_cluster_of_nothing(idf):
    assert dedup.cluster([], idf) == []


# ---------- короткая история ----------


@pytest.mark.parametrize("history_size", [8, 20, 50, 75])
def test_short_history_disables_clustering(history_size):
    """
    Регрессия: гейт сравнивал MIN_IDF_DOCS с размером СЛОВАРЯ, а тот набирает
    полсотни слов уже на восьмом заголовке. В окне 8-99 новостей веса IDF ещё
    не отличают шаблон от сути, и анонсы разных матчей ЛЧ схлопывались в одну
    строку дайджеста, а второй матч молча помечался отправленным.
    """
    a = "«Барселона» — «Фейеноорд»: во сколько начало матча Лиги чемпионов, где смотреть"
    b = "«Наполи» — «Арсенал»: во сколько начало матча Лиги чемпионов, где смотреть"

    idf = dedup.build_idf(_corpus_titles()[:history_size])
    assert len(idf.weights) >= 50, "словарь уже большой — иначе тест ничего не проверяет"

    groups = dedup.cluster([a, b], idf)
    assert len(groups) == 2, "на короткой истории склеивать нельзя"


def test_full_history_enables_clustering():
    """На накопленной истории дедупликация обязана работать."""
    a, b = DUPLICATES[0]
    groups = dedup.cluster([a, b], dedup.build_idf(_corpus_titles()))
    assert len(groups) == 1


def test_idf_reports_document_count_not_vocabulary_size():
    idf = dedup.build_idf(_corpus_titles()[:30])
    assert idf.documents == 30
    assert len(idf.weights) > 30, "словарь всегда больше числа документов"


# ---------- IDF ----------


def test_build_idf_scores_common_words_lower():
    titles = ["Зенит обыграл Спартак", "Зенит обыграл ЦСКА", "Зенит обыграл Динамо"]
    idf = dedup.build_idf(titles)
    assert idf.weights["зенит"] < idf.weights["спартак"], (
        "слово из каждого заголовка весит меньше редкого"
    )


def test_build_idf_on_empty_input():
    assert dedup.build_idf([]).weights == {}
    assert dedup.build_idf([]).documents == 0
    assert dedup.rare_cutoff(dedup.Idf({}, 0)) == 0.0


def test_long_stopwords_are_dropped():
    """
    Два фильтра маскируют друг друга: короткие служебные слова отсекает длина,
    длинные — список. Проверять надо порознь, иначе снятие любого из них
    остаётся незамеченным.

    Здесь — только те стоп-слова, что ДЛИННЕЕ порога длины: «как», «это»,
    «что». Их держит исключительно список.
    """
    long_stopwords = {w for w in dedup.STOPWORDS if len(w) >= dedup.MIN_TOKEN_LENGTH}
    assert {"как", "это", "что"} <= long_stopwords, "образцы должны быть в списке"

    bag = dedup.tokens("Как это влияет на то что мы ждём")
    assert not (bag & long_stopwords), f"длинные служебные слова уцелели: {sorted(bag)}"
    assert "влиять" in bag, "значимые слова обязаны остаться"


def test_short_words_are_dropped_even_when_not_stopwords():
    """
    А здесь — короткое слово, которого в списке НЕТ: «мы», «то». Их держит
    только порог длины.
    """
    assert "мы" not in dedup.STOPWORDS and "то" not in dedup.STOPWORDS

    bag = dedup.tokens("Как это влияет на то что мы ждём")
    assert "мы" not in bag and "то" not in bag, f"короткие обрывки прошли: {sorted(bag)}"
    assert all(len(w) >= dedup.MIN_TOKEN_LENGTH for w in bag), sorted(bag)


def test_a_shared_stopword_does_not_make_two_headlines_similar(idf):
    """Прямое следствие: общие служебные слова не должны склеивать разное."""
    a = "Зенит и Спартак сыграют в Москве"
    b = "Динамо и Ростов сыграют в Казани"
    score = dedup.similarity(dedup.tokens(a), dedup.tokens(b), idf)
    assert score <= DIFFERENT_CEILING, f"{score:.2f} на одних служебных словах"
