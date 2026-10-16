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

import asyncio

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


# ---------- заголовок и лид ----------


def test_lead_is_not_glued_to_the_title(parser):
    """
    Крупная карточка держит заголовок и лид в разных узлах, а текст всей ссылки
    склеивает их без пробела: «…о женском футболеРазговор со старшим тренером».
    Лид уезжал в дайджест как часть заголовка.
    """
    html = """
    <a href="/football/articles/intervyu/">
      <div class="content-widget-line-item_header__x">
        <span>03:00, 11 сентября</span><span>Футбол</span>
      </div>
      <div class="content-widget-line-item_truncate_three__x">
        <span>«Не считаю нужным доказывать». Интервью Елены Медведь о женском футболе</span>
      </div>
      <div class="content-widget-line-item_truncate_two__x">
        <span>Разговор со старшим тренером сборных России U-15 и U-19.</span>
      </div>
    </a>
    """
    title = dates.strip_date_prefix(parser._extract_title(_anchor(html)))
    assert title == "«Не считаю нужным доказывать». Интервью Елены Медведь о женском футболе"
    assert "Разговор со старшим тренером" not in title


def test_compact_card_falls_back_to_the_anchor_text(parser):
    """
    У компактных карточек отдельного узла заголовка нет — там текст ссылки и
    есть заголовок. Замер 12 сентября: из 91 карточки узел был у 25.
    """
    html = '<a href="/football/1/">«Зенит» нашёл замену Венделу</a>'
    assert parser._extract_title(_anchor(html)) == "«Зенит» нашёл замену Венделу"


def test_an_empty_title_node_does_not_swallow_the_card(parser):
    """Пустой узел заголовка не должен оставлять карточку без названия."""
    html = """
    <a href="/football/1/">
      <div class="content-widget-line-item_truncate_three__x"><span>  </span></div>
      «Зенит» объявил о трансфере нападающего
    </a>
    """
    assert "Зенит" in parser._extract_title(_anchor(html))


def test_a_broken_selector_is_reported(parser, caplog, monkeypatch):
    """
    Селектор завязан на имя CSS-модуля. При пересборке сайта он может перестать
    находиться, и мы молча вернёмся к склейке заголовка с лидом — узнав об этом
    не из логов, а из разбора корпуса через несколько дней.

    В этом же файле такой счётчик уже есть для дат; здесь он для заголовка.
    """
    import logging

    import app.services.parser.sovsport as mod

    html = """
    <div class="card">
      <span class="time">21:38 · 09.09.2026</span>
      <a href="/football/1/">«Зенит» объявил о трансфере нападающего клуба</a>
    </div>
    """

    class _Response:
        text = html

        def raise_for_status(self):
            pass

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return _Response()

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: _Client())
    monkeypatch.setattr(type(parser), "URLS", ["https://example.test/football/"])
    type(parser)._last_titled = None

    with caplog.at_level(logging.WARNING):
        asyncio.run(parser.poll())

    assert any("markup has probably changed" in r.message for r in caplog.records), (
        "исчезновение узла заголовка должно попадать в лог"
    )


# ---------- раздел ----------


@pytest.mark.parametrize(
    "href, ok, note",
    [
        ("https://www.sovsport.ru/football/news/zenit-nashel-zamenu", True, "новость"),
        ("https://www.sovsport.ru/football/articles/itogi-tura", True, "статья"),
        ("https://www.sovsport.ru/predictions/football/rpl", False, "раздел ставок"),
        (
            "https://www.sovsport.ru/predictions/football/rpl/zenit-lokomotiv",
            False,
            "прогноз на матч",
        ),
        ("https://www.sovsport.ru/hockey/news/ska-vyigral", False, "чужой вид спорта"),
    ],
)
def test_only_the_football_section_is_news(parser, href, ok, note):
    """
    Прогноз на ставку — не футбольная новость, даже если адрес похож.

    Проверка раздела искала подстроку «/football/», а адрес прогноза выглядит
    как /predictions/football/rpl/... — подстрока в нём есть, и карточка
    проходила. Замер на корпусе: 22 строки из раздела ставок, две прошли фильтр
    релевантности («РПЛ: Зенит – Локомотив») и уехали бы в канал как новость.
    Это не шум, а другой жанр в новостной ленте.

    Проверяется вызовом единицы, а не через poll(): poll ходит в сеть, а тест
    ходить в сеть не должен — первая версия этой проверки сходила на живой сайт
    и отличалась от настоящей только тем, что случайно краснела.
    """
    assert parser.is_news_section(href) is ok, note


