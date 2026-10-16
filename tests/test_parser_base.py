"""
Тесты общих помощников BaseParser.

_norm и _dedupe были скопированы по парсерам и переехали в базовый класс —
тесты фиксируют поведение, чтобы рефакторинг ничего не сдвинул.
"""

from datetime import datetime, timezone

import pytest

from app.services.parser.base import BaseParser


class _Parser(BaseParser):
    """Минимальная реализация: poll() абстрактный, но нам нужны только хелперы."""

    BASE_URL = "https://example.com"

    async def poll(self):
        return []


@pytest.fixture
def parser():
    return _Parser()


# ---------- _norm ----------


@pytest.mark.parametrize(
    "href, expected",
    [
        # Ссылка от корня сайта достраивается до абсолютной
        ("/football/123", "https://example.com/football/123"),
        # Протокол-относительная получает https
        ("//cdn.example.com/img", "https://cdn.example.com/img"),
        # Абсолютная не трогается
        ("https://other.com/a", "https://other.com/a"),
        ("http://other.com/a", "http://other.com/a"),
    ],
)
def test_norm(parser, href, expected):
    assert parser._norm(href) == expected


def test_norm_without_base_url_leaves_relative_href():
    """Парсеры без BASE_URL (RSS, API) не должны получать битые ссылки молча."""

    class _NoBase(BaseParser):
        async def poll(self):
            return []

    assert _NoBase()._norm("/a") == "/a"


# ---------- _dedupe ----------


def _item(url, title="Заголовок"):
    return (url, title, datetime.now(timezone.utc))


def test_dedupe_removes_repeated_links(parser):
    items = [
        _item("https://example.com/1"),
        _item("https://example.com/2"),
        _item("https://example.com/1"),
    ]
    assert len(parser._dedupe(items)) == 2


def test_dedupe_keeps_first_occurrence_and_order(parser):
    items = [
        _item("https://example.com/1", "первый"),
        _item("https://example.com/2", "второй"),
        _item("https://example.com/1", "дубль"),
    ]
    result = parser._dedupe(items)
    assert [i[0] for i in result] == ["https://example.com/1", "https://example.com/2"]
    assert result[0][1] == "первый"


def test_dedupe_on_empty_and_unique_input(parser):
    assert parser._dedupe([]) == []
    items = [_item("https://example.com/1"), _item("https://example.com/2")]
    assert parser._dedupe(items) == items


def test_dedupe_does_not_normalize(parser):
    """_dedupe работает по сырым ссылкам; нормализация — задача normalize_url."""
    items = [_item("https://example.com/1"), _item("https://example.com/1/")]
    assert len(parser._dedupe(items)) == 2


# ---------- дата со страницы статьи ----------
#
# Часть карточек листинга даты не несёт вовсе, и раньше им подставлялось now().
# Свежую новость это почти не искажало, а вот живую таблицу трансферов,
# опубликованную два месяца назад, делало сегодняшней новостью.
#
# Контракт: парсер, который не умеет доставать дату, возвращает None из
# fetch_publication_date, и всё работает как раньше.

from sqlalchemy import select  # noqa: E402

from app.core.database import NewsItem  # noqa: E402

HOUR = 3600


class _Enriching(BaseParser):
    """Парсер, у которого часть карточек приходит без даты."""

    BASE_URL = "https://example.com"

    def __init__(self, answer=None, fail=False):
        super().__init__()
        self.answer = answer
        self.fail = fail
        self.asked = []

    async def poll(self):
        return []

    async def fetch_publication_date(self, url):
        self.asked.append(url)
        if self.fail:
            raise RuntimeError("сеть недоступна")
        return self.answer


def test_a_parser_without_enrichment_answers_none():
    """
    Контракт по умолчанию: не умеешь — молчи.

    Пять парсеров из шести дату отдают в листинге, и требовать от них
    реализации значило бы менять их все ради одного.
    """
    import asyncio

    class _Plain(BaseParser):
        async def poll(self):
            return []

    assert asyncio.run(_Plain().fetch_publication_date("https://a.test/x")) is None


def test_an_unknown_date_is_fetched_from_the_article(run_with_db):
    """Дата, которой нет в листинге, берётся со страницы статьи."""
    from datetime import datetime, timedelta, timezone

    real = datetime.now(timezone.utc) - timedelta(hours=3)
    parser = _Enriching(answer=real)

    async def scenario(maker):
        await parser.save_items(
            "Sovsport", [("https://a.test/n1", "«Зенит» объявил о переходе игрока", None)]
        )
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
            return [(r.url, r.dt_pub_utc) for r in rows]

    rows = run_with_db(scenario)
    assert len(rows) == 1, f"новость не сохранилась: {rows}"
    assert abs(rows[0][1] - real.timestamp()) < 2, (
        "сохранено не то время, что отдала страница статьи"
    )
    assert parser.asked == ["https://a.test/n1"], f"запрошено не то: {parser.asked}"


