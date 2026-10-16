"""
Правовая гигиена: честное имя, указание автора, адрес для жалоб.

Монетизация обостряет то, что сейчас терпимо. Sports.ru прямо запрещает
использование материалов в коммерческих целях; Sovsport, наоборот, отдаёт тексты
под Creative Commons Attribution — то есть коммерческое использование разрешает,
но требует ссылки И указания автора.

Ни одна из трёх правок не делает бота законным сама по себе. Каждая убирает
конкретный довод против него.
"""

from app.services.parser import base as base_module
from app.services.parser import rss_base


def test_the_bot_introduces_itself_honestly():
    """
    Мы не притворяемся браузером.

    Формально по `User-agent: *` нам разрешено всё: проверено штатным
    robotparser, все восемь адресов открыты. Но Sovsport и Sportsdaily —
    единственные два, которые мы парсим скрапингом, — поимённо запрещают в
    robots.txt `Python-urllib`, `Wget`, `httplib` и десятки других клиентов.
    Намерение владельца читается однозначно, и браузерный User-Agent
    превращает «читали открытое» в «обходили».

    Замерено перед правкой: под честным именем все шесть источников отвечают
    ровно так же, как под Chrome. Риск блокировки оказался нулевым.
    """
    ua = base_module.BaseParser.USER_AGENT
    assert "Mozilla" not in ua and "Chrome" not in ua, f"бот всё ещё притворяется браузером: {ua}"
    assert "ZenitWatcher" in ua, f"в представлении нет имени бота: {ua}"
    assert "http" in ua, f"нет ссылки, по которой источник может узнать, кто к нему ходит: {ua}"


def test_a_plain_author_name_survives():
    assert rss_base.clean_author("Иван Петров") == "Иван Петров"


def test_an_email_wrapped_author_is_unwrapped():
    """
    Sport24 отдаёт автора вместе с почтой редакции: «editor@example.com (Анна)».

    Публиковать это как есть значит показывать читателю чужой служебный адрес —
    и выглядеть так, будто мы не разобрались, что вставляем.
    """
    assert rss_base.clean_author("editor@example.com (Анна Смирнова)") == "Анна Смирнова"


def test_a_bare_email_is_not_an_author():
    """Почта без имени — это не автор, и выдавать её за него нельзя."""
    assert rss_base.clean_author("editor@example.com") == ""


def test_an_absent_author_is_empty_not_none():
    """
    Отсутствие автора — пустая строка, а не None.

    Колонка в базе не пустая по умолчанию, и None в неё не ляжет; а звать
    «если он указан» с None в шаблоне значит однажды напечатать «Автор: None».
    """
    assert rss_base.clean_author(None) == ""
    assert rss_base.clean_author("   ") == ""


def test_the_author_is_stored_with_the_news(run_with_db, monkeypatch):
    """Имя автора сохраняется вместе с новостью — иначе указывать нечего."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.core.config import settings
    from app.core.database import NewsItem

    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                (
                    "https://a.test/1",
                    "Зенит подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                    "Иван Петров",
                )
            ],
        )
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().one()

    assert run_with_db(scenario).author == "Иван Петров"


def test_news_without_an_author_still_saves(run_with_db, monkeypatch):
    """
    Источник без автора не должен ломать сохранение.

    Половина наших лент его не отдаёт вовсе, и требовать его значило бы
    потерять эти новости целиком.
    """
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.core.config import settings
    from app.core.database import NewsItem

    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                (
                    "https://a.test/2",
                    "Зенит подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                )
            ],
        )
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().one()

    assert run_with_db(scenario).author == ""


def test_the_alert_names_the_author_when_there_is_one():
    """
    Указание автора — обязательное условие и ст. 1274 ГК при цитировании, и
    лицензии CC BY у Sovsport. Ссылку бот ставил и раньше; не хватало ровно
    этого поля.
    """
    from app.services.alerts import AlertService

    text = AlertService().render(
        "Championat", "Зенит подписал контракт", "https://a.test/1", author="Иван Петров"
    )
    assert "Иван Петров" in text, f"автор не указан: {text}"


def test_the_alert_stays_clean_without_an_author():
    from app.services.alerts import AlertService

    text = AlertService().render(
        "Championat", "Зенит подписал контракт", "https://a.test/1", author=""
    )
    assert "Автор" not in text and "None" not in text, f"в алерте без автора появился мусор: {text}"


def test_the_feed_author_reaches_the_item():
    """
    Автор из ленты доходит до элемента, а не теряется по дороге.

    Championat отдаёт «Иван Петров», Sport24 — «editor@example.com (Анна)».
    Проверяем сборкой элемента, а не чтением кода: разбор ленты и чистка имени
    живут в разных местах, и связь между ними легко потерять при правке.
    """
    import time

    class _Entry(dict):
        def get(self, key, default=None):
            return dict.get(self, key, default)

    parsed = time.gmtime()
    entries = [
        _Entry(
            link="https://a.test/1",
            title="Зенит подписал контракт",
            published_parsed=parsed,
            author="Иван Петров",
        )
    ]

    class _Parser(rss_base.RssParser):
        BASE_URL = "https://a.test"
        FEED_URLS = ["https://a.test/rss"]

    out = _Parser()._entries_to_items(entries)
    assert out, "элемент не собрался вовсе"
    assert len(out[0]) == 4, f"автор не попал в элемент: {out[0]}"
    assert out[0][3] == "Иван Петров"


def test_the_bot_says_where_to_complain(run_with_db):
    """
    У бота есть адрес для жалоб правообладателей.

    Бот публикует чужие заголовки, и у издания должен быть способ попросить
    убрать материал, не идя сразу к юристу. Так это устроено у самого
    Sports.ru: abuse-адрес и рассмотрение за сутки.

    Без адреса первым сообщением будет досудебная претензия, а не письмо.
    """
    from app.bot.handlers import start as start_module

    class _Msg:
        def __init__(self):
            self.from_user = type("U", (), {"id": 1, "first_name": "Тест"})()
            self.replies = []

        async def answer(self, text, **kw):
            self.replies.append(text)

    from app.core.config import settings

    before = settings.ABUSE_CONTACT
    settings.ABUSE_CONTACT = "abuse@example.test"

    async def scenario(maker):
        msg = _Msg()
        try:
            await start_module.cmd_start(msg)
        finally:
            settings.ABUSE_CONTACT = before
        return msg

    text = run_with_db(scenario).replies[0]
    assert "@" in text, f"в приветствии нет адреса для связи: {text[:200]}"
    assert "правообладател" in text.lower() or "жалоб" in text.lower(), (
        f"не сказано, куда писать по поводу материалов: {text[:200]}"
    )
