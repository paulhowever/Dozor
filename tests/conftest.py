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
#
# Присваиваем, а не setdefault. Раньше был setdefault, и в оболочке с
# экспортированными BOT_TOKEN и TELEGRAM_CHANNEL — например, после `source .env`
# — тесты брали боевые значения и могли отправить сообщение в живой канал.
os.environ["BOT_TOKEN"] = "123456789:AAEtRtEsTtOkEnFoRtEsTsOnLyNoTrEaL00"
os.environ["TELEGRAM_CHANNEL"] = "@test_channel"
os.environ["ADMIN_IDS"] = ""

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


def _app_modules():
    """Уже импортированные модули приложения."""
    return [m for name, m in list(sys.modules.items())
            if name.startswith("app.") and m is not None]


@pytest.fixture
def patch_everywhere(monkeypatch):
    """
    Подменить атрибут во ВСЕХ модулях приложения, где он есть.

    Модули импортируют async_session и bot по имени и держат собственные
    ссылки, поэтому подменять надо в каждом. Раньше список писался в конфтесте
    руками — и это была протечка структуры кода в тесты: любой новый модуль,
    работающий с базой или с ботом, требовал ручной правки здесь, а забытая
    правка означала поход в боевую базу или в живой канал.
    """
    def patch(name, value):
        for module in _app_modules():
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value, raising=False)

    return patch


@pytest.fixture
def run_with_db(tmp_path, monkeypatch, patch_everywhere):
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

    db_path = tmp_path / "test.db"

    def runner(coro_factory):
        async def main():
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False)
            patch_everywhere("async_session", maker)
            try:
                return await coro_factory(maker)
            finally:
                await engine.dispose()

        return asyncio.run(main())

    return runner


class _NoNetworkBot:
    """
    Двойник бота, который громко падает вместо похода в сеть.

    Заглушки токена мало: тест, забывший подменить alert_service, дёргал
    настоящий bot.send_message и зависал на таймауте, а при боевых переменных
    окружения отправил бы сообщение в живой канал. Теперь такой тест падает
    сразу и с внятной причиной.
    """

    def __getattr__(self, name):
        async def _refuse(*args, **kwargs):
            raise AssertionError(
                f"тест пытается сходить в Telegram: bot.{name}(). Подмените bot или "
                f"сервис отправки в самом тесте.")
        return _refuse


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """
    Ни один тест не ходит в Telegram.

    Модули импортируют bot по имени и держат собственную ссылку, поэтому
    подменять надо в каждом. Тест, которому нужен свой двойник, ставит его
    своим monkeypatch поверх — последний setattr выигрывает.
    """
    __import__("app.main")  # подтягивает все модули, держащие ссылку на bot

    stub = _NoNetworkBot()
    for module in _app_modules():
        if hasattr(module, "bot"):
            monkeypatch.setattr(module, "bot", stub, raising=False)


@pytest.fixture(autouse=True)
def _no_writes_to_real_data(tmp_path, monkeypatch):
    """
    Ни один тест не пишет в боевые data/corpus и data/*.

    В корпус владельца уже утекла строка с labeled_by 999 — след теста,
    попавший в обучающую выборку, которую читает scripts/evaluate.py. Это тот
    же класс, что и поход в сеть: проверка, испортившая настоящие данные,
    портит и все замеры после неё.

    Каталоги разные у каждого теста, поэтому подмена ничего не склеивает.
    """
    from app.services import corpus, daily_review, feedback

    sandbox = tmp_path / "data-guard"
    sandbox.mkdir(exist_ok=True)
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", sandbox, raising=False)
    monkeypatch.setattr(daily_review, "REVIEW_PATH", sandbox / "daily-review.jsonl",
                        raising=False)
    monkeypatch.setattr(corpus, "CORPUS_DIR", str(sandbox), raising=False)