# ---------- дата со страницы статьи ----------

ARTICLE_HTML = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"NewsArticle",
 "headline":"Заголовок","datePublished":"2026-09-15T17:30:00+03:00",
 "dateModified":"2026-09-15T18:00:00+03:00"}
</script>
</head><body>текст</body></html>
"""


def test_the_date_is_read_from_json_ld(parser):
    """
    Со страницы статьи дата берётся из JSON-LD.

    Это единственный источник, который проверен на живых страницах: карточки
    листинга без даты отдают её здесь, и с часовым поясом. Заводить рядом
    разбор по регулярке значило бы поверить в непроверенное.
    """
    from datetime import timezone

    got = parser.parse_published(ARTICLE_HTML)
    assert got is not None, "дата не найдена в JSON-LD"
    assert got.astimezone(timezone.utc).isoformat() == "2026-09-15T14:30:00+00:00", (
        f"разобрано не то время: {got}"
    )


def test_a_page_without_json_ld_gives_none(parser):
    """Нет даты — значит None, а не догадка: фолбэк живёт в BaseParser."""
    assert parser.parse_published("<html><body>ничего</body></html>") is None


def test_broken_json_ld_does_not_raise(parser):
    """
    Испорченный JSON на чужой странице не должен ронять опрос.

    Разметку правит не тот, кто читает: у неё нет причин оставаться валидной.
    """
    assert parser.parse_published('<script type="application/ld+json">{ломаный</script>') is None


def test_an_undated_card_reports_no_date_instead_of_now(parser):
    """
    Карточка без даты отдаёт None, а не now().

    Раньше фолбэк ставился прямо в парсере, и отличить «дата неизвестна» от
    «опубликовано только что» было уже нечем — ни здесь, ни ниже по конвейеру.
    Теперь неизвестность доезжает до save_items, и решение принимается там,
    где известно, поедет ли карточка в ленту вообще.
    """
    html = (
        '<div class="card"><a href="/football/news/x">«Зенит» объявил о переходе игрока</a></div>'
    )
    anchor = _anchor(html)
    assert parser._find_published(anchor) is None


GRAPH_HTML = """
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
  {"@type":"WebSite","name":"Советский спорт"},
  {"@type":"NewsArticle","datePublished":"2026-09-15T17:30:00+03:00"}]}
</script>
"""

FOREIGN_HTML = """
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"BreadcrumbList",
 "datePublished":"2019-01-01T00:00:00+03:00"}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"NewsArticle",
 "datePublished":"2026-09-15T17:30:00+03:00"}
