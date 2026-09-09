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
    ("РФС снял с «Ростова» трансферный бан («РБ Спорт»)",
     "РФС снял трансферный бан с «Ростова» — «РБ Спорт»"),
    ("Олейников прошел медосмотр для ЦСКА и сегодня подпишет контракт по схеме «3+1»",
     "Sport24: Олейников сегодня прошёл медосмотр и подпишет контракт с ЦСКА"),
    ("Гунько покинул пост главного тренера «Арсенала»",
     "Дмитрий Гунько подал в отставку с поста главного тренера «Арсенала»"),
    ("Хвича Кварацхелия отреагировал на попадание в список номинантов на «Золотой мяч»",
     "Кварацхелия прокомментировал попадание в список номинантов на «Золотой мяч»"),
]

# Пары, которые похожи шаблоном, но описывают разные события
NOT_DUPLICATES = [
    ("«Барселона» — «Фейеноорд»: во сколько начало матча Лиги чемпионов, где смотреть",
     "«Наполи» — «Арсенал»: во сколько начало матча Лиги чемпионов, где смотреть"),
    ("«ПСЖ» — «Слован»: ориентировочные составы на матч Лиги чемпионов",
     "«Ливерпуль» — «Атлетико»: ориентировочные составы на матч Лиги чемпионов"),
    ("«Ротор» проиграл «Волне» в матче Кубка России",
     "«Урал» не смог вовремя вылететь на матч Кубка России из-за переноса рейса"),
]

ALL_TITLES = [t for pair in DUPLICATES + NOT_DUPLICATES for t in pair]

# Веса IDF имеют смысл только на достаточной истории: на десятке заголовков
# «лига чемпионов» выглядит редким словом. Берём настоящий корпус — так же,
# как в проде, где веса считаются по накопленным новостям.
CORPUS_PATH = Path(__file__).resolve().parent.parent / "data" / "corpus" / "labeled-2026-09-09.jsonl"


def _corpus_titles():
    with open(CORPUS_PATH, encoding="utf-8") as f:
        return [json.loads(line)["title"] for line in f if line.strip()]


@pytest.fixture(scope="module")
def idf():
    # Только история, без сравниваемых заголовков: иначе их собственные слова
    # становятся «частыми» и сходство падает. В проде веса тоже считаются по
    # накопленным новостям, а не по текущей пачке.
    return dedup.build_idf(_corpus_titles())


@pytest.mark.parametrize("a, b", DUPLICATES)
def test_duplicates_score_above_threshold(a, b, idf):
    score = dedup.similarity(dedup.tokens(a), dedup.tokens(b), idf)
    assert score >= dedup.DEFAULT_THRESHOLD, f"{score:.2f} для дубля"


@pytest.mark.parametrize("a, b", NOT_DUPLICATES)
def test_different_events_score_below_threshold(a, b, idf):
    score = dedup.similarity(dedup.tokens(a), dedup.tokens(b), idf)
    assert score < dedup.DEFAULT_THRESHOLD, f"{score:.2f} для разных событий"


def test_boilerplate_only_overlap_scores_zero(idf):
    """
    Общие слова есть, но все шаблонные — значит про разные события.
    Без этого правила анонсы всех матчей тура склеивались в одну группу.
    """
    a = dedup.tokens("«Барселона» — «Фейеноорд»: во сколько начало матча Лиги чемпионов, где смотреть")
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
    roundup = "«Ливерпуль» – «Атлетико», «Наполи» – «Арсенал», «Барселона» – «Фейеноорд». Превью матчей ЛЧ"
    liverpool = "«Ливерпуль» — «Атлетико»: ориентировочные составы на матч Лиги чемпионов"
    napoli = "«Наполи» — «Арсенал»: ориентировочные составы на матч Лиги чемпионов"

    titles = [roundup, liverpool, napoli]
    groups = dedup.cluster(titles, dedup.build_idf(_corpus_titles()))
    assert max(len(g) for g in groups) < 3, "разные матчи не должны оказаться в одной группе"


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
    assert idf.weights["зенит"] < idf.weights["спартак"], "слово из каждого заголовка весит меньше редкого"


def test_build_idf_on_empty_input():
    assert dedup.build_idf([]).weights == {}
    assert dedup.build_idf([]).documents == 0
    assert dedup.rare_cutoff(dedup.Idf({}, 0)) == 0.0
