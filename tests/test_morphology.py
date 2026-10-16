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
    """Каждая позиция — множество нормальных форм: разбор бывает неоднозначным."""
    assert relevance.lemmatize("Зенита") == (frozenset({"зенит"}),)
    lemmas = relevance.lemmatize("В Зените рассказали")
    assert [sorted(s)[0] if len(s) == 1 else s for s in lemmas][1] == "зенит"
    assert "рассказать" in lemmas[2]


def test_lemmatize_drops_punctuation_and_digits():
    assert relevance.lemmatize("«Зенит» — 2:0!") == (frozenset({"зенит"}),)


def test_lemmatize_keeps_all_parses_for_surnames():
    """
    pymorphy3 не знает фамилий: для «Семаке» лучший разбор даёт «семаке»
    (score 0.06), верный «семак» лежит третьим. Поэтому берём все формы.
    """
    lemmas = relevance.lemmatize("Бубнов о Семаке")
    assert "семак" in lemmas[-1]
    assert relevance.is_zenit_relevant("Бубнов — о Семаке: фартовый тренер") is True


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
        "Зенит: прошло голосование болельщиков",  # «гол» внутри «голосование»
        "Зенит: контрактник армии дал интервью",  # «контракт» внутри «контрактник»
        "Зенит: дебютант шоу-бизнеса приехал",  # «дебют» внутри «дебютант»
    ],
)
def test_importance_is_not_triggered_by_word_fragments(title):
    """Обломок слова не должен делать новость важной и слать срочный алерт."""
    score, _ = relevance.calculate_importance(title)
    assert score < 3
    assert relevance.alerts_by_rules_only(title) is False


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


# ---------- границы предложений ----------


def test_multiword_phrase_does_not_span_a_sentence_break():
    """
    Регрессия: пунктуация выбрасывалась целиком, и «…была единая. Лига Европы…»
    склеивалось в ('единый', 'лига') — фразу из блоклиста. Блоклист проверяется
    первым, поэтому заголовок с прямым упоминанием «Зенит» молча отбрасывался.
    """
    title = "Зенит объявил: наша позиция была единая. Лига Европы важна для команды"
    assert relevance.is_zenit_relevant(title) is True


def test_real_multiword_blocklist_entry_still_matches():
    """Починка границ не должна ослабить сам блоклист."""
    assert relevance.is_zenit_relevant("Зенит в Единой лиге ВТБ уступил") is False


def test_lemmatize_marks_sentence_boundaries():
    lemmas = relevance.lemmatize("Первое предложение. Второе")
    assert relevance._BREAK in lemmas
    assert lemmas.index(relevance._BREAK) == 2


def test_multiword_keyword_still_matches_inside_one_sentence():
    """«газпром арена» — двусловный ключевик, он обязан работать."""
    assert relevance.is_zenit_relevant("На Газпром Арене прошёл матч") is True


# ---------- сброс кэшей ----------


def test_reset_caches_clears_derived_phrases():
    """Фразы выводятся из словарей — сброс обязан чистить и их."""
    relevance.get_blocklist()
    relevance.is_zenit_relevant("Зенит подписал контракт")
    assert relevance._phrase_sets

    relevance.reset_caches()
    assert relevance._phrase_sets == {}
    assert relevance._blocklist_cache is None


