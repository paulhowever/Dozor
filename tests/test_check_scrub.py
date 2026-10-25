"""
Проверка истории перед публикацией (scripts/check_scrub.py).

Смотрит каждый объект истории, а не последнее дерево: удалённая строка в
истории остаётся навсегда. Тест собирает маленький репозиторий во временном
каталоге и подкладывает в него по одной находке. Закрытый список хранится
хешами, поэтому слово для проверки механизма подаётся через DOZOR_SCRUB_EXTRA.
Остальные находки собраны из кусков — иначе их нашла бы проверка этого файла.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_scrub.py"
NOREPLY = "1+owner@users.noreply.github.com"
SECRET_WORD = "запретноеслово"
PERSONAL = "owner@" + "gmail.com"
PUBLIC_IP = "8.8." + "4.4"
MAIL = "someone@" + "mail.ru"
INVITE = "t.me/" + "+AbCdEf123"
TRAILER = "Co-" + "authored-by: Bot <b@example.com>"


def _git(repo, *args, email=NOREPLY):
    env = {
        "GIT_AUTHOR_NAME": "Owner",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Owner",
        "GIT_COMMITTER_EMAIL": email,
        "HOME": str(repo),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _repo(tmp_path, files, message="init", email=NOREPLY):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, email=email)
    return repo


def _scan(repo):
    env = {**os.environ, "DOZOR_SCRUB_EXTRA": SECRET_WORD}
    return subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=repo, env=env, capture_output=True, text=True
    )


def test_a_clean_history_passes(tmp_path):
    repo = _repo(
        tmp_path,
        {
            "app.py": "UA = 'Mozilla/5.0 Chrome/120.0.0.0'\nHOST = '203.0.113.10'\n",
            "t.py": "x = 'abuse@example.test'\nheaders = {'User-Agent': 'bot'}\n",
        },
    )
    result = _scan(repo)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "files, message, finding",
    [
        ({"a.py": "x = 1\n"}, f"fix\n\n{TRAILER}", "трейлер"),
        ({"a.py": f"# {SECRET_WORD.upper()} проверил\n"}, "init", SECRET_WORD),
        ({"a.py": "x = 1\n"}, f"fix: {SECRET_WORD}", SECRET_WORD),
        ({"a.py": f"HOST = '{PUBLIC_IP}'\n"}, "init", PUBLIC_IP),
        ({"a.py": f"MAIL = '{MAIL}'\n"}, "init", MAIL),
        ({"a.py": f"JOIN = '{INVITE}'\n"}, "init", INVITE),
        ({"data/corpus/x.jsonl": "{}\n"}, "init", "data/corpus/x.jsonl"),
    ],
)
def test_each_kind_of_trace_is_caught(tmp_path, files, message, finding):
    result = _scan(_repo(tmp_path, files, message))
    assert result.returncode == 1
    assert finding.lower() in result.stdout.lower(), result.stdout


def test_a_personal_author_email_is_caught(tmp_path):
    result = _scan(_repo(tmp_path, {"a.py": "x = 1\n"}, email=PERSONAL))
    assert result.returncode == 1
    assert PERSONAL in result.stdout


def test_a_trace_removed_later_is_still_caught(tmp_path):
    """Удалить файл последним коммитом мало: он остаётся в истории."""
    repo = _repo(tmp_path, {"a.py": f"HOST = '{PUBLIC_IP}'\n"})
    (repo / "a.py").write_text("HOST = ''\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "remove host")
    result = _scan(repo)
    assert result.returncode == 1
    assert PUBLIC_IP in result.stdout


def test_the_closed_list_holds_digests_not_words():
    """Список, выложенный словами, был бы тем самым, что проверка ищет."""
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import check_scrub
    finally:
        sys.path.pop(0)
    entries = check_scrub.DENY_WORDS | check_scrub.DENY_NAMES
    assert entries and all(len(e) == 16 and int(e, 16) >= 0 for e in entries)
