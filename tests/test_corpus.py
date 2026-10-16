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
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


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


def test_the_corpus_keeps_what_the_filter_rejects(tmp_path, monkeypatch, run_with_db):
    """
    В корпус пишется ВСЁ увиденное, включая отклонённое фильтром. Иначе в
    выборке не будет пропусков и recall посчитать нечем — ровно то, ради чего
    сбор и заведён. Перенос записи за фильтр релевантности молча превращает
    корпус в копию базы.

    `run_with_db` здесь обязателен: `save_items` открывает сессию. Без него
    тест работал с боевой `data/zenit.db` — зелёный на маке, красный на чистом
    клоне в CI.
    """
    from datetime import datetime, timezone

    from app.services import corpus as corpus_module
    from app.services.parser import base as base_module

    monkeypatch.setattr(corpus_module, "CORPUS_DIR", str(tmp_path))
    corpus_module._rollover(datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    recorded = []
    monkeypatch.setattr(corpus_module, "record", lambda *a, **kw: recorded.append(a[2]))
    monkeypatch.setattr(base_module, "corpus", corpus_module)

    run_with_db(
        lambda maker: _Parser().save_items(
            "Championat",
            [
                (
                    "https://a.test/1",
                    "Теннисистка Соболенко вышла в четвертьфинал",
                    datetime.now(timezone.utc),
                ),
            ],
        )
    )

    assert recorded == ["Теннисистка Соболенко вышла в четвертьфинал"], (
        f"отклонённый фильтром заголовок обязан попасть в корпус — записано: {recorded}"
    )


def test_the_daily_rollover_resets_the_counter(tmp_path, monkeypatch):
    """
    Без переключения суток дневной предел в 5000 строк становится пожизненным:
    счётчик не обнуляется, и сбор корпуса молча умирает навсегда.
    """
    from datetime import datetime, timezone

    from app.services import corpus as corpus_module

    monkeypatch.setattr(corpus_module, "CORPUS_DIR", str(tmp_path))
    now = datetime.now(timezone.utc)

    # Вчерашний день, счётчик у самого предела.
    corpus_module._rollover("1999-01-01")
    corpus_module._records_today = corpus_module.MAX_RECORDS_PER_DAY
    corpus_module.record("Championat", "https://a.test/1", "Зенит провёл тренировку", now)

    today = now.strftime("%Y-%m-%d")
    assert corpus_module._current_day == today, "сутки обязаны переключиться"
    written = (tmp_path / f"auto-{today}.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(written) == 1, (
        "после смены суток запись обязана пройти: иначе дневной предел "
        "становится пожизненным и сбор молча умирает навсегда"
    )
    assert corpus_module._records_today == 1


# ---------- чтение размеченных выборок ----------


def test_one_news_item_is_one_vote(tmp_path):
    """
    Важная новость штатно получает две кнопки: под мгновенным алертом и под
    блоком «Главное» в дайджесте. Владелец жмёт обе — и в журнале появляются
    две строки на один заголовок.

    Для панели это уже схлопывается, а замер и обучение читали журнал сырым:
    на боевых данных 41 строка против 26 новостей, причём тройной вес получали
    ровно те, что попали и в алерт, и в блок. То есть выборка раздувалась в
    сторону класса, который и надо научиться отличать.
    """
    import json as _json

    from app.services import corpus as corpus_module

    path = tmp_path / "feedback-2026-09-12.jsonl"
    path.write_text(
        "\n".join(
            _json.dumps(r, ensure_ascii=False)
            for r in [
                {
                    "url": "https://a.test/1",
                    "title": "Первая",
                    "important": True,
                    "labeled_at": "2026-09-12T10:00:00+00:00",
                },
                {
                    "url": "https://a.test/1",
                    "title": "Первая",
                    "important": True,
                    "labeled_at": "2026-09-12T11:00:00+00:00",
                },
                {
                    "url": "https://a.test/2",
                    "title": "Вторая",
                    "important": False,
                    "labeled_at": "2026-09-12T10:30:00+00:00",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rows = corpus_module.load_labelled([str(path)])
    assert len(rows) == 2, f"одна новость — один голос, а получено {len(rows)}"
    assert {r["url"] for r in rows} == {"https://a.test/1", "https://a.test/2"}


def test_the_last_verdict_wins(tmp_path):
    """Владелец вправе передумать: в выборку идёт последняя оценка, не первая."""
    import json as _json

    from app.services import corpus as corpus_module

    path = tmp_path / "feedback-2026-09-12.jsonl"
    path.write_text(
        "\n".join(
            _json.dumps(r, ensure_ascii=False)
            for r in [
                {
                    "url": "https://a.test/1",
                    "title": "Новость",
                    "important": True,
                    "labeled_at": "2026-09-12T10:00:00+00:00",
                },
                {
                    "url": "https://a.test/1",
                    "title": "Новость",
                    "important": False,
                    "labeled_at": "2026-09-12T12:00:00+00:00",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rows = corpus_module.load_labelled([str(path)])
    assert len(rows) == 1
    assert rows[0]["important"] is False, "победить должна последняя оценка"


def test_rows_without_a_url_survive(tmp_path):
    """Ключ схлопывания — ссылка; у строк без неё ключ был бы общий."""
    import json as _json

    from app.services import corpus as corpus_module

    path = tmp_path / "labeled-2026-09-12.jsonl"
    path.write_text(
        "\n".join(
            _json.dumps(r, ensure_ascii=False)
            for r in [
                {"title": "Раз", "important": True},
                {"title": "Два", "important": False},
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert len(corpus_module.load_labelled([str(path)])) == 2
