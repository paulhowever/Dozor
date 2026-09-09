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
    items = [_item("https://example.com/1"), _item("https://example.com/2"),
             _item("https://example.com/1")]
    assert len(parser._dedupe(items)) == 2


def test_dedupe_keeps_first_occurrence_and_order(parser):
    items = [_item("https://example.com/1", "первый"),
             _item("https://example.com/2", "второй"),
             _item("https://example.com/1", "дубль")]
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
