"""
Тесты сервиса релевантности.

Это ядро продукта: is_zenit_relevant решает, попадёт ли новость в БД, а
calculate_importance/should_alert — уйдёт ли мгновенный алерт «СРОЧНО!» в канал.
Регрессия здесь либо заваливает канал спамом, либо молча теряет новости.
"""
import pytest

from app.services import relevance


# ---------- is_zenit_relevant ----------

@pytest.mark.parametrize(
    "title",
    [
        "Зенит подписал нового нападающего",
        "Семак прокомментировал победу",
        "Газпром Арена примет матч в субботу",
        "ЗЕНИТ ОБЫГРАЛ СОПЕРНИКА",  # регистр не важен
    ],
)
def test_relevant_titles(title):
    assert relevance.is_zenit_relevant(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "Спартак обыграл ЦСКА в дерби",
        "Локомотив объявил о трансфере",
    ],
)
def test_irrelevant_titles(title):
    assert relevance.is_zenit_relevant(title) is False


@pytest.mark.parametrize("title", ["", "   ", None])
def test_empty_title_is_not_relevant(title):
    """Парсеры иногда отдают пустой заголовок — падать нельзя."""
    assert relevance.is_zenit_relevant(title) is False


def test_blocklist_wins_over_zenit_keyword():
    """Блоклист проверяется первым: баскетбольный «Зенит» нам не нужен."""
    assert relevance.is_zenit_relevant("Зенит баскетбол уступил в матче") is False


@pytest.mark.parametrize(
    "title",
    [
        "Зенит по хоккею проиграл матч",   # хоккей -> хоккею
        "Зенит в баскетболе уступил",      # баскетбол -> баскетболе
        "Зенит по волейболу выиграл",      # волейбол -> волейболу
    ],
)
def test_blocklist_catches_inflected_forms(title):
    """
    Раньше блоклист сравнивал подстроку и склонения не ловил: 'хоккей' не
    входит в 'хоккею'. Сравнение лемм это закрывает.
    """
    assert relevance.is_zenit_relevant(title) is False


# ---------- calculate_importance ----------

def test_routine_zenit_news_is_not_important():
    """
    Регрессионный тест: раньше markers_extra.txt загружался в ключевики
    важности, из-за чего слово «Зенит» само по себе давало score 4 и любая
    новость улетала мгновенным алертом.
    """
    title = "В Зените рассказали о погоде на стадионе"
    score, _ = relevance.calculate_importance(title)
    assert score < 3
    assert relevance.should_alert(title) is False


def test_identity_markers_are_not_importance_keywords():
    """Маркеры принадлежности не должны попадать в ключевики важности."""
    importance = relevance.get_importance_keywords()
    for marker in ("зенит", "газпром арена", "семак"):
        assert marker not in importance


def test_zenit_as_subject_with_keyword_scores_max():
    score, emoji = relevance.calculate_importance("Зенит официально подписал контракт с нападающим")
    assert score == 4
    assert emoji == "🔥"


def test_player_with_keyword_triggers_alert():
    """Игрок + событие = алерт, даже если слова «Зенит» в заголовке нет."""
    assert relevance.should_alert("Латышенок получил травму и выбыл на месяц") is True


def test_zenit_mentioned_without_keyword_is_digest_only():
    score, _ = relevance.calculate_importance("Болельщики Зенита выбрали лучшего игрока месяца")
    assert score == 1


def test_unrelated_news_scores_zero():
    score, _ = relevance.calculate_importance("Спартак обыграл ЦСКА в дерби")
    assert score == 0


@pytest.mark.parametrize("title", ["", "   ", None])
def test_empty_title_scores_zero(title):
    score, emoji = relevance.calculate_importance(title)
    assert score == 0
    assert emoji == "•"


def test_should_alert_matches_threshold():
    """should_alert — это ровно score >= 3, без отдельной логики."""
    for title in [
        "Зенит официально подписал контракт с нападающим",
        "Латышенок получил травму",
        "Болельщики Зенита выбрали лучшего игрока",
        "Спартак обыграл ЦСКА",
    ]:
        score, _ = relevance.calculate_importance(title)
        assert relevance.should_alert(title) is (score >= 3)


# ---------- загрузка ключевиков ----------

def test_keyword_loaders_are_non_empty():
    """Пустой набор ключевиков = бот молча не сохраняет ничего."""
    assert relevance.get_club_markers()
    assert relevance.get_player_names()
    assert relevance.get_rival_clubs()
    assert relevance.get_importance_keywords()
    assert relevance.get_blocklist()
