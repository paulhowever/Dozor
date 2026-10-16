"""
Подача алерта и шкала важности.

Проверяется не «что-то отправилось», а ровно то, что читает человек в канале:
какой значок стоит, что подписано в шапке, куда ведёт ссылка, не оборван ли
заголовок посреди слова и то ли время показано.
"""

import re
from datetime import datetime, timezone

import pytest

from app.core import constants
from app.core.config import settings
from app.services import importance, relevance
from app.services.alerts import AlertService
from app.services.digest import DigestService

# Заголовки-образцы: каждый уверенно попадает в свой уровень.
LEVEL_4 = "Зенит официально подписал контракт с нападающим"
LEVEL_3 = "Латышенок получил травму и выбыл на месяц"


def test_fire_belongs_to_the_top_level_only():
    """
    🔥 — значок исключительно четвёртого уровня.

    Раньше им были помечены и 4, и 3, а порог алерта стоял на 2: огонь горел
    почти в каждом сообщении канала и перестал что-либо отличать. Значок,
    который всегда, не несёт информации.
    """
    fire = constants.importance_emoji(4)
    assert fire == "🔥"
    for level in (3, 2, 1, 0):
        assert constants.importance_emoji(level) != fire, (
            f"уровень {level} носит тот же значок, что и верхний"
        )


def test_every_level_has_its_own_marker():
    """Шкала обязана различать уровни — иначе она не шкала."""
    markers = [constants.importance_emoji(level) for level in range(5)]
    assert len(set(markers)) == 5, f"значки повторяются: {markers}"


def test_alert_header_names_the_level():
    alert = AlertService()
    assert "СРОЧНО" in alert.render("Championat", LEVEL_4, "https://a.test/1")
    text = alert.render("Championat", LEVEL_3, "https://a.test/2")
    assert "Важное" in text
    assert "СРОЧНО" not in text, "третий уровень не должен выдавать себя за срочное"


def test_the_headline_itself_is_the_link():
    """
    Отдельная строка «Читать полностью» ничего не добавляла: кликать всё равно
    было некуда больше, а строка занимала место в каждом сообщении.
    """
    text = AlertService().render("Championat", LEVEL_4, "https://a.test/1")
    assert "Читать полностью" not in text
    anchor = re.search(r"<a href='https://a\.test/1'>(.*?)</a>", text)
    assert anchor, f"заголовок не обёрнут ссылкой: {text!r}"
    assert "подписал контракт" in anchor.group(1)


def test_long_headline_is_cut_on_a_word_boundary():
    """
    Посимвольный срез давал «...полузащитника из «Крас...» — чтобы узнать
    почти сказанное, приходилось открывать ссылку.
    """
    long_title = "Зенит объявил о переходе полузащитника из " + "Красноярска " * 30
    cut = constants.clip_title(long_title, 200)
    assert len(cut) <= 201, "многоточие не должно раздувать лимит"
    body = cut.rstrip("…")
    assert long_title.startswith(body), "срез разошёлся с оригиналом"
    # Символ сразу за срезом — пробел: значит слово не разорвано.
    assert long_title[len(body)] == " ", f"слово оборвано: {cut!r}"


def test_a_headline_without_spaces_is_still_cut():
    """Вырожденный случай не должен возвращать строку длиннее лимита."""
    solid = "А" * 300
    assert len(constants.clip_title(solid, 100)) <= 101


def test_html_special_characters_are_escaped():
    """Голая амперсанд-конструкция ломает разбор HTML на стороне Telegram."""
    text = AlertService().render(
        "Championat", "Зенит & Спартак <b>договорились</b>", "https://a.test/1"
    )
    assert "&amp;" in text
    assert "&lt;b&gt;" in text


def test_alert_shows_publication_time_in_local_zone():
    """
    Время публикации, а не обнаружения: мак засыпает, и разрыв доходит до
    получаса. Показываем в часовом поясе канала, иначе цифра врёт на три часа.
    """
    published = datetime(2026, 9, 12, 5, 30, tzinfo=timezone.utc).timestamp()
    text = AlertService().render("Championat", LEVEL_4, "https://a.test/1", published)
    assert "08:30" in text, f"ожидали московское время публикации, получили: {text!r}"
    assert "05:30" not in text


def test_alert_without_a_time_says_nothing_about_it():
    """Отсутствие даты — не повод печатать полночь."""
    text = AlertService().render("Championat", LEVEL_4, "https://a.test/1")
    assert not re.search(r"\d{2}:\d{2}", text)