def test_an_article_older_than_the_window_is_dropped(run_with_db):
    """
    Настоящая дата может оказаться старой — и тогда новость не новость.

    Ради этого всё и делается: живая таблица трансферов, опубликованная два
    месяца назад, лежит в листинге без даты и с фолбэком now() въезжала в
    ленту как сегодняшняя новость.
    """
    from datetime import datetime, timedelta, timezone

    old = datetime.now(timezone.utc) - timedelta(days=60)
    parser = _Enriching(answer=old)

    async def scenario(maker):
        await parser.save_items(
            "Sovsport", [("https://a.test/old", "«Зенит»: таблица трансферов РПЛ", None)]
        )
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().all()

    assert run_with_db(scenario) == [], "двухмесячная запись сохранена как новость"


def test_a_failed_fetch_does_not_lose_the_news(run_with_db):
    """
    Сеть моргнула — новость всё равно сохраняется, с прежним фолбэком.

    Обогащение это удобство, а не условие работы. Уронить на нём сохранение
    значило бы менять тихую неточность в дате на тихую потерю новости.
    """
    parser = _Enriching(fail=True)

    async def scenario(maker):
        await parser.save_items(
            "Sovsport", [("https://a.test/n2", "«Зенит» объявил о переходе игрока", None)]
        )
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().all()

    assert len(run_with_db(scenario)) == 1, "сбой обогащения потерял новость"


def test_irrelevant_cards_are_not_fetched(run_with_db):
    """
    За страницей ходим только для того, что и так поедет в ленту.

    Страница статьи весит полмегабайта, а листинг отдаёт полсотни карточек
    каждую минуту. Ходить за всеми — это гигабайты в сутки ради новостей,
    которые фильтр тут же выбросит.
    """
    from datetime import datetime, timezone

    parser = _Enriching(answer=datetime.now(timezone.utc))

    async def scenario(maker):
        await parser.save_items(
            "Sovsport",
            [
                ("https://a.test/hockey", "СКА обыграл ЦСКА в матче КХЛ", None),
                ("https://a.test/zenit", "«Зенит» объявил о переходе игрока", None),
            ],
        )

    run_with_db(scenario)
    assert parser.asked == ["https://a.test/zenit"], (
        f"ходили за страницей нерелевантной карточки: {parser.asked}"
    )


def test_a_known_date_is_never_fetched(run_with_db):
    """Карточка с датой в листинге лишнего запроса не порождает."""
    from datetime import datetime, timezone

    parser = _Enriching(answer=datetime.now(timezone.utc))

    async def scenario(maker):
        await parser.save_items(
            "Sovsport",
            [
                (
                    "https://a.test/dated",
                    "«Зенит» объявил о переходе игрока",
                    datetime.now(timezone.utc),
                )
            ],
        )

    run_with_db(scenario)
    assert parser.asked == [], f"лишний запрос за уже известной датой: {parser.asked}"


def test_the_number_of_fetches_per_batch_is_capped(run_with_db):
    """
    Предел на пачку: поломка сайта не должна превращаться в ливень запросов.

    Если разметка листинга изменится и даты пропадут у ВСЕХ карточек, без
    предела мы бы раз в минуту тянули полсотни страниц по полмегабайта — то
    есть сами бы и устроили себе блокировку.
    """
    from datetime import datetime, timezone

    parser = _Enriching(answer=datetime.now(timezone.utc))
    items = [
        (f"https://a.test/n{i}", f"«Зенит» объявил о переходе игрока номер {i}", None)
        for i in range(BaseParser.MAX_DATE_FETCHES_PER_BATCH + 4)
    ]

    async def scenario(maker):
        await parser.save_items("Sovsport", items)

    run_with_db(scenario)
    assert len(parser.asked) == BaseParser.MAX_DATE_FETCHES_PER_BATCH, (
        f"предел на пачку не соблюдён: запрошено {len(parser.asked)}"
    )


def test_a_source_failure_is_logged_and_does_not_escape_poll():
    """
    Обработчик ошибки источника не должен падать сам.

    В двух HTML-парсерах стояло `isEnabledFor(logging.DEBUG, exc_info=True)`,
    а `Logger.isEnabledFor` принимает один аргумент. Строка логирования внутри
    `except` бросала TypeError, он улетал из `poll()` целиком: вторая ссылка
    листинга не опрашивалась, `save_items` не вызывался, а в логе оставался
    трейсбек про logging вместо настоящей причины.

    Отказ выходил дважды невидимым: до счётчика пустых опросов дело не
    доходило, пульс за этот источник не ставился, а остальные пять парсеров
    продолжали его ставить — сторож молчал. Источник мог лежать сутками.

    Правильная форма всё это время стояла рядом, в `rss_base.py`. Ровно тот
    класс, про который правило «починил класс — проверь все экземпляры».
    """
    import asyncio

    import httpx
    import pytest as _pytest

    from app.services.parser.sovsport import SovsportParser
    from app.services.parser.sportsdaily import SportsdailyParser

    async def boom(*a, **kw):
        raise httpx.ConnectTimeout("источник не отвечает")

    for cls in (SovsportParser, SportsdailyParser):
        original = httpx.AsyncClient.get
        httpx.AsyncClient.get = boom
        try:
            items = asyncio.run(cls().poll())
        except Exception as e:
            _pytest.fail(
                f"{cls.__name__}.poll() упал наружу вместо записи в лог: {type(e).__name__}: {e}"
            )
        finally:
            httpx.AsyncClient.get = original
        assert items == [], f"{cls.__name__} вернул что-то при недоступном источнике: {items}"


