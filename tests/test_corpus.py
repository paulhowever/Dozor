"""
Тесты сбора корпуса из боевого потока.

Ключевое требование — дедупликация. Проверка релевантности в save_items идёт
раньше проверки дубликата по URL, поэтому отклонённый заголовок переоценивается
каждый цикл опроса: без дедупликации одна новость попала бы в файл больше
тысячи раз за сутки и перекосила бы любую метрику.

Второе требование — сбор данных не должен мешать боту работать: любая ошибка
записи гасится.
"""
import json
from datetime import datetime, timezone

import pytest

from app.services import corpus


@pytest.fixture(autouse=True)
def _isolated_corpus(tmp_path, monkeypatch):
    monkeypatch.setattr(corpus, "CORPUS_DIR", str(tmp_path))
    corpus.reset()
    yield
    corpus.reset()


def _rows(tmp_path):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = tmp_path / f"auto-{day}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_records_a_headline(tmp_path):
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["source"] == "Championat"
    assert rows[0]["title"] == "Зенит подписал контракт"
    assert rows[0]["relevant"] is None, "метки проставляются руками"
    assert rows[0]["important"] is None


def test_same_url_is_written_once(tmp_path):
    """Главное свойство: опрос повторяется каждую минуту, файл расти не должен."""
    for _ in range(50):
        corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
    assert len(_rows(tmp_path)) == 1


def test_different_urls_are_all_written(tmp_path):
    for i in range(5):
        corpus.record("Championat", f"https://example.com/{i}", f"Новость {i}")
    assert len(_rows(tmp_path)) == 5


def test_known_urls_survive_a_restart(tmp_path):
    """
    После перезапуска бота состояние в памяти пустое. Файл перечитывается,
    иначе всё собранное за день запишется заново.
    """
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
    corpus.reset()  # имитируем перезапуск процесса
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
    assert len(_rows(tmp_path)) == 1


def test_rejected_headlines_are_recorded_too(tmp_path):
    """
    Смысл всей затеи: без отклонённых в выборке нет пропусков фильтра,
    и recall посчитать нечем.
    """
    corpus.record("Championat", "https://example.com/1", "Спартак обыграл ЦСКА")
    assert _rows(tmp_path)[0]["title"] == "Спартак обыграл ЦСКА"


def test_published_date_is_stored_in_utc(tmp_path):
    moment = datetime(2026, 9, 7, 14, 30, tzinfo=timezone.utc)
    corpus.record("Championat", "https://example.com/1", "Новость", moment)
    assert _rows(tmp_path)[0]["published"].startswith("2026-09-07T14:30")


def test_empty_url_or_title_is_skipped(tmp_path):
    corpus.record("Championat", "", "Есть заголовок")
    corpus.record("Championat", "https://example.com/1", "")
    assert _rows(tmp_path) == []


def test_daily_cap_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(corpus, "MAX_RECORDS_PER_DAY", 3)
    for i in range(10):
        corpus.record("Championat", f"https://example.com/{i}", f"Новость {i}")
    assert len(_rows(tmp_path)) == 3


def test_disabled_by_setting(tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "ENABLE_CORPUS_RECORDING", False)
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
    assert _rows(tmp_path) == []


def test_write_failure_does_not_raise(monkeypatch):
    """Сбор данных не должен ронять сохранение новостей."""
    monkeypatch.setattr(corpus, "CORPUS_DIR", "/proc/nonexistent-directory")
    corpus.reset()
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")


def test_unreadable_existing_file_does_not_raise(tmp_path):
    """Битый файл корпуса не должен мешать боту работать."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (tmp_path / f"auto-{day}.jsonl").write_text("{ это не json\n", encoding="utf-8")
    corpus.reset()
    corpus.record("Championat", "https://example.com/1", "Зенит подписал контракт")
