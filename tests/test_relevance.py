"""
Тесты сервиса релевантности.

Это ядро продукта: is_zenit_relevant решает, попадёт ли новость в БД, а
calculate_importance/should_alert — уйдёт ли мгновенный алерт в канал.
Регрессия здесь либо заваливает канал спамом, либо молча теряет новости.
"""

import pytest

from app.core.config import settings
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
        "Зенит по хоккею проиграл матч",  # хоккей -> хоккею
        "Зенит в баскетболе уступил",  # баскетбол -> баскетболе
        "Зенит по волейболу выиграл",  # волейбол -> волейболу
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
    assert relevance.alerts_by_rules_only(title) is False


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
    assert relevance.alerts_by_rules_only("Латышенок получил травму и выбыл на месяц") is True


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
    """should_alert — это ровно score >= настроенный порог, без своей логики."""
    for title in [
        "Зенит официально подписал контракт с нападающим",
        "Латышенок получил травму",
        "Болельщики Зенита выбрали лучшего игрока",
        "Спартак обыграл ЦСКА",
    ]:
        score, _ = relevance.calculate_importance(title)
        assert relevance.alerts_by_rules_only(title) is (score >= settings.ALERT_MIN_LEVEL)


# ---------- загрузка ключевиков ----------


def test_keyword_loaders_are_non_empty():
    """Пустой набор ключевиков = бот молча не сохраняет ничего."""
    assert relevance.get_club_markers()
    assert relevance.get_player_names()
    assert relevance.get_rival_clubs()
    assert relevance.get_importance_keywords()
    assert relevance.get_blocklist()


# ---------- неоднозначные фамилии ----------
#
# Фамилия сама по себе — слабый сигнал, а часть ростера вдобавок совпадает с
# чужими людьми и обычными словами. Такие засчитываются только вместе с клубным
# маркером. Список — data/players_ambiguous.txt.


@pytest.mark.parametrize(
    "title",
    [
        "Наумов: «Локомотив» провалил трансферное окно, Мостовой – единственное светлое пятно",
        "Мостовой о подготовке Овечкина к 22-му сезону в НХЛ",
        "Жоао Педро впервые стал игроком месяца в АПЛ",
        "Андреева упустила шанс обыграть сильнейшую американку",
        "Экс-совладелец «Торпедо» Соболев рассказал о планах построить базу",
    ],
)
def test_ambiguous_surname_alone_is_not_enough(title):
    """
    Александр Мостовой — эксперт, Жоао Педро играет за «Челси», Андреева — из
    тенниса. Без клубного маркера такие заголовки в канал не идут.
    """
    assert relevance.is_zenit_relevant(title) is False


@pytest.mark.parametrize(
    "title",
    [
        "Андрей Мостовой продлил контракт с «Зенитом»",
        "Педро забил за «Зенит» в матче с «Локомотивом»",
        "Соболев вышел в стартовом составе «Зенита»",
    ],
)
def test_ambiguous_surname_with_a_club_marker_counts(title):
    """Рядом с клубным маркером неоднозначность исчезает."""
    assert relevance.is_zenit_relevant(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "Глушенков признан лучшим нападающим месяца",
        "Кассьерра оформил дубль",
    ],
)
def test_unambiguous_surname_is_enough_on_its_own(title):
    """
    Полноту это правило снижать не должно: фамилии, которых нет в списке
    неоднозначных, по-прежнему работают сами по себе.
    """
    assert relevance.is_zenit_relevant(title) is True


def test_ambiguous_list_matches_the_roster():
    """
    Фамилия, которой нет в ростере, в списке неоднозначных бессмысленна:
    она ничего не ослабляет и только вводит в заблуждение при чтении.
    """
    extra = relevance.get_ambiguous_players() - relevance.get_player_names()
    assert not extra, f"нет в ростере: {sorted(extra)}"


@pytest.mark.parametrize(
    "cyrillic, latin",
    [
        ("мостовой", "mostovoy"),
        ("соболев", "sobolev"),
        ("педро", "pedro"),
        ("жерсон", "gerson"),
    ],
)
def test_both_spellings_of_an_ambiguous_name_are_weak(cyrillic, latin):
    """
    Ростер хранит каждую фамилию дважды — кириллицей и латиницей. Первая
    редакция списка перечислила только кириллицу, и «Pedro scores for Chelsea»
    проходил как новость про «Зенит», хотя «Педро» уже был ослаблен.
    """
    strong = relevance.get_strong_player_names()
    assert cyrillic not in strong
    assert latin not in strong, "латинская форма осталась сильной"