def test_a_date_from_the_future_is_not_trusted(run_with_db):
    """
    Дата из будущего — признак ошибки разбора, а не сенсации.

    Наивный московский timestamp, проштампованный как UTC, уезжает на три часа
    вперёд. Проверка «не слишком ли старая» такую новость пропускает — верхней
    границы у неё нет, — и новость встаёт первой в сортировке дайджеста,
    обгоняя настоящие. Отказ тихий: время в сообщении просто неправильное.

    Доверять нечему, поэтому берём прежний фолбэк.
    """
    from datetime import datetime, timedelta, timezone

    ahead = datetime.now(timezone.utc) + timedelta(hours=5)
    parser = _Enriching(answer=ahead)

    async def scenario(maker):
        # Уникальное имя источника: первая пачка источника считается холодным
        # стартом и алертов не шлёт, а двойник бота здесь не нужен.
        await parser.save_items(
            "SovsportFutureCase",
            [("https://a.test/future", "«Зенит» объявил о переходе игрока", None)],
        )
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
            return [r.dt_pub_utc for r in rows]

    stamps = run_with_db(scenario)
    assert len(stamps) == 1, "новость потеряна"
    assert stamps[0] <= datetime.now(timezone.utc).timestamp() + 60, (
        "сохранена дата из будущего — новость обгонит настоящие в дайджесте"
    )


class _Counting(BaseParser):
    """Парсер, считающий походы за датой; исход задаётся в конструкторе."""

    BASE_URL = "https://example.com"

    def __init__(self, mode="none"):
        super().__init__()
        self.mode = mode
        self.asked = []

    async def poll(self):
        return []

    async def fetch_publication_date(self, url):
        self.asked.append(url)
        if self.mode == "raise":
            raise RuntimeError("сеть недоступна")
        return None  # страница даты не отдала


@pytest.mark.parametrize(
    "mode, note",
    [
        ("none", "страница даты не отдала"),
        ("raise", "сеть недоступна"),
    ],
)
def test_the_limit_holds_when_the_lookup_yields_nothing(run_with_db, mode, note):
    """
    Предел считает ПОПЫТКИ, а не удачи.

    Мутационный аудит нашёл: тест предела использовал парсер, который дату
    ОТДАЁТ, то есть проверял единственную ветку, где мутация не видна. Если бы
    пустой ответ или исключение не тратили лимит, сценарий, ради которого
    предел и написан — «разметка изменилась, даты пропали у всех» — обходил бы
    его целиком: именно там `fetch_publication_date` возвращает None, и пачка
    из полусотни карточек тянула бы полсотни страниц каждую минуту.

    Два экземпляра одного класса, поэтому проверяются оба.
    """
    parser = _Counting(mode=mode)
    items = [
        (f"https://a.test/x{i}", f"«Зенит» объявил о переходе игрока номер {i}", None)
        for i in range(BaseParser.MAX_DATE_FETCHES_PER_BATCH + 5)
    ]

    async def scenario(maker):
        await parser.save_items(f"LimitCase{mode}", items)

    run_with_db(scenario)
    assert len(parser.asked) == BaseParser.MAX_DATE_FETCHES_PER_BATCH, (
        f"{note}: предел не соблюдён, запрошено {len(parser.asked)}"
    )


def test_a_card_already_in_the_database_is_not_fetched(run_with_db):
    """
    За страницей уже сохранённой новости ходить незачем.

    Мутационный аудит: перенос обогащения перед проверкой на дубль не краснел.
    В бою листинг каждую минуту отдаёт те же полсотни карточек, почти все уже
    в базе — и за каждой мы полезли бы на страницу статьи. Те же гигабайты в
    сутки, ради которых порядок и выстроен.
    """
    from datetime import datetime, timezone

    parser = _Enriching(answer=datetime.now(timezone.utc))
    item = ("https://a.test/known", "«Зенит» объявил о переходе игрока", None)

    async def scenario(maker):
        await parser.save_items("KnownCase", [item])  # первый раз — сохранили
        asked_after_first = len(parser.asked)
        # Память разобранных дат очищается намеренно: это состояние перезапуска
        # процесса. Иначе проверка мерила бы кэш, а не обращение к базе, — и
        # мутация «не исключать уже сохранённое» осталась бы незамеченной.
        # На бою это и есть худший случай: после деплоя кэш пуст, а весь
        # листинг лежит в базе.
        from app.services.parser import base as base_module

        base_module._resolved_dates.clear()
        await parser.save_items("KnownCase", [item])  # второй раз — уже в базе
        return asked_after_first, len(parser.asked)

    first, second = run_with_db(scenario)
    assert first == 1, f"первая встреча не породила запрос: {first}"
    assert second == 1, f"за уже сохранённой новостью сходили повторно: всего запросов {second}"
