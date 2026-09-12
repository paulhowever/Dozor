"""
Общая настройка тестов.

Settings требует BOT_TOKEN и TELEGRAM_CHANNEL, иначе импорт любого модуля app
падает с ValidationError. Подставляем заглушки до первого импорта app.*.
Сеть и Telegram при этом не задействуются: тесты покрывают только чистую логику.
"""
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# aiogram валидирует формат токена прямо в конструкторе Bot (loader.py),
# поэтому заглушка должна выглядеть как настоящий токен: <id>:<строка>.
os.environ.setdefault("BOT_TOKEN", "123456789:AAEtRtEsTtOkEnFoRtEsTsOnLyNoTrEaL00")
os.environ.setdefault("TELEGRAM_CHANNEL", "@test_channel")
os.environ.setdefault("ADMIN_IDS", "")

sys.path.insert(0, str(REPO_ROOT))

@pytest.fixture(autouse=True)
def _run_from_repo_root(monkeypatch):
    """relevance.py читает data/*.txt по путям относительно CWD."""
    monkeypatch.chdir(REPO_ROOT)


@pytest.fixture(autouse=True)
def _reset_parser_state():
    """
    Счётчики «сколько карточек без даты» живут в классах парсеров, чтобы не
    повторять сообщение каждый цикл. Между тестами их надо обнулять, иначе
    результат зависит от порядка запуска.
    """
    from app.services.parser.sportsdaily import SportsdailyParser
    from app.services.parser.sovsport import SovsportParser

    for cls in (SportsdailyParser, SovsportParser):
        cls._last_undated = None
        if hasattr(cls, '_last_titled'):
            cls._last_titled = None
    yield
    for cls in (SportsdailyParser, SovsportParser):
        cls._last_undated = None
        if hasattr(cls, '_last_titled'):
            cls._last_titled = None


@pytest.fixture(autouse=True)
def _reset_relevance_caches():
    """Словари ключевиков кэшируются в модуле — сбрасываем между тестами."""
    from app.services import relevance

    relevance.reset_caches()
    yield
    relevance.reset_caches()
