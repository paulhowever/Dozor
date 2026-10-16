"""
Выбор файла настроек.

Боевой и тестовый экземпляры обязаны читать РАЗНЫЕ файлы: у них разные токены и
разные каталоги данных. Пока имя файла было зашито в код, тестовый бот поднялся
бы на боевом .env — с боевым токеном и боевой базой.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _settings_in_subprocess(env_file: str, cwd: Path) -> str:
    """
    Построить Settings в отдельном процессе и вернуть DATA_DIR.

    Подпроцесс, а не импорт: conftest присваивает переменные окружения, а они
    имеют приоритет над файлом — в этом же процессе проверка мерила бы conftest,
    а не выбор файла.
    """
    code = textwrap.dedent("""
        import sys
        sys.path.insert(0, %r)
        from app.core.config import Settings
        print(Settings().DATA_DIR)
    """) % str(REPO)
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={"PATH": "/usr/bin:/bin", "ENV_FILE": env_file},
    )
    assert out.returncode == 0, f"Settings не построились: {out.stderr[-600:]}"
    return out.stdout.strip()


def test_env_file_is_chosen_by_the_environment(tmp_path):
    """ENV_FILE выбирает файл настроек; без него читается .env."""
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=123456789:AAEtRtEsTtOkEnFoRtEsTsOnLyNoTrEaL00\n"
        "TELEGRAM_CHANNEL=@prod\nDATA_DIR=data\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.dev").write_text(
        "BOT_TOKEN=987654321:BBEtRtEsTtOkEnFoRtEsTsOnLyNoTrEaL11\n"
        "TELEGRAM_CHANNEL=@dev\nDATA_DIR=data-dev\n",
        encoding="utf-8",
    )

    assert _settings_in_subprocess(".env.dev", tmp_path) == "data-dev", (
        "ENV_FILE=.env.dev обязан привести к настройкам тестового экземпляра"
    )


def test_the_default_is_still_the_production_file(tmp_path):
    """
    Без ENV_FILE поведение не меняется: боевой запуск ничего не знает о правке.
    """
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=123456789:AAEtRtEsTtOkEnFoRtEsTsOnLyNoTrEaL00\n"
        "TELEGRAM_CHANNEL=@prod\nDATA_DIR=data\n",
        encoding="utf-8",
    )

    code = textwrap.dedent("""
        import sys
        sys.path.insert(0, %r)
        from app.core.config import Settings
        print(Settings().TELEGRAM_CHANNEL)
    """) % str(REPO)
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr[-600:]
    assert out.stdout.strip() == "@prod"


def test_a_dev_env_file_cannot_be_committed():
    """
    .env.dev обязан быть под gitignore.

    В списке стояли .env, .env.local и *.env — последнее ловит файлы,
    ОКАНЧИВАЮЩИЕСЯ на .env, а .env.dev оканчивается на .dev. Токен тестового
    бота мог уехать в репозиторий; в .dockerignore шаблон .env.* уже стоял, то
    есть прикрыт был только образ.
    """
    out = subprocess.run(
        ["git", "check-ignore", "-v", ".env.dev"], capture_output=True, text=True, cwd=REPO
    )
    assert out.returncode == 0, (
        ".env.dev не игнорируется git — токен тестового бота может уехать в "
        f"репозиторий. git check-ignore сказал: {out.stdout or out.stderr!r}"
    )
