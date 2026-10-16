"""
Тесты разбора карточек Sportsdaily — на статичной разметке, без сети.

Раньше заголовком становился весь текст ссылки, то есть склейка вида
"...что известно\n17:30 · 07.09.2026Футбол". Она уходила в дайджест и
участвовала в матчинге ключевиков. Разметка на сайте бывает двух видов,
и оба надо держать под тестом.
"""

from datetime import timezone

import pytest
from selectolax.parser import HTMLParser

from app.services.parser.sportsdaily import SportsdailyParser

# Крупная карточка с обложкой: заголовок в отдельном div, есть время публикации
CARD_WITH_DATE = """
<a class="articleCard_articleCard__XVNi3" href="/articles/transfer-golovina/">
  <img alt="Трансфер Головина из «Монако» в «Зенит»: что известно "
       class="articleCard_articleCardImageBg__bGUc_">
  <div class="articleCard_articleCardInfo_withImageBg__5cHdg">
    <div class="articleCard_articleCardTitle__n58xf">Трансфер Головина из «Монако» в «Зенит»: что известно </div>
    <div class="articleCard_articleCardInfoBottom__p2oet">
      <span>17:30 · 07.09.2026</span>
      <div class="articleTag_articleTag__IRkhv"><span>Футбол </span></div>
    </div>
  </div>
</a>
"""

# Компактная текстовая карточка: заголовок в другом div, даты нет вовсе
CARD_TEXT_ONLY = """
<a class="articleCard_articleCardTextInfoBottom__99sH7" href="/articles/gendirektor-spartaka/">
  <div class="articleCard_articleCardTextTitle__wY9sX">Бывший гендиректор «Спартака» назвал переход Головина в клуб «бедой»</div>
</a>
"""


@pytest.fixture
def parser():
    return SportsdailyParser()


def _card(html):
    return HTMLParser(html).css_first("a")


def test_title_from_card_with_cover(parser):
    """Из крупной карточки берётся заголовок без времени и рубрики."""
    title = parser._extract_title(_card(CARD_WITH_DATE))
    assert title == "Трансфер Головина из «Монако» в «Зенит»: что известно"
    assert "17:30" not in title
    assert "Футбол" not in title


def test_title_from_text_only_card(parser):
    title = parser._extract_title(_card(CARD_TEXT_ONLY))
    assert title == "Бывший гендиректор «Спартака» назвал переход Головина в клуб «бедой»"


def test_title_falls_back_to_image_alt(parser):
    """Если div с заголовком не найден, годится alt обложки."""
    html = """
    <a class="articleCard_articleCard__XVNi3" href="/articles/x/">
      <img alt="Заголовок из атрибута alt">
    </a>
    """
    assert parser._extract_title(_card(html)) == "Заголовок из атрибута alt"


def test_title_last_resort_strips_date_tail(parser):
    """Совсем без разметки — режем хвост с датой и рубрикой из текста ссылки."""
    html = """
    <a class="articleCard_articleCard__XVNi3" href="/articles/x/">
      Заголовок новости про «Зенит»12:05 · 09.09.2026Футбол
    </a>
    """
    assert parser._extract_title(_card(html)) == "Заголовок новости про «Зенит»"


# ---------- разбор даты ----------
#
# Сам разбор строки живёт в app/services/parser/dates.py и покрыт
# tests/test_dates.py. Здесь проверяем только то, что относится к разметке:
# откуда парсер берёт узел с датой.


def test_date_is_read_from_the_card_itself(parser):
    """У крупной карточки время лежит внутри неё."""
    dt = parser._parse_published(_card(CARD_WITH_DATE))
    assert dt is not None
    assert dt.astimezone(timezone.utc).hour == 14  # 17:30 MSK = 14:30 UTC
    assert (dt.year, dt.month, dt.day) == (2026, 9, 7)