def test_a_foreign_club_does_not_make_a_roster_name_irrelevant():
    """
    Зарубежные клубы сознательно НЕ внесены в data/other_clubs.txt: «Зенит»
    играет в еврокубках, и «Глушенков забил «Бенфике»» — своя новость, а не
    чужая. Замер показал, что прироста точности такое внесение не даёт.
    """
    assert relevance.is_zenit_relevant("Глушенков забил «Бенфике» в Лиге чемпионов") is True


# ---------- экс-игроки и воспитанники ----------


@pytest.mark.parametrize(
    "title",
    [
        "Бывший полузащитник «Зенита» Виктор Файзулин стал миллиардером",
        "Экс-хавбек «Зенита» Ахметов вернётся в «Крылья Советов»",
        "У воспитанника «Зенита» Столбова первый гол в РПЛ",
        "Антон Заболотный — о самых больших премиальных в «Зените»",
    ],
)
def test_former_players_are_relevant(title):
    """
    Решение P-19: новости про ушедших из клуба и про воспитанников академии
    идут в канал.

    Фильтр пропускал их и раньше — менялась не логика, а спецификация. До этого
    корпус был размечен по обратному решению, и девять таких строк числились
    ошибками фильтра, которых он не совершал: precision на объединённом корпусе
    вырос с 0.94 до 1.00 после одной лишь переразметки.
    """
    assert relevance.is_zenit_relevant(title) is True


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Известный пробел: сравнение с клубом принимается за новость о нём. "
        "Единственное ложное срабатывание релевантности на обоих корпусах. "
        "Чинить узким правилом на «уровня» — подгонка под один пример, поэтому "
        "ждём второго случая. Тест строгий: начнёт проходить — скажет об этом."
    ),
)
def test_a_comparison_with_the_club_is_not_news_about_it():
    """
    Граница решения: «клуб уровня «Зенита»» — новость про ЦСКА, а не про нас.
    Упоминание ради сравнения должно оставаться нерелевантным.
    """
    title = (
        "Слуцкий раскрыл, что необходимо ЦСКА, чтобы претендовать на статус клуба уровня «Зенита»"
    )
    assert relevance.is_zenit_relevant(title) is False


def test_a_missing_dictionary_is_loud(caplog, tmp_path):
    """
    Пути к словарям относительные. При запуске не из корня репозитория — через
    launchd, systemd, cron — не находился ни один: блоклист пуст, чужие клубы
    пусты, неоднозначные фамилии пусты. Бот работал, пропускал в канал то, что
    обязан был отсечь, и в логе об этом не было ни строки.
    """
    import logging

    with caplog.at_level(logging.WARNING):
        result = relevance._load_from_files([str(tmp_path / "нет-такого.txt")])

    assert result == set()
    assert any("not found" in r.message for r in caplog.records), (
        "отсутствие словаря обязано попасть в лог"
    )
    assert any("cwd=" in r.message for r in caplog.records), (
        "без рабочего каталога причину не найти"
    )


def test_an_existing_dictionary_is_quiet(caplog):
    """Предупреждение на каждый штатный запуск читать перестанут."""
    import logging

    with caplog.at_level(logging.WARNING):
        relevance._load_from_files(["data/other_clubs.txt"])
    assert not [r for r in caplog.records if "not found" in r.message]


def test_a_strong_surname_loses_to_a_rival_club():
    """
    Вето по чужому клубу: фамилия есть, «Зенита» нет, чужой клуб назван —
    новость не наша.

    Все прежние тесты этого правила брали «Соболева», а он лежит в
    players_ambiguous.txt и отсекается веткой ВЫШЕ, не доходя до вето. Тесты
    были зелёными по неверной причине, а само правило удалялось незаметно.
    """
    strong = relevance.get_strong_player_names()
    assert "глушенков" in strong, (
        "образец должен быть сильной фамилией, иначе проверяется не та ветка"
    )
    assert "глушенков" not in relevance.get_ambiguous_players(), (
        "образец не должен быть в списке неоднозначных"
    )

    assert relevance.is_zenit_relevant("Глушенков перешёл в «Спартак»") is False
    # И обратное: без чужого клуба сильная фамилия проходит.
    assert relevance.is_zenit_relevant("Глушенков забил победный гол") is True