def test_reset_caches_returns_every_module_cache_to_its_start():
    """
    Полнота сброса — обходом модуля, а не по списку имён.

    Тест по списку проверяет список: добавь седьмой кэш, забудь вписать его в
    reset_caches() — и в тест тоже забудешь, оба останутся зелёными, а между
    тестами поедет чужой словарь. Здесь кэшем считается любое модульное
    состояние, начинающееся с None или пустого контейнера, а прогрев идёт
    через все публичные get_* — их тоже находит обход.

    Исключение одно и названо: _morph — анализатор pymorphy, а не словарь.
    От правки словарей он не зависит, а грузится секунду.
    """
    import types

    not_vocabulary = {"_morph"}

    def caches():
        return {
            name: value
            for name, value in vars(relevance).items()
            if name.startswith("_")
            and name not in not_vocabulary
            and not isinstance(value, (types.ModuleType, types.FunctionType, type))
            and (value is None or (isinstance(value, (dict, set, list)) and not value))
        }

    relevance.reset_caches()
    empty = set(caches())
    assert empty, "обход не нашёл ни одного кэша — сломан сам тест"

    for name, func in vars(relevance).items():
        if name.startswith("get_") and callable(func):
            func()
    for title in (
        "Зенит подписал контракт с нападающим",
        "Вендел получил травму на тренировке «Зенита»",
    ):
        relevance.is_zenit_relevant(title)
        relevance.calculate_importance(title)

    cold = empty & set(caches())
    assert not cold, f"прогрев не дошёл до {sorted(cold)} — тест их не проверяет"

    relevance.reset_caches()
    assert set(caches()) == empty, f"reset_caches() не сбросил {sorted(empty - set(caches()))}"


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


# ---------- словарная форма, недостижимая из текста ----------


def test_a_surname_is_matched_in_oblique_cases():
    """
    Фамилия из ростера обязана ловиться не только в именительном падеже.

    Найдено на размеченном корпусе: оба оставшихся пропуска релевантности —
    это «„Динамо", это вам не над Венделом смеяться!». Вендел в ростере есть,
    но словарь хранил его как «вендеть»: pymorphy3 разбирает фамилию как форму
    несуществующего глагола, а словарная сторона брала ТОЛЬКО первый разбор.

    В именительном падеже это сходилось — слово разбиралось так же и с той же
    стороны. В косвенных падежах «вендеть» среди разборов «Венделом» не
    появляется, и фамилия переставала существовать для фильтра.

    Отказ тихий вдвойне: игрок основного состава, новость про него просто не
    доходит, а в логах ничего.

    Чего эта проверка НЕ утверждает. Оба пропуска на корпусе — заголовок
    «„Динамо", это вам не над Венделом смеяться!», и он остаётся пропуском:
    фамилия теперь ловится, но рядом назван чужой клуб, и решает уже правило
    омонимии. Написать сюда его значило бы приписать правке чужую заслугу.
    """
    assert relevance.is_zenit_relevant("Тренер похвалил Венделу после матча") is True
    assert relevance.is_zenit_relevant("Венделу продлили контракт до 2029 года") is True


def test_the_dictionary_form_of_a_surname_is_reachable_from_its_inflections():
    """
    То же самое уровнем ниже: проверяем механизм, а не один заголовок.

    Словарная форма обязана встречаться среди разборов косвенных форм — иначе
    совпадение в именительном падеже держится на совпадении ошибки с обеих
    сторон, и любая другая форма слова мимо.
    """
    for word in ("венделом", "венделу"):
        assert relevance._canonical("вендел") & relevance._lemma(word), (
            f"словарная форма «Вендел» недостижима из «{word}»"
        )


def test_an_ambiguous_surname_still_needs_a_club_marker():
    """
    Обратная сторона правки: она чинит матчинг, но НЕ отменяет правило
    неоднозначных фамилий. «Мостовой» ловится в косвенных падежах — и всё
    равно не проходит без клубного маркера, потому что Александр Мостовой
    комментирует чужие матчи. Замер: 23 таких отказа на корпусе, все верные.
    """
    assert relevance.is_zenit_relevant("Мостовой назвал фаворитов «Золотого мяча»") is False
    assert relevance.is_zenit_relevant("«Зенит» продлил контракт с Мостовым") is True


def test_a_keyword_is_not_widened_by_a_wrong_parse():
    """
    Защита, ради которой словарная сторона вообще сужена до одного разбора.

    «гол» имеет низкоскоровый разбор как краткое прилагательное «голый», и
    развернуть ключевик во ВСЕ разборы значило бы считать «голым составом»
    важной новостью. Правка добавляет к словарной форме само слово, а не все
    его разборы, — и эта защита обязана уцелеть.
    """
    assert "голый" not in relevance._canonical("гол")
    assert relevance.is_zenit_relevant("Команда осталась голым составом") is False
