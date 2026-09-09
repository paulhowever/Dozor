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

def test_parse_published_converts_moscow_time_to_utc(parser):
    """В разметке московское время без таймзоны; в БД уходит UTC."""
    dt = parser._parse_published("17:30 · 07.09.2026Футбол")
    assert dt is not None
    assert dt.tzinfo is not None
    assert dt.astimezone(timezone.utc).hour == 14  # 17:30 MSK = 14:30 UTC
    assert (dt.year, dt.month, dt.day) == (2026, 9, 7)


def test_parse_published_returns_none_when_absent(parser):
    """Компактные карточки даты не содержат — вызывающий код подставит now()."""
    assert parser._parse_published("") is None
    assert parser._parse_published("Футбол") is None


def test_parse_published_rejects_impossible_date(parser):
    """32 февраля не должно ронять цикл парсинга."""
    assert parser._parse_published("10:00 · 32.02.2026") is None
