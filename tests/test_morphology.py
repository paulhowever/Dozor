"""
Тесты морфологического матчинга и разбора омонимии фамилий.

Сравнение подстрок ошибалось в обе стороны, и оба класса замерены на живых
заголовках:
  ложные срабатывания — «вега» (фамилия) внутри «Лас-Вегасе», «гол» внутри
                        «голосование»;
  пропуски            — «хоккей» из блоклиста не входит в «хоккею».
"""
import pytest

from app.services import relevance


# ---------- лемматизация ----------

def test_lemmatize_normalizes_inflections():
    assert relevance.lemmatize("Зенита") == ("зенит",)
    assert relevance.lemmatize("В Зените рассказали") == ("в", "зенит", "рассказать")


def test_lemmatize_drops_punctuation_and_digits():
    assert relevance.lemmatize("«Зенит» — 2:0!") == ("зенит",)


def test_lemmatize_handles_empty_input():
    assert relevance.lemmatize("") == ()
    assert relevance.lemmatize(None) == ()


# ---------- ложные срабатывания подстроки ----------

@pytest.mark.parametrize(
    "title, note",
    [
        ("Райан Гарсия пропустил битву взглядов с Бенном в Лас-Вегасе", "«вега» внутри «Вегасе»"),
        ("Голландия объявила состав на матч", "«гол» внутри «Голландия»"),
    ],
)
def test_substring_false_positives_are_gone(title, note):
    assert relevance.is_zenit_relevant(title) is False, note


@pytest.mark.parametrize(
    "title",
    [
        "Зенит: прошло голосование болельщиков",   # «гол» внутри «голосование»
        "Зенит: контрактник армии дал интервью",   # «контракт» внутри «контрактник»
        "Зенит: дебютант шоу-бизнеса приехал",     # «дебют» внутри «дебютант»
    ],
)
def test_importance_is_not_triggered_by_word_fragments(title):
    """Обломок слова не должен делать новость важной и слать срочный алерт."""
    score, _ = relevance.calculate_importance(title)
    assert score < 3
    assert relevance.should_alert(title) is False


# ---------- склонения по-прежнему ловятся ----------

@pytest.mark.parametrize(
    "title",
    [
        "Зенит подписал контракт",
        "Болельщики Зенита выбрали игрока",
        "В Зените рассказали о сборах",
        "Игроку Зенитом продлён контракт",
    ],
)
def test_inflected_club_name_still_matches(title):
    assert relevance.is_zenit_relevant(title) is True


def test_inflected_importance_keyword_matches():
    """«травма» должна находиться в «травме», иначе теряем важные новости."""
    score, _ = relevance.calculate_importance("Зенит официально объявил о травме Вендела")
    assert score >= 3


# ---------- омонимия фамилий ----------

def test_player_surname_with_rival_club_is_rejected():
    """
    Соболев есть в ростере «Зенита», но заголовок — про однофамильца из
    «Торпедо». Единственный сигнал — фамилия, рядом назван чужой клуб.
    """
    assert relevance.is_zenit_relevant("Леонид Соболев рассказал о стадионе «Торпедо»") is False


def test_club_marker_beats_the_homonym_rule():
    """Если «Зенит» назван прямо, чужой клуб в заголовке ничего не отменяет."""
    assert relevance.is_zenit_relevant("Соболев забил за Зенит в ворота Спартака") is True


def test_player_surname_alone_is_still_relevant():
    """Без чужого клуба фамилия игрока остаётся достаточным сигналом."""
    assert relevance.is_zenit_relevant("Латышенок получил травму и выбыл на месяц") is True


def test_club_markers_exclude_player_names():
    """Маркеры клуба — про клуб, фамилии игроков туда попадать не должны."""
    markers = relevance.get_club_markers()
    assert "зенит" in markers
    assert "семак" in markers
    assert "соболев" not in markers


def test_rival_clubs_are_loaded():
    rivals = relevance.get_rival_clubs()
    assert "спартак" in rivals
    assert "торпедо" in rivals
    assert "зенит" not in rivals
