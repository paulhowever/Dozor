"""
Core utilities for Zenit Watcher.
"""

from urllib.parse import urlparse, urlunparse


def normalize_url(url: str) -> str:
    """
    Normalize URL by removing query parameters, fragments, and trailing slashes.
    This prevents duplicate entries when the same article has different tracking params.

    Example:
        https://example.com/news/123?utm_source=telegram#comments
        -> https://example.com/news/123
    """
    parsed = urlparse(url)

    # Rebuild URL without query and fragment
    normalized = urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path.rstrip("/"),  # Remove trailing slash
            "",  # params (rarely used)
            "",  # query - removed
            "",  # fragment - removed
        )
    )

    return normalized


def human_ago(seconds: float) -> str:
    """
    «4 мин назад», «3 дня назад» — для панели.

    Панель показывала время последнего дайджеста абсолютной меткой, и чтобы
    понять, всё ли в порядке, владельцу приходилось помнить длину окна и
    вычитать в уме. Решение «жать кнопку или подождать» из такой строки не
    следует.
    """
    # Отрицательное значение сюда попадает при скачке часов назад и отдельной
    # защиты не требует: оно и так меньше минуты.
    if seconds < 60:
        return "только что"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = minutes // 60
    if hours < 24:
        rest = minutes % 60
        return f"{hours} ч назад" if rest < 5 else f"{hours} ч {rest} мин назад"
    days = hours // 24
    word = "день" if days == 1 else ("дня" if 2 <= days <= 4 else "дней")
    return f"{days} {word} назад"