</script>
"""


def test_the_date_is_found_inside_a_graph(parser):
    """
    Обёртка @graph — самая частая форма schema.org, и её надо разворачивать.

    Без этого переход Sovsport на @graph выключил бы обогащение МОЛЧА: вернулся
    бы None, сработал бы фолбэк now(), и ни строки в логе. Тихий отказ ровно
    того рода, от которого защищается остальной код.
    """
    from datetime import timezone

    got = parser.parse_published(GRAPH_HTML)
    assert got is not None, "дата внутри @graph не найдена"
    assert got.astimezone(timezone.utc).isoformat() == "2026-09-15T14:30:00+00:00"


def test_a_foreign_block_does_not_supply_the_date(parser):
    """
    Дата берётся из статьи, а не из первого попавшегося блока.

    Докстринг обещал, что «не возьмёт чужое поле из соседнего скрипта», а код
    брал datePublished из любого словаря верхнего уровня — включая
    BreadcrumbList. Обещание в докстринге — такое же обязательство, как код.
    """
    from datetime import timezone

    got = parser.parse_published(FOREIGN_HTML)
    assert got is not None
    assert got.astimezone(timezone.utc).year == 2026, f"взята дата из чужого блока: {got}"


def test_a_failed_article_page_is_not_read_as_missing_date(parser, monkeypatch):
    """
    404 или 503 на странице статьи — это сбой, а не «даты нет».

    Мутационный аудит: снять `raise_for_status()` — весь набор зелёный. В бою
    страница-заглушка или отказ разбирались бы в None, дата тихо уезжала на
    `now()`, и частично возвращался бы баг, ради которого патч и писался.
    Исключение здесь нужное: вызывающий его штатно ловит, пишет в лог и
    пробует снова следующим опросом.
    """
    import asyncio

    import httpx
    import pytest as _pytest

    class _Resp:
        status_code = 503
        text = "<html>Service Unavailable</html>"

        def raise_for_status(self):
            raise httpx.HTTPStatusError("503", request=None, response=None)

    async def fake_get(self, url, **kw):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    with _pytest.raises(httpx.HTTPStatusError):
        asyncio.run(parser.fetch_publication_date("https://www.sovsport.ru/football/news/x"))


def test_an_undated_card_leaves_poll_with_no_date(parser, monkeypatch):
    """
    Из poll() недатированная карточка выходит с None, а не со временем «сейчас».

    Мутационный аудит: вернуть в poll() фолбэк `published = now()` — зелено.
    Разбор узла даты покрыт, а СБОРКА кортежа — нет, и обогащение в base.py
    проверялось только через фальшивый парсер. Между тем именно этот фолбэк и
    был багом: двухмесячная таблица трансферов снова стала бы сегодняшней
    новостью.
    """
    import asyncio

    import httpx

    listing = """
    <div class="card">
      <span class="time">21:38 · 09.09.2026</span>
      <a href="/football/news/dated"><div class="truncate_three">«Зенит» обыграл «Спартак» в матче чемпионата</div></a>
    </div>
    <div class="card">
      <a href="/football/news/undated"><div class="truncate_three">«Зенит» продлил контракт с защитником команды</div></a>
    </div>
    """

    class _Resp:
        status_code = 200
        text = listing

        def raise_for_status(self):
            return None

    async def fake_get(self, url, **kw):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(SovsportParser, "URLS", ["https://www.sovsport.ru/football"])
    items = asyncio.run(parser.poll())
    by_url = {u: d for u, _, d in items}
    undated = [u for u, d in by_url.items() if d is None]
    assert any("undated" in u for u in undated), (
        f"карточка без даты вышла из poll() не с None: {by_url}"
    )
    assert all(d is not None for u, d in by_url.items() if "/dated" in u), (
        "датированная карточка потеряла дату"
    )


# ---------- отказ одного адреса из нескольких ----------


def test_one_dead_listing_does_not_take_the_other_down(parser, monkeypatch):
    """
    Сломался один адрес листинга — второй обязан быть опрошен.

    Проверено в бою 16 сентября: Sportsdaily убрал раздел /football/, и тот
    начал отдавать 404. До сегодняшней починки обработчика ошибки это означало
    бы TypeError, вылетающий из poll(), — второй адрес не опрашивался бы вовсе,
    и источник умер бы целиком при живом листинге /news/.

    Свойство общее для всех HTML-парсеров с несколькими адресами, поэтому
    проверяется вызовом, а не чтением списка URLS.
    """
    import asyncio

    import httpx

    good = """
    <div class="card">
      <span class="time">21:38 · 09.09.2026</span>
      <a href="/football/news/zenit-vyigral"><div class="truncate_three">«Зенит» обыграл «Спартак» в матче чемпионата</div></a>
    </div>
    """

    class _Resp:
        def __init__(self, ok):
            self.ok = ok
            self.status_code = 200 if ok else 404
            self.text = good if ok else "<html>404</html>"

        def raise_for_status(self):
            if not self.ok:
                raise httpx.HTTPStatusError("404", request=None, response=None)

    async def fake_get(self, url, **kw):
        return _Resp(ok=url.endswith("/live/"))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(
        SovsportParser, "URLS", ["https://www.sovsport.ru/dead/", "https://www.sovsport.ru/live/"]
    )
    items = asyncio.run(parser.poll())
    assert items, "мёртвый первый адрес унёс с собой живой второй"
