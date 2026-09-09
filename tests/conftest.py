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

_CACHE_NAMES = (
    "_zenit_keywords_cache",
    "_player_names_cache",
    "_importance_keywords_cache",
    "_blocklist_cache",
    "_club_markers_cache",
    "_rival_clubs_cache",
)


@pytest.fixture(autouse=True)
def _run_from_repo_root(monkeypatch):
    """relevance.py читает data/*.txt по путям относительно CWD."""
    monkeypatch.chdir(REPO_ROOT)


@pytest.fixture(autouse=True)
def _reset_relevance_caches():
    """Кэши в relevance.py — модульные глобалы; сбрасываем между тестами."""
    from app.services import relevance

    for name in _CACHE_NAMES:
        setattr(relevance, name, None)
    yield
    for name in _CACHE_NAMES:
        setattr(relevance, name, None)
