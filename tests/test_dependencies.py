"""
Два списка зависимостей обязаны совпадать.

Почему это тест, а не договорённость. Расхождение `pyproject.toml` и
`requirements.txt` уже числилось закрытым и вернулось:
27 сентября 2026 замер показал `aiogram 3.10.0` против `3.31.0` и лишний
`aiohttp`. Никто этого не заметил, потому что собирается всё по
`requirements.txt` — а `pyproject.toml` продолжал выглядеть живым документом.

Опаснее всего именно такая пара: один файл работает, второй врёт, и врать он
начинает молча. При отладке «у меня другая версия» это стоит часов.

Тест намеренно сравнивает ТЕКСТ файлов, а не установленное окружение:
окружение покажет совпадение даже тогда, когда один из файлов давно отстал.
"""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _split(name: str) -> tuple:
    """
    `SQLAlchemy[asyncio]` -> ("sqlalchemy", "asyncio").

    Extras сравниваются наравне с версией, а не отбрасываются. `[asyncio]`
    тянет greenlet, без которого async-движок падает в `init_db()` — это
    записано в самом pyproject.toml. Прежняя версия выбрасывала скобки, и
    потеря extras в одном из файлов проходила незамеченной. Проверено.
    """
    extras = re.search(r"\[(.*?)\]", name)
    bare = re.sub(r"\[.*?\]", "", name).strip().lower()
    return bare, ",".join(sorted(e.strip() for e in extras.group(1).split(","))) if extras else ""


def _from_requirements() -> dict:
    out = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, version = line.partition("==")
        bare, extras = _split(name)
        out[bare] = (version.strip(), extras)
    return out


def _from_pyproject() -> dict:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    out = {}
    for item in data["project"]["dependencies"]:
        item = item.split("#", 1)[0].strip()
        if not item:
            continue
        name, _, version = item.partition("==")
        bare, extras = _split(name)
        out[bare] = (version.strip(), extras)
    return out


def test_both_dependency_lists_name_the_same_packages():
    """Лишний пакет в одном из файлов — это пакет, которого нет в образе."""
    req, pyp = set(_from_requirements()), set(_from_pyproject())
    assert req == pyp, (
        f"только в requirements.txt: {sorted(req - pyp)}; "
        f"только в pyproject.toml: {sorted(pyp - req)}")


def test_both_dependency_lists_pin_the_same_versions():
    """
    Версия, расходящаяся между файлами, — это два разных проекта.

    Образ собирается по requirements.txt, поэтому расхождение не ломает прод,
    а тихо превращает pyproject.toml в документ про чужой код.
    """
    req, pyp = _from_requirements(), _from_pyproject()
    mismatched = {name: (req[name], pyp[name])
                  for name in set(req) & set(pyp) if req[name] != pyp[name]}
    assert not mismatched, (
        "разошлись версия или extras (requirements.txt, pyproject.toml): "
        + repr(mismatched))


def test_every_dependency_is_pinned_exactly():
    """
    Без точной версии сборки в разные дни дают разный результат.

    Файла блокировки у нас нет, поэтому `==` — единственное, что удерживает
    прямые зависимости. Транзитивные всё равно плавают: это известная дыра.
    """
    loose = [n for n, (v, _) in _from_requirements().items() if not v]
    assert not loose, f"без точной версии: {loose}"
