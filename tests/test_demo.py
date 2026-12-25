"""
Демо без Telegram (scripts/demo.py).

Его запускает человек, у которого нет ни токена, ни корпуса, — поэтому и здесь
скрипт идёт отдельным процессом с пустым окружением, а не импортом внутри
набора: conftest уже подставил токен, профиль и двойники, и поломка первого
запуска была бы не видна.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "demo.py"
PROFILE = REPO / "profiles" / "demo"
DATA = PROFILE / "headlines.json"

# Любая попытка выйти в сеть роняет процесс, а не бросает исключение: сервис
# алертов исключения отправки ловит, и тест остался бы зелёным.
NO_NETWORK = """
import os, runpy, socket, sys

def refuse(*args, **kwargs):
    os.write(2, f"СЕТЬ: {args[-1:]}".encode())
    os._exit(97)

socket.socket.connect = socket.socket.connect_ex = refuse
socket.getaddrinfo = refuse
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def _run(cwd, **env):
    keep = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
    return subprocess.run(
        [sys.executable, "-c", NO_NETWORK, str(SCRIPT)],
        cwd=cwd,
        env={**keep, "PYTHONIOENCODING": "utf-8", **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=50,
    )


@pytest.fixture(scope="module")
def shown(tmp_path_factory):
    """Вывод одного чистого запуска — на все проверки содержимого."""
    result = _run(tmp_path_factory.mktemp("demo"))
    assert result.returncode == 0, result.stderr
    # Предупреждение здесь — это ненайденный словарь или упавшая отправка.
    assert result.stderr == ""
    return result.stdout


def _section(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def test_the_demo_prints_a_digest_without_token_or_network(shown):
    digest = _section(shown, "3. Дайджест", "Чего здесь нет")
    assert "📰 Дайджест" in digest
    assert "🔔 Главное" in digest
    assert "🔄 У соперников" in digest
    assert "<a href" not in shown and "<b>" not in shown, "разметка Telegram на экране не нужна"


def test_the_demo_says_the_headlines_are_invented(shown):
    assert "выдуман" in shown.splitlines()[0]


def test_the_demo_says_what_it_does_not_run(shown):
    missing = shown.split("Чего здесь нет", 1)[1]
    for what in ("источники", "Telegram", "модель"):
        assert what in missing


def test_one_story_from_several_outlets_is_one_line(shown):
    """Ради этого бот и написан; без истории для IDF склейка выключается молча."""
    digest = _section(shown, "3. Дайджест", "Чего здесь нет")
    stories = [line for line in digest.splitlines() if "сектор" in line]
    assert len(stories) == 1, stories
    assert "(также: " in stories[0]


def test_match_previews_that_share_only_a_template_stay_apart(shown):
    digest = _section(shown, "3. Дайджест", "Чего здесь нет")
    assert len([line for line in digest.splitlines() if "во сколько начало" in line]) == 2


def test_the_filter_verdicts_are_shown_for_every_headline(shown):
    """Принятое, соперники и отсеянное вместе дают весь файл — ничего не потеряно."""
    stage = _section(shown, "1. Фильтр", "2. Срочное")
    titles = [h["title"] for h in json.loads(DATA.read_text(encoding="utf-8"))["headlines"]]
    for title in titles:
        assert sum(title in line for line in stage.splitlines()) == 1, title
    for mark in ("✓", "↔", "✗"):
        assert f"  {mark} " in stage


def test_an_important_story_goes_out_as_an_alert(shown):
    alerts = _section(shown, "2. Срочное", "3. Дайджест")
    assert "СРОЧНО" in alerts


def test_the_demo_ignores_a_real_setup_and_leaves_nothing_behind(tmp_path):
    """
    В каталоге лежит боевой .env, а токен экспортирован в оболочку: демо обязано
    показать то же самое и не создать рядом ни базы, ни корпуса, ни пульса.
    """
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env_file = cwd / ".env"
    env_file.write_text("BOT_TOKEN=broken\nPROFILE=zenit\nALERT_MIN_LEVEL=5\n", encoding="utf-8")
    before = sorted(p.relative_to(REPO) for p in (REPO / "data").rglob("*"))

    result = _run(cwd, BOT_TOKEN="broken", PROFILE="zenit", ALERT_MIN_LEVEL="5")

    assert result.returncode == 0, result.stderr
    assert "СРОЧНО" in result.stdout
    assert [p.name for p in cwd.iterdir()] == [".env"]
    assert sorted(p.relative_to(REPO) for p in (REPO / "data").rglob("*")) == before


def test_the_readme_shows_what_the_demo_prints(shown):
    """Кусок вывода в README — настоящий; время меняется от запуска к запуску."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    excerpt = readme.split("```\n📰 ", 1)[1].split("```", 1)[0].splitlines()[1:]
    lines = [line for line in excerpt if line and line != "…"]
    assert len(lines) >= 4
    printed = [line.removeprefix("  │ ") for line in shown.splitlines()]
    for line in lines:
        assert line in printed, line
    count = len(json.loads(DATA.read_text(encoding="utf-8"))["headlines"])
    assert f"Демо прогоняет {count} заголовков" in readme


# ---------- данные ----------


def test_the_first_field_marks_the_data_as_invented():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    first = next(iter(data))
    assert first == "invented"
    assert "выдуман" in data[first]


def test_no_real_club_player_or_outlet_is_in_the_demo():
    """
    Чужие заголовки в репозиторий не входят, а выдумывать новости о настоящем
    клубе или игроке нельзя. Сверяется со словарями боевого профиля и с
    именами настоящих источников.
    """
    from app.core.constants import SOURCE_EMOJI_MAP
    from app.services import relevance

    data = json.loads(DATA.read_text(encoding="utf-8"))
    names = set()
    for name in ("core", "players_men", "players_women", "other_clubs", "rpl_clubs"):
        for line in (REPO / "profiles" / "zenit" / f"{name}.txt").read_text("utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                names.add(relevance._phrase(line.strip()))
    names.discard(())

    titles = data["history"] + [h["title"] for h in data["headlines"]]
    for title in titles:
        lemmas = relevance.lemmatize(title)
        assert not relevance._matches_any(lemmas, names), title
    assert not {h["source"] for h in data["headlines"]} & set(SOURCE_EMOJI_MAP)