def test_date_is_read_from_the_parent_container(parser):
    """
    У компактной карточки время лежит в родительском контейнере, рядом с
    заголовком. Раньше смотрели только внутрь ссылки, и 69 карточек за цикл
    оставались без даты.
    """
    html = """
    <div class="articleCard_articleCardTextContainer__Fobdv">
      <div class="articleCard_articleCardTextInfo__0j8sy">
        <span>21:38 · 09.09.2026</span><span>Футбол</span>
      </div>
      <a class="articleCard_articleCardTextInfoBottom__99sH7" href="/articles/x/">
        <div class="articleCard_articleCardTextTitle__wY9sX">Заголовок новости про Зенит</div>
      </a>
    </div>
    """
    card = HTMLParser(html).css_first("a")
    dt = parser._parse_published(card)
    assert dt is not None
    assert (dt.year, dt.month, dt.day) == (2026, 9, 9)


def test_a_shared_container_does_not_lend_its_date_to_neighbours(parser):
    """
    css_first возвращает ПЕРВЫЙ подходящий узел поддерева. Если контейнер
    держит несколько карточек, вторая и дальше молча получали время первой —
    тихая порча данных вместо честного отсутствия даты.

    Считаем именно карточки, а не ссылки: в живой вёрстке у родителя одна
    карточка и несколько посторонних ссылок (рубрика, автор), и проверка по
    ссылкам обнулила бы даты 42 карточкам из 47.
    """
    html = """
    <div class="grid">
      <a class="articleCard_articleCard__a1" href="/articles/first/">
        <div class="articleCard_articleCardTextTitle__x">Первая новость про «Зенит»</div>
      </a>
      <div class="articleCard_articleCardTextInfo__x"><span>09:04 · 09.09.2026</span></div>
      <a class="articleCard_articleCard__a2" href="/articles/second/">
        <div class="articleCard_articleCardTextTitle__y">Вторая новость про «Спартак»</div>
      </a>
      <div class="articleCard_articleCardTextInfo__y"><span>21:40 · 09.09.2026</span></div>
    </div>
    """
    cards = HTMLParser(html).css("a[class*='articleCard_articleCard']")
    assert len(cards) == 2
    for card in cards:
        assert parser._parse_published(card) is None, (
            "дата соседа хуже, чем её отсутствие: отсутствие честно откатится "
            "на now(), а чужое время уедет в дайджест как настоящее"
        )


def test_extraneous_links_in_the_container_do_not_block_the_date(parser):
    """
    Считаем карточки, а не ссылки — и этот тест обязан различать два варианта.

    В живой вёрстке у контейнера одна карточка и несколько посторонних ссылок:
    на рубрику и на автора. Проверка «ровно одна ссылка» (она уместна у
    Sovsport, где разметка другая) обнулила бы здесь дату — по замеру живой
    страницы это 42 карточки из 47.

    Без этого теста «упрощение» обратно к подсчёту ссылок проходит незаметно:
    набор остаётся зелёным.
    """
    html = """
    <div class="articleCard_articleCardTextContainer__x">
      <a class="tag" href="/football/">Футбол</a>
      <a class="author" href="/authors/ivanov/">Иванов</a>
      <div class="articleCard_articleCardTextInfo__x"><span>21:38 · 09.09.2026</span></div>
      <a class="articleCard_articleCard__only" href="/articles/one/">
        <div class="articleCard_articleCardTextTitle__x">Единственная карточка про «Зенит»</div>
      </a>
    </div>
    """
    card = HTMLParser(html).css_first("a[class*='articleCard_articleCard']")
    dt = parser._parse_published(card)
    assert dt is not None, "посторонние ссылки не должны лишать карточку даты"
    assert (dt.year, dt.month, dt.day) == (2026, 9, 9)


def test_no_date_anywhere_returns_none(parser):
    card = HTMLParser('<div><a href="/x/">Заголовок без всякой даты</a></div>').css_first("a")
    assert parser._parse_published(card) is None
