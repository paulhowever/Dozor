"""
Слепая разметка P-39: отбор, журнал, отношения с соседними журналами.

Смысл — в app/services/survey.py. Проверяется поведение: какую новость
выдают следующей, что лежит в строке журнала и кто из загрузчиков что видит.
Ожидаемый порядок считается той же функцией `order_key`, что и в коде.
"""

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete

from app.core.database import NewsItem
from app.services import corpus, daily_review, feedback, relevance, survey

REPO = Path(__file__).resolve().parent.parent
WINDOW = survey.WINDOW_START_UTC.timestamp()
DAY = 86400


def _load_train_script():
    spec = importlib.util.spec_from_file_location(
        "train_importance", REPO / "scripts" / "train_importance.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["train_importance"] = module
    spec.loader.exec_module(module)
    return module


train_importance = _load_train_script()


def _news(url, *, level=1, title="Зенит провёл открытую тренировку", detected=None):
    when = detected if detected is not None else WINDOW + 3 * DAY
    return NewsItem(
        url=url,
        source="Championat",
        title=title,
        dt_pub_utc=when - 60,
        dt_detect_utc=when,
        importance_level=level,
    )


def _card(url, *, level=1, title="Зенит провёл открытую тренировку", news_id=1):
    when = WINDOW + 3 * DAY
    return survey.Card(
        id=news_id,
        url=url,
        title=title,
        source="Championat",
        level=level,
        dt_pub_utc=when - 60,
        dt_detect_utc=when,
    )


def _journal(directory=None):
    rows = []
    for path in sorted((directory or feedback.FEEDBACK_DIR).glob("survey-*.jsonl")):
        rows += [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return rows


def _by_key(prefix, n):
    """n ссылок в порядке выдачи — посчитанном той же функцией, что и в коде."""
    return sorted((f"https://a.test/{prefix}-{i}" for i in range(n)), key=survey.order_key)


async def _drain():
    """Разметить всё окно подряд, как владелец: следующая — запись — следующая."""
    seen = []
    while (card := await survey.next_card()) is not None:
        assert survey.record_once(card, "not_important") == "written"
        seen.append(card.url)
        assert len(seen) < 50, "очередь не убывает — одна и та же новость по кругу"
    return seen


# ---------- схема ----------


def test_the_scheme_is_frozen():
    """
    Схема, соль и окно — часть данных, а не кода.

    Поменяй любое из трёх молча — и журнал будет состоять из двух разных
    выборок, а равенство вероятностей включения, на котором держится замер,
    исчезнет без следа. Литералы сняты при реализации.
    """
    assert survey.SCHEME == "p39-v1"
    assert survey.WINDOW_START_UTC == datetime(2026, 10, 2, tzinfo=timezone.utc)
    assert survey.order_key("https://a.test/frame-pin") == 1593371511186293358
    assert survey.tag("https://a.test/frame-pin") == "25bd7ec8"


# ---------- отбор ----------


def test_order_ignores_the_rules_level(run_with_db, monkeypatch):
    """
    Порядок зависит только от ссылки.

    Уровни и время прихода расставлены вразнобой относительно ключа: отбор по
    уровню или сортировка по времени дали бы другой порядок. Затем те же
    ссылки получают другие уровни — порядок обязан остаться прежним.
    """
    urls = _by_key("order", 5)
    first = [3, 1, 4, 1, 2]
    second = [1, 4, 2, 3, 1]
    detected = [WINDOW + DAY * d for d in (5, 3, 1, 4, 2)]

    async def scenario(maker):
        orders = []
        for n, levels in enumerate((first, second)):
            monkeypatch.setattr(feedback, "FEEDBACK_DIR", feedback.FEEDBACK_DIR / f"run-{n}")
            async with maker() as session:
                await session.execute(delete(NewsItem))
                for url, level, when in zip(urls, levels, detected):
                    session.add(_news(url, level=level, detected=when))
                await session.commit()
            orders.append(await _drain())
        return orders

    by_first, by_second = run_with_db(scenario)
    assert by_first == urls, "выдача разошлась с порядком ключей"
    assert by_second == urls, "перестановка уровней изменила порядок выдачи"


def test_next_card_respects_window_and_journal(run_with_db):
    """
    E — вне окна, A — оценена вслепую, B — пропущена, C — оценена только под
    алертом, D — ничего. Ключи по возрастанию: E < A < B < C < D.

    Следующей обязана прийти C: оценка под алертом из выборки не исключает,
    иначе в страте 3–4 остались бы только новости, которые владелец почему-то
    пропустил, — отбор по поведению.
    """
    e, a, b, c, d = _by_key("window", 5)

    async def scenario(maker):
        async with maker() as session:
            session.add(_news(e, detected=WINDOW - DAY / 2))
            for url in (a, b, c, d):
                session.add(_news(url))
            await session.commit()
        assert survey.record_once(_card(a), "important") == "written"
        assert survey.record_once(_card(b), "skip") == "written"
        assert feedback.record(
            "Championat", c, "Зенит провёл открытую тренировку", True, origin="alert", level=1
        )
        card = await survey.next_card()
        return card.url if card else None

    got = run_with_db(scenario)
    names = {e: "E", a: "A", b: "B", c: "C", d: "D"}
    assert got == c, f"следующей пришла {names.get(got, got)}, а не C"


# ---------- журнал ----------


def test_one_row_per_url():
    """Повторное нажатие не пишет вторую строку и не меняет первую."""
    card = _card("https://a.test/once")
    assert survey.record_once(card, "important") == "written"
    assert survey.record_once(card, "not_important") == "duplicate"
    rows = _journal()
    assert len(rows) == 1, rows
    assert rows[0]["important"] is True, "метка обязана остаться от первого нажатия"


def test_row_format():
    """
    По строке на каждый вердикт.

    Уровень в базе 2, правила дают 1: `level` — страта из базы, `rules_level` —
    пересчёт. «Не про „Зенит“» — это «алерт не нужен», а не null. Пропуск не
    несёт ни ссылки, ни метки.
    """
    title = "Зенит провёл открытую тренировку"
    rules = relevance.calculate_importance(title)[0]
    assert rules == 1, "образец обязан расходиться с уровнем в базе"
    verdicts = ("important", "not_important", "not_zenit", "skip")
    for n, verdict in enumerate(verdicts):
        card = _card(f"https://a.test/format-{n}", level=2, title=title, news_id=n + 1)
        assert survey.record_once(card, verdict) == "written"

    rows = {r["verdict"]: r for r in _journal()}
    assert set(rows) == set(verdicts)
    detected = datetime.fromtimestamp(WINDOW + 3 * DAY, timezone.utc).isoformat()
    for row in rows.values():
        assert row["origin"] == "survey" and row["scheme"] == "p39-v1"
        assert row["level"] == 2, f"уровень обязан браться из базы: {row}"
        assert row["rules_level"] == rules
        assert row["detected_at"] == detected
        assert row["title"] == title and row["source"] == "Championat"
        assert row["labeled_at"]
        for field in ("labeled_by", "user_id", "weight"):
            assert field not in row, f"лишнее поле {field}: {row}"

    assert (rows["important"]["important"], rows["important"]["relevant"]) == (True, True)
    assert (rows["not_important"]["important"], rows["not_important"]["relevant"]) == (False, True)
    assert rows["not_zenit"]["important"] is False and rows["not_zenit"]["relevant"] is False

    skip = rows["skip"]
    assert skip["skipped_url"] == "https://a.test/format-3"
    for field in ("url", "important", "relevant"):
        assert field not in skip, f"пропуск несёт {field}: {skip}"


def test_a_skip_is_neither_a_label_nor_an_eraser(run_with_db):
    """
    «Не знаю» не создаёт метку и не стирает чужую.

    Новость U оценена «важно» под алертом, затем пропущена вслепую. Загрузчики
    со схлопыванием по url по-прежнему видят U важной, а в очередь она больше
    не возвращается.
    """
    u = "https://a.test/skipped"

    async def scenario(maker):
        async with maker() as session:
            session.add(_news(u, level=4))
            await session.commit()
        assert feedback.record(
            "Championat", u, "Зенит провёл открытую тренировку", True, origin="alert", level=4
        )
        assert survey.record_once(_card(u, level=4), "skip") == "written"
        return await survey.next_card()

    assert run_with_db(scenario) is None, "пропущенная новость вернулась в очередь"

    pattern = [str(feedback.FEEDBACK_DIR / "*.jsonl")]
    labelled = {r.get("url"): r for r in corpus.load_labelled(pattern)}
    assert labelled.get(u, {}).get("important") is True, (
        f"пропуск стёр метку под алертом: {labelled.get(u)}"
    )
    trained = {r["url"]: r for r in train_importance.load(pattern)}
    assert trained.get(u, {}).get("important") is True, (
        "обучение не видит метку, которую стёр пропуск"
    )


def test_the_blind_mark_wins_a_naive_glob():
    """
    При прогоне по `data/corpus/*.jsonl` слепая оценка побеждает и кнопочную,
    и разметку чтением: `survey-` сортируется после всех трёх семейств.
    """
    url = "https://a.test/contested"
    directory = feedback.FEEDBACK_DIR
    directory.mkdir(parents=True, exist_ok=True)

    def put(name, row):
        (directory / name).write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    base = {"source": "Championat", "url": url, "title": "Зенит провёл открытую тренировку"}
    put("feedback-2026-10-05.jsonl", {**base, "important": False, "origin": "alert"})
    put("feedback-recovered-2026-10-02.jsonl", {**base, "important": True})
    put("labeled-2026-09-12.jsonl", {**base, "important": False, "relevant": True})
    assert survey.record_once(_card(url), "important") == "written"

    rows = [r for r in corpus.load_labelled([str(directory / "*.jsonl")]) if r.get("url") == url]
    assert len(rows) == 1
    assert rows[0].get("origin") == "survey", f"победила не слепая оценка: {rows[0]}"
    assert rows[0]["important"] is True


def test_blind_marks_stay_out_of_alert_counters(run_with_db):
    """
    Слепые оценки не попадают в кнопочные счётчики.

    На «Оценено вами» в панели, «Оценено кнопками» в вечерней карточке и
    counters в daily-review.jsonl держится вывод P-44, и счётчики навсегда
    лежат в журнале вечера. Файл при этом лежит в подменённом каталоге:
    путь строится в момент вызова, а не константой при импорте.
    """
    survey.record_once(_card("https://a.test/blind-1"), "important")
    survey.record_once(_card("https://a.test/blind-2", news_id=2), "not_important")

    assert feedback.stats() == {"total": 0, "important": 0}
    assert feedback.count_between(0, 2e9)["total"] == 0

    async def scenario(maker):
        return await daily_review.counters(0, 2e9)

    assert run_with_db(scenario)["labeled"] == 0
    assert len(_journal()) == 2, "слепые оценки не легли в подменённый каталог"


def test_a_torn_tail_does_not_swallow_the_next_mark():
    """
    Огрызок без перевода строки — след оборванной записи. Новая оценка обязана
    лечь отдельной строкой, а не склеиться с ним в одну битую.
    """
    directory = feedback.FEEDBACK_DIR
    directory.mkdir(parents=True, exist_ok=True)
    # Огрызок в сегодняшнем файле — в том, куда ляжет новая оценка: в чужом
    # файле склеиваться было бы не с чем, и проверка ничего бы не проверяла.
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (directory / f"survey-{today}.jsonl").write_text(
        '{"source": "Championat", "url": "https://a.test/torn", "tit', encoding="utf-8"
    )
    card = _card("https://a.test/after-torn")

    assert survey.record_once(card, "important") == "written"
    assert card.url in survey.answered(), "новая оценка склеилась с огрызком и пропала"


def test_an_unreadable_journal_stops_issue_and_write(run_with_db, monkeypatch, tmp_path):
    """
    Журнал не читается — нет ни выдачи, ни записи.

    Пустой ответ вместо ошибки заставил бы снова выдать уже оценённое и
    записать по нему вторую строку. Каталог с именем журнала glob находит, а
    прочитать его нельзя.
    """
    directory = feedback.FEEDBACK_DIR
    (directory / "survey-2026-10-05.jsonl").mkdir(parents=True)

    async def scenario(maker):
        async with maker() as session:
            session.add(_news("https://a.test/unreadable"))
            await session.commit()
        assert survey.record_once(_card("https://a.test/unreadable"), "important") == "failed"
        with pytest.raises(OSError):
            await survey.next_card()

    run_with_db(scenario)

    occupied = tmp_path / "occupied"
    occupied.write_text("не каталог", encoding="utf-8")
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", occupied)
    assert survey.record_once(_card("https://a.test/unwritable"), "important") == "failed"


def test_a_tail_torn_inside_a_letter_does_not_lock_the_journal():
    """
    Огрызок, оборванный посреди буквы, а не между символами.

    Заголовки почти целиком из двухбайтовой кириллицы, так что обрыв записи
    (кончился диск, зависла машина, как 29 сентября) скорее всего придётся
    внутрь буквы. Строгое чтение файла целиком падало тогда на всём файле, и
    разметка вставала насовсем: каждое нажатие «не записано», /admin без
    панели — до ручной правки файла на сервере. Битой обязана считаться одна
    строка, как у огрызка по ASCII.
    """
    directory = feedback.FEEDBACK_DIR
    directory.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    whole = (
        json.dumps(
            {
                "source": "Championat",
                "url": "https://a.test/whole",
                "title": "Зенит провёл тренировку",
                "important": True,
                "verdict": "important",
                "origin": "survey",
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    torn = '{"source": "Championat", "url": "https://a.test/torn", "title": "Зенит'.encode()[:-1]
    with pytest.raises(UnicodeDecodeError):
        torn.decode("utf-8")  # предусловие: обрыв действительно внутри буквы
    (directory / f"survey-{today}.jsonl").write_bytes(whole.encode("utf-8") + torn)
    card = _card("https://a.test/after-torn-letter")

    assert survey.record_once(card, "important") == "written", "журнал заперт огрызком"
    done = survey.answered()
    assert "https://a.test/whole" in done, "целая строка до огрызка пропала"
    assert card.url in done
    assert survey.stats()["rated"] == 2


def test_stats_counts_each_verdict_and_what_the_rules_missed(monkeypatch):
    """
    Счётчики панели, и главный из них — важные ниже порога алерта.

    Это и есть ответ P-39: сколько важного правила пропускают. Важные стоят
    на уровнях 1, 2 и 4, чтобы перепутанное сравнение с порогом давало другое
    число, а не случайно то же.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", 3)
    entries = [
        ("important", 1),
        ("important", 2),
        ("important", 4),
        ("not_important", 2),
        ("not_zenit", 1),
        ("skip", 1),
    ]
    for i, (verdict, level) in enumerate(entries):
        card = _card(f"https://a.test/stats-{i}", level=level, news_id=i + 1)
        assert survey.record_once(card, verdict) == "written"

    assert survey.stats() == {
        "rated": 5,
        "important": 3,
        "important_low": 2,
        "not_zenit": 1,
        "skipped": 1,
    }