def test_digest_prefix_and_alert_marker_agree():
    """
    Одна новость не может быть «молнией» в дайджесте и «огнём» в алерте.
    Шкала общая именно поэтому.
    """
    digest = DigestService()

    class _Item:
        title = LEVEL_3
        url = "https://a.test/2"
        id = 1

    level, prefix = importance.score(LEVEL_3)
    line = digest._render_item(_Item(), prefix, {})
    assert line.startswith(constants.importance_emoji(level))
    assert constants.importance_emoji(level) in AlertService().render(
        "Championat", LEVEL_3, "https://a.test/2"
    )


def test_the_model_uses_the_same_marker_as_the_rule():
    """Читателю безразлично, словарь позвал новость или модель."""
    assert importance.score(LEVEL_3)[1] == constants.importance_emoji(3)


@pytest.mark.parametrize("threshold, alerts", [(2, True), (3, True), (4, False)])
def test_rule_only_alert_follows_the_configured_threshold(monkeypatch, threshold, alerts):
    """
    Порог один на весь репозиторий. Отдельная граница в relevance означала бы,
    что train_importance.py сравнивает модель не с той базой, что работает.
    """
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", threshold)
    assert relevance.calculate_importance(LEVEL_3)[0] == 3, "образец сменил уровень"
    assert relevance.alerts_by_rules_only(LEVEL_3) is alerts


def test_the_link_is_escaped_too():
    """
    Заголовок экранировали в обоих местах, а ссылку — ни в одном. Апостроф в
    пути закрывает атрибут href, голый амперсанд даёт незакрытую сущность:
    Telegram отвечает 400, отправка считается сбоем, повтор бьётся в ту же
    ошибку до истечения окна — и новость списывается как сетевая потеря.
    """
    url = "https://a.test/it's-a-deal?a=1&b=2"
    text = AlertService().render("Championat", LEVEL_4, url)
    assert "&#39;" in text and "&amp;" in text
    assert "href='https://a.test/it's" not in text, "апостроф закрыл атрибут"
    assert_entities_intact(text)


VALID_ENTITY = re.compile(r"&(amp|lt|gt|quot|#39);")


def assert_entities_intact(text):
    """Каждый амперсанд в выводе обязан открывать целую сущность."""
    for match in re.finditer("&", text):
        assert VALID_ENTITY.match(text, match.start()), (
            f"оборванная сущность: ...{text[max(0, match.start() - 20) : match.start() + 10]}..."
        )


def test_escaping_happens_after_clipping():
    """
    Обратный порядок режет уже вставленную сущность пополам: «&amp;»
    превращается в «&amp…» и ломает разбор на стороне Telegram.

    Длина подобрана так, чтобы граница обрезки пришлась ровно внутрь сущности:
    при произвольном заголовке ошибка порядка проходит незамеченной.
    """
    title = "А" * 194 + "«&»" + "Б" * 80
    text = AlertService().render("Championat", title, "https://a.test/1")
    assert "&amp;" in text
    assert_entities_intact(text)


def test_a_degenerate_headline_does_not_produce_empty_tags():
    """
    Уровень считается заново в момент отправки, а словари за этот час могли
    поменяться — досылаемый алерт может оказаться нулевого уровня. Пустой
    <b></b> и пустая ссылка в канале не нужны.
    """
    text = AlertService().render("Championat", "   ", "https://a.test/1")
    assert "<b></b>" not in text
    assert "></a>" not in text


def test_digest_escapes_the_link_as_well():
    """Тот же класс ошибки — значит, проверяются оба места."""
    digest = DigestService()

    class _Item:
        title = LEVEL_4
        url = "https://a.test/it's?a=1&b=2"
        id = 1

    line = digest._render_item(_Item(), "🔥", {})
    assert "&#39;" in line and "&amp;b=2" in line


def test_the_digest_headline_is_shorter_than_the_alert_one():
    """
    В алерте новость одна и ей отдано всё сообщение; в дайджесте их десятки, и
    строка длиной в три экранных должна оставаться списком, а не абзацем.
    """
    assert DigestService.TITLE_LIMIT < AlertService.TITLE_LIMIT
    assert DigestService.TITLE_LIMIT <= 70, "длиннее семидесяти строка снова расползается"

    long_title = (
        "Экс-судья Федотов о голе «Локо» и стыке Еремеева и Барриоса: "
        "«Борьба за владение, первый контакт с мячом, всё по правилам»"
    )

    class _Item:
        title = long_title
        url = "https://a.test/1"
        id = 1

    line = DigestService()._render_item(_Item(), "⚡️", {})
    shown = line.split(">", 1)[1].split("</a>")[0]
    assert len(shown) <= DigestService.TITLE_LIMIT + 1, f"строка не обрезана: {shown!r}"
    assert shown.endswith("…")
