"""
Профиль — словари и тексты, которые делают движок ботом о конкретном предмете.

Движок читает профиль из настройки, а не из зашитых путей: другой предмет —
другой каталог, без правки кода. Проверяется вызовом фильтров на подставном
профиле, а не поиском путей в исходнике.
"""

import pytest

from app.core import profile
from app.core.config import settings
from app.services import relevance, rivals


def _write_profile(root, **files):
    root.mkdir(parents=True, exist_ok=True)
    for name in (
        "core.txt",
        "importance_base.txt",
        "importance_extra.txt",
        "markers_extra.txt",
        "players_men.txt",
        "players_women.txt",
        "players_ambiguous.txt",
        "other_clubs.txt",
        "blocklist.txt",
        "rpl_clubs.txt",
        "rival_facts.txt",
        "rival_noise.txt",
    ):
        (root / name).write_text(files.get(name.removesuffix(".txt"), ""), encoding="utf-8")
    (root / "profile.toml").write_text(files.get("toml", ""), encoding="utf-8")


@pytest.fixture
def other_profile(tmp_path, monkeypatch):
    """Профиль «Спартака» вместо «Зенита» — и все кэши словарей с нуля."""
    root = tmp_path / "spartak"
    _write_profile(
        root,
        core="спартак\n",
        importance_base="трансфер\n",
        rpl_clubs="зенит\n",
        rival_facts="уволил\n",
        toml='name = "Spartak Watcher"\n',
    )
    monkeypatch.setattr(settings, "PROFILE_DIR", str(root))
    relevance.reset_caches()
    rivals.reset_caches()
    profile.reset_caches()
    yield root
    relevance.reset_caches()
    rivals.reset_caches()
    profile.reset_caches()


def test_relevance_follows_the_configured_profile(other_profile):
    assert relevance.is_relevant("«Спартак» провёл тренировку")
    assert not relevance.is_relevant("«Зенит» провёл тренировку")


def test_importance_core_comes_from_the_profile(other_profile):
    """Подлежащее + ключевик даёт высший уровень — для ядра этого профиля."""
    assert relevance.calculate_importance("«Спартак»: трансфер защитника")[0] == 4


def test_rivals_follow_the_configured_profile(other_profile):
    assert rivals.is_fact("«Зенит» уволил тренера")
    assert not rivals.is_fact("«Спартак» уволил тренера"), "свой клуб — не соперник"


def test_profile_texts_are_read_from_the_profile(other_profile):
    assert profile.text("name") == "Spartak Watcher"


def test_a_profile_without_rival_files_turns_the_block_off(other_profile):
    """
    Блок соперников — часть профиля, а не движка. Профиль без его словарей
    выключает блок; FileNotFoundError ронял бы save_items, то есть сохранение
    всех новостей, а не только блок.
    """
    (other_profile / "rpl_clubs.txt").unlink()
    rivals.reset_caches()
    assert not rivals.is_fact("«Зенит» уволил тренера")


def test_the_default_profile_is_zenit():
    """Боевой бот не задаёт PROFILE и обязан остаться ботом о «Зените»."""
    assert settings.PROFILE == "zenit"
    assert profile.directory().name == "zenit"
    assert relevance.is_relevant("«Зенит» провёл тренировку")
