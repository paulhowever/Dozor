"""
Общая настройка тестов.

Settings требует BOT_TOKEN и TELEGRAM_CHANNEL, иначе импорт любого модуля app
падает с ValidationError. Подставляем заглушки до первого импорта app.*.
Сеть и Telegram при этом не задействуются: тесты покрывают только чистую логику.
"""
import asyncio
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


@pytest.fixture
def run_with_db(tmp_path, monkeypatch):
    """
    Прогнать корутину на временной БД.

    Движок создаётся внутри того же цикла событий, что и тест: асинхронный
    движок привязан к циклу, и переиспользовать его между asyncio.run() нельзя.
    Модули держат собственные ссылки на async_session (импортируют его по
    имени), поэтому подменять надо в каждом, а не в app.core.database.

    Импорты app.* внутри функции намеренно: переменные окружения выше должны
    попасть в Settings раньше первого импорта, а conftest исполняется до них
    только в этой части файла.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.database import Base
    from app.services import alerts as alerts_module
    from app.services import daily_review as daily_review_module
    from app.services import digest as digest_module
    from app.services.parser import base as base_module

    db_path = tmp_path / "test.db"

    def runner(coro_factory):
        async def main():
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False)
            for module in (base_module, digest_module, alerts_module, daily_review_module):
                monkeypatch.setattr(module, "async_session", maker)
            try:
                return await coro_factory(maker)
            finally:
                await engine.dispose()

        return asyncio.run(main())

    return runner
