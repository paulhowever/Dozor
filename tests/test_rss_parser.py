"""
Тесты общего RSS-парсера — на подготовленных записях, без сети.

Через RssParser ходят четыре источника, поэтому ошибка здесь ломает сразу все.
"""
from datetime import datetime, timezone

import logging

import pytest

from app.services.parser.rss_base import RssParser


class _Feed(RssParser):
    FEED_URLS = ["https://example.com/feed"]


def _entry(link, title, published=None):
    e = {"link": link, "title": title}
    if published:
        e["published_parsed"] = published
    return e


@pytest.fixture
def parser():
    return _Feed()


def test_entry_becomes_item_with_feed_date(parser):
    entries = [_entry("https://example.com/1", "Заголовок", (2026, 9, 7, 14, 30, 0, 0, 0, 0))]
    # Четвёртым идёт автор: половина лент его не отдаёт, и здесь он пуст.
    (link, title, dt, _author), = parser._entries_to_items(entries)
    assert link == "https://example.com/1"
    assert title == "Заголовок"
    assert dt.astimezone(timezone.utc).hour == 14
    assert (dt.year, dt.month, dt.day) == (2026, 9, 7)


def test_entries_without_link_or_title_are_skipped(parser):
    entries = [
        _entry("", "Есть заголовок, нет ссылки"),
        _entry("https://example.com/2", ""),
        _entry("https://example.com/3", "  "),
    ]
    assert parser._entries_to_items(entries) == []


def test_titles_are_stripped(parser):
    entries = [_entry("https://example.com/1", "  Заголовок с пробелами  ")]
    assert parser._entries_to_items(entries)[0][1] == "Заголовок с пробелами"


def test_section_filter_keeps_only_matching_links():
    class _Football(RssParser):
        SECTION = "/football/"

    entries = [
        _entry("https://example.com/football/1", "Футбол"),
        _entry("https://example.com/hockey/2", "Хоккей"),
        _entry("https://example.com/football/3", "Ещё футбол"),
    ]
    items = _Football()._entries_to_items(entries)
    assert [t for _, t, _, _ in items] == ["Футбол", "Ещё футбол"]


def test_no_section_filter_keeps_everything(parser):
    entries = [
        _entry("https://example.com/football/1", "Футбол"),
        _entry("https://example.com/hockey/2", "Хоккей"),
    ]
    assert len(parser._entries_to_items(entries)) == 2


def test_max_entries_caps_the_head():
    class _Small(RssParser):
        MAX_ENTRIES = 2

    entries = [_entry(f"https://example.com/{i}", f"Новость {i}") for i in range(10)]
    items = _Small()._entries_to_items(entries)
    assert len(items) == 2
    assert [t for _, t, _, _ in items] == ["Новость 0", "Новость 1"]


def test_missing_date_falls_back_to_now(parser):
    """Без даты в фиде запись всё равно сохраняется — но помечается текущим временем."""
    before = datetime.now(timezone.utc)
    (_, _, dt, _author), = parser._entries_to_items([_entry("https://example.com/1", "Без даты")])
    assert before <= dt.astimezone(timezone.utc) <= datetime.now(timezone.utc)


def test_an_empty_feed_without_a_parse_error_does_not_crash_the_handler(monkeypatch, caplog):
    """
    Пустая лента без ошибки разбора — законный случай, а не повод упасть.

    `feedparser` ставит `bozo_exception` ТОЛЬКО когда разбор споткнулся. Лента,
    которая корректно отдала ноль записей, этого атрибута не имеет, и обращение
    к нему роняло сам обработчик: 3 октября 2026 Sport24 получил
    `AttributeError: object has no attribute 'bozo_exception'` — то есть опрос
    унесла строка, написанная для сообщения о проблеме.

    Третий случай этого класса в проекте после `isEnabledFor(..., exc_info=True)`
    в двух HTML-парсерах.
    """
    import asyncio
    import feedparser
    import httpx

    from app.services.parser import rss_base

    class _Empty:
        entries = []
        bozo = False  # атрибута bozo_exception НЕТ — так ведёт себя настоящий feedparser

    monkeypatch.setattr(feedparser, "parse", lambda *a, **kw: _Empty())

    class _Resp:
        status_code = 200
        text = "<rss/>"

        def raise_for_status(self):
            return None

    async def fake_get(self, url, **kw):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    class _Parser(rss_base.RssParser):
        FEED_URLS = ["https://example.test/rss"]

    with caplog.at_level(logging.WARNING):
        items = asyncio.run(_Parser().poll())

    assert items == [], "пустая лента обязана давать пустой список, а не исключение"
    assert "example.test" in caplog.text, "о пустой ленте нигде не сказано"
    assert "AttributeError" not in caplog.text, "обработчик упал сам"
