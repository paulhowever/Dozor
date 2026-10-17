"""
Профиль — всё, что делает движок ботом о конкретном предмете: словари
принадлежности и важности, соперники, тексты сообщений.

Движок о «Зените» не знает: «Зенит» — профиль `profiles/zenit/`, выбранный
настройкой PROFILE. Другой клуб — другой каталог рядом, без правки кода.

Пути — от корня репозитория, а не от рабочего каталога. Относительные пути от
CWD уже подводили: при запуске не из корня (launchd, cron) не находился ни
один словарь, и бот молча пропускал в канал то, что обязан был отсечь.

Профиль запечён в образ (COPY . .), а не лежит в смонтированном data/: код и
словари выкатываются и откатываются вместе, а scripts/deploy.sh сверяет
хеши обоих.
"""

import tomllib
from functools import cache
from pathlib import Path

from app.core.config import settings

ROOT = Path(__file__).resolve().parents[2]


def directory() -> Path:
    """Каталог профиля: PROFILE_DIR, если задан, иначе profiles/<PROFILE>."""
    if settings.PROFILE_DIR:
        custom = Path(settings.PROFILE_DIR)
        return custom if custom.is_absolute() else ROOT / custom
    return ROOT / "profiles" / settings.PROFILE


def path(name: str) -> str:
    """Путь к файлу профиля. Строкой — так его ждут загрузчики словарей."""
    return str(directory() / name)


@cache
def _texts(where: str) -> dict:
    with open(Path(where) / "profile.toml", "rb") as f:
        return tomllib.load(f)


def text(key: str) -> str:
    """
    Текст из profile.toml. Ключа нет — KeyError на первом же вызове: молча
    подставленная пустота ушла бы в канал заголовком выпуска.
    """
    return _texts(str(directory()))[key]


def reset_caches() -> None:
    """Для тестов, которые подменяют профиль. Как relevance.reset_caches."""
    _texts.cache_clear()