def test_a_rival_club_does_not_veto_when_zenit_is_named():
    """Вето снимается клубным маркером: «Глушенков забил „Спартаку"» — про нас."""
    assert relevance.is_zenit_relevant("Глушенков из «Зенита» забил «Спартаку»") is True


# --- Женская фамилия против мужской в косвенном падеже -----------------------
#
# «Хохлова» — это и фамилия игрока женской команды в именительном, и родительный
# падеж от мужской «Хохлов». Из-за совпадения новость про поиск тренера в «Локо»
# 25 сентября 2026 попала в канал как новость о «Зените».


@pytest.mark.parametrize(
    "title",
    [
        "«Локо» рассматривает Хохлова на замену Галактионову",
        "Сорокина вызвали в сборную России",
        "Трофимова назначили спортивным директором клуба",
    ],
)
def test_a_male_surname_in_an_oblique_case_is_not_a_zenit_player(title):
    """
    Склонение мужской фамилии не должно выглядеть женской из ростера.

    Лечится не удалением имени, а переводом в неоднозначные: такие фамилии
    засчитываются только рядом с клубным маркером. Замер на 3082 заголовках
    корпуса: ни один вердикт не изменился, то есть полнота не пострадала.
    """
    assert relevance.is_zenit_relevant(title) is False


@pytest.mark.parametrize("surname", ["хохлова", "сорокина", "трофимова", "селихова"])
def test_the_collided_surnames_are_conditioned_not_deleted(surname):
    """
    Имя не выброшено из ростера, а обусловлено клубным маркером.

    Прежняя версия этой проверки была пустой: она звала is_zenit_relevant на
    заголовках со словом «Зенит», а клубного маркера достаточно самого по себе.
    Проверено — тест оставался зелёным и с откаченной правкой, и с полностью
    опустошённым players_women.txt.

    Поэтому утверждение структурное: фамилия обязана быть В РОСТЕРЕ и В СПИСКЕ
    неоднозначных одновременно. Удали её из ростера «чтобы не мешала» — и
    женская команда исчезнет из ленты целиком, а этот тест покраснеет.
    """
    assert surname in relevance.get_player_names(), "фамилию удалили из ростера"
    assert surname in relevance.get_ambiguous_players(), "фамилия снова безусловная"
    assert surname not in relevance.get_strong_player_names()


def test_the_womens_roster_still_counts_beside_a_zenit_marker():
    """Обусловленная фамилия рядом с клубом по-прежнему проходит."""
    assert relevance.is_zenit_relevant("Хохлова забила за «Зенит»") is True
    assert relevance.is_zenit_relevant("Сорокина — о победе «Зенита» в дерби") is True


def test_every_roster_surname_of_the_colliding_shape_is_ambiguous():
    """
    Класс закрыт целиком, а не десятью экземплярами.

    Фамилия на -ова/-ева/-ина/-ына совпадает с родительным падежом мужской
    (Сорокин -> Сорокина), и такая в «сильных» ловит посторонних людей. Сегодня
    таких в ростере одиннадцать, и все переведены в неоднозначные — но ростер
    живой документ, и игрок, добавленный через полгода, вернул бы дефект молча.

    Проверено: тест, перечисляющий имена поимённо, оставался зелёным, когда из
    списка неоднозначных убирали семь из десяти.
    """
    import re

    colliding = re.compile(r"(ова|ева|ина|ына)$", re.I)
    roster = {n for n in relevance.get_player_names() if re.fullmatch(r"[а-яё\-]+", n, re.I)}
    risky = {n for n in roster if colliding.search(n)}
    assert risky, "в ростере не нашлось ни одной фамилии этой формы — проверка смотрит не туда"

    strong = relevance.get_strong_player_names()
    leaked = sorted(n for n in risky if n in strong)
    assert not leaked, (
        "фамилии совпадают с родительным падежом мужских, но засчитываются "
        f"без клубного маркера: {leaked}. Добавить в data/players_ambiguous.txt"
    )
