"""
Разбор разметки Sovsport.

До этого файла парсер не был покрыт ни одним тестом: защиту «доверяем
контейнеру, только если в нём ровно одна ссылка» можно было удалить целиком, и
весь набор оставался зелёным.

Разделение то же, что у Sportsdaily: здесь проверяем, ОТКУДА парсер берёт узлы,
а разбор самой строки даты живёт в tests/test_dates.py.

Даты в фикстурах — полным форматом «21:38 · 09.09.2026». Голое время или месяц
без года сделали бы результат зависящим от дня и часа прогона: «06 сентября»,
разобранное в августе, уедет на год назад.
"""
import pytest
from selectolax.parser import HTMLParser

from app.services.parser import dates
from app.services.parser.sovsport import SovsportParser


@pytest.fixture
def parser():
    return SovsportParser()


def _anchor(html):
    return HTMLParser(html).css_first("a")


# ---------- дата ----------

def test_date_is_read_from_the_card_container(parser):
    """Время лежит не в ссылке, а в контейнере карточки — на уровень выше."""
    html = """
    <div class="card">
      <span class="time">21:38 · 09.09.2026</span>
      <a href="/football/1/">«Зенит» нашёл замену Венделу</a>
    </div>
    """
    dt = parser._find_published(_anchor(html))
    assert dt is not None
    assert (dt.year, dt.month, dt.day) == (2026, 9, 9)


def test_a_container_with_several_links_is_not_trusted(parser):
    """
    Поднявшись до общего грида, мы взяли бы дату СОСЕДНЕЙ карточки. Чужая, но
    правдоподобная дата хуже её отсутствия: отсутствие честно откатится на
    now(), а чужая уедет в дайджест как настоящая.

    Это и есть защита, которую можно было удалить незаметно.
    """
    html = """
    <div class="grid">
      <span class="time">21:38 · 09.09.2026</span>
      <a href="/football/1/">«Зенит» нашёл замену Венделу</a>
      <a href="/football/2/">«Спартак» объявил о трансфере</a>
    </div>
    """
    assert parser._find_published(_anchor(html)) is None


def test_no_date_in_the_container_returns_none(parser):
    html = '<div class="card"><a href="/football/1/">«Зенит» нашёл замену</a></div>'
    assert parser._find_published(_anchor(html)) is None


def test_lookup_does_not_climb_past_the_card(parser):
    """
    Глубина подъёма ограничена: дата, лежащая слишком высоко, уже не наша.
    Обёрток здесь на одну больше, чем DATE_LOOKUP_DEPTH.
    """
    html = """
    <div class="section">
      <span class="time">21:38 · 09.09.2026</span>
      <div class="row"><div class="cell">
        <a href="/football/1/">«Зенит» нашёл замену Венделу</a>
      </div></div>
    </div>
    """
    assert parser._find_published(_anchor(html)) is None


# ---------- заголовок ----------

def test_glued_date_is_stripped_from_the_title():
    """
    Текст ссылки у части карточек склеен с датой и рубрикой. Такая строка
    уходила в дайджест и добавляла шум в матчинг ключевиков.

    Сам разбор проверяется в test_dates.py; здесь важно зафиксировать, что
    именно этот вид склейки Sovsport и отдаёт.
    """
    raw = "20:10, 06 сентябряФутболКарседо разгадали, «Динамо» в топ-3"
    assert dates.strip_date_prefix(raw) == "Карседо разгадали, «Динамо» в топ-3"


def test_clean_title_survives_untouched():
    title = "«Зенит» нашёл замену Венделу"
    assert dates.strip_date_prefix(title) == title
