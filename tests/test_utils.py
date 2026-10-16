"""
Тесты normalize_url — от него зависит дедупликация новостей в БД:
url помечен unique, и любая ошибка нормализации либо плодит дубли в канале,
либо, наоборот, склеивает разные статьи.
"""

import pytest

from app.core.utils import normalize_url


@pytest.mark.parametrize(
    "raw, expected",
    [
        # Трекинг-параметры — главный источник дублей
        (
            "https://example.com/news/123?utm_source=telegram",
            "https://example.com/news/123",
        ),
        # Якорь
        ("https://example.com/news/123#comments", "https://example.com/news/123"),
        # И то и другое разом
        (
            "https://example.com/news/123?utm_source=tg&utm_medium=post#top",
            "https://example.com/news/123",
        ),
        # Слеш на конце
        ("https://example.com/news/123/", "https://example.com/news/123"),
        # Уже нормализованный URL не меняется
        ("https://example.com/news/123", "https://example.com/news/123"),
        # Схема и хост сохраняются как есть
        ("http://example.com/a/b", "http://example.com/a/b"),
    ],
)
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


def test_normalize_url_is_idempotent():
    """Повторная нормализация не должна ничего менять."""
    url = "https://example.com/news/123/?utm_source=tg#x"
    once = normalize_url(url)
    assert normalize_url(once) == once


def test_variants_of_same_article_collapse():
    """Разные варианты одной ссылки дают один ключ дедупликации."""
    variants = [
        "https://example.com/football/match-1",
        "https://example.com/football/match-1/",
        "https://example.com/football/match-1?utm_source=rss",
        "https://example.com/football/match-1/#comments",
    ]
    assert len({normalize_url(v) for v in variants}) == 1


def test_different_articles_stay_different():
    """Нормализация не должна склеивать разные статьи."""
    a = normalize_url("https://example.com/football/match-1")
    b = normalize_url("https://example.com/football/match-2")
    assert a != b
