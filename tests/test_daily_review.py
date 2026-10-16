"""
Вечерний опрос: итоги дня, балл и свободный комментарий.

Проверяется то, что делает оценку пригодной для статистики: границы суток
местные, а не UTC; счётчики, к которым привязан балл, считают ровно этот день;
журнал переживает переоценку и не теряется при сбое записи.
"""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import pytz

from app.core.config import settings
from app.core.database import NewsItem
from app.services import daily_review, feedback

MSK = pytz.timezone("Europe/Moscow")


@pytest.fixture(autouse=True)
def _journal_in_tmp(tmp_path, monkeypatch):
    """Журнал и обратная связь — во временный каталог, не в рабочий data/."""
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    monkeypatch.setattr(daily_review, "REVIEW_PATH", tmp_path / "daily-review.jsonl")
    monkeypatch.setattr(settings, "TZ", "Europe/Moscow")
    # Память о недоставленных карточках живёт в модуле — иначе результат теста
    # зависит от порядка запуска.
    monkeypatch.setattr(daily_review, "_undeliverable", set())


# ---------- границы суток ----------


def test_the_day_starts_at_local_midnight():
    """
    Час ночи по Москве — это ещё «сегодня» для владельца, но уже вчерашняя дата
    по UTC. Считать по UTC значило бы подводить итог не тому дню.
    """
    moment = MSK.localize(datetime(2026, 9, 12, 1, 30)).timestamp()
    date, start, end = daily_review.day_bounds(moment)
    assert date == "2026-09-12"
    assert datetime.fromtimestamp(start, MSK).hour == 0
    assert (
        datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d %H:%M") == "2026-09-11 21:00"
    ), "начало местных суток должно приходиться на 21:00 UTC"
    assert end - start == 24 * 3600


def test_the_evening_belongs_to_the_same_day():
    moment = MSK.localize(datetime(2026, 9, 12, 22, 0)).timestamp()
    date, start, end = daily_review.day_bounds(moment)
    assert date == "2026-09-12"
    assert start <= moment < end


# ---------- счётчики ----------


def _item(url, *, detected, strict=False, pending=False, digested=False):
    return NewsItem(
        url=url,
        source="Championat",
        title="Зенит подписал контракт",
        dt_pub_utc=detected,
        dt_detect_utc=detected,
        is_strict=strict,
        alert_pending=pending,
        in_digest=digested,
    )


def test_counters_cover_only_this_day(run_with_db):
    now = time.time()
    _, start, end = daily_review.day_bounds(now)

    async def scenario(maker):
        async with maker() as session:
            session.add_all(
                [
                    _item("https://a.test/1", detected=now, strict=True, digested=True),
                    _item("https://a.test/2", detected=now, strict=True, pending=True),
                    _item("https://a.test/3", detected=now, digested=True),
                    _item("https://a.test/old", detected=start - 3600, strict=True, digested=True),
                ]
            )
            await session.commit()
        return await daily_review.counters(start, end)

    data = run_with_db(scenario)
    assert data["found"] == 3, "вчерашняя новость не должна попасть в сегодня"
    assert data["alerts"] == 1, "непогашенный долг значит, что алерт ещё не ушёл"
    assert data["digested"] == 2


def test_counters_read_feedback_by_local_day(run_with_db, tmp_path):
    """
    Нажатие в 00:30 МСК лежит во ВЧЕРАШНЕМ файле по UTC. Если считать по имени
    файла, оценки первых трёх часов суток потеряются.
    """
    day = MSK.localize(datetime(2026, 9, 12, 0, 30))
    _, start, end = daily_review.day_bounds(day.timestamp())
    stale = day - timedelta(hours=4)  # 20:30 МСК прошлых суток

    (tmp_path / "feedback-2026-09-11.jsonl").write_text(
        json.dumps(
            {
                "url": "https://a.test/1",
                "important": True,
                "labeled_at": day.astimezone(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "url": "https://a.test/2",
                "important": False,
                "labeled_at": stale.astimezone(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    async def scenario(maker):
        return await daily_review.counters(start, end)

    data = run_with_db(scenario)
    assert data["labeled"] == 1, "оценка из вчерашнего файла, но сегодняшних суток"
    assert data["labeled_important"] == 1


# ---------- карточка ----------


def test_the_card_shows_the_numbers_the_score_refers_to():
    """
    Балл без чисел нечитаем: «7» при четырёх алертах и «7» при пятнадцати —
    разные утверждения, а вспомнить день через месяц неоткуда.
    """
    text = daily_review.render(
        "2026-09-12",
        {"found": 37, "alerts": 4, "digested": 30, "labeled": 6, "labeled_important": 2},
    )
    for number in ("37", "4", "30", "6"):
        assert number in text
    assert "12.09" in text


def test_the_keyboard_offers_the_whole_scale():
    kb = daily_review.keyboard("2026-09-12")
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert [b.text for b in buttons] == [str(n) for n in range(1, 11)]
    assert len(kb.inline_keyboard) == 2, "десять кнопок в один ряд Telegram сожмёт"
    for b in buttons:
        assert len(b.callback_data.encode()) <= 64, "Telegram режет callback_data на 64 байтах"
        assert b.callback_data.startswith("day:2026-09-12:")


# ---------- журнал ----------


def test_a_score_attaches_to_its_card(tmp_path):
    daily_review.record_card("2026-09-12", 555, chat_id=-100, data={"found": 10})
    assert daily_review.record_score("2026-09-12", 8, user_id=42)

    rows = [
        json.loads(x)
        for x in (tmp_path / "daily-review.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1
    assert rows[0]["score"] == 8
    assert "scored_by" not in rows[0], "id оценивающего в журнал не пишем"
    assert rows[0]["counters"] == {"found": 10}, "оценка обязана храниться вместе с днём"


def test_a_score_without_a_card_is_refused():
    """Иначе балл повис бы в журнале без дня, к которому относится."""
    assert daily_review.record_score("2026-09-12", 8, user_id=42) is False


def test_rescoring_replaces_rather_than_appends():
    daily_review.record_card("2026-09-12", 555, chat_id=-100, data={"found": 10})
    daily_review.record_score("2026-09-12", 3, user_id=42)
    daily_review.record_score("2026-09-12", 9, user_id=42)
    rows = daily_review._load()
    assert len(rows) == 1 and rows[0]["score"] == 9


def test_a_comment_finds_its_day_by_the_message_it_answers():
    daily_review.record_card("2026-09-11", 100, chat_id=-100, data={"found": 1})
    daily_review.record_card("2026-09-12", 200, chat_id=-100, data={"found": 2})

    card = daily_review.find_by_message(200)
    assert card is not None and card["date"] == "2026-09-12"
    assert daily_review.record_comment(card["date"], "много про трансферы")

    rows = {r["date"]: r for r in daily_review._load()}
    assert rows["2026-09-12"]["comments"] == ["много про трансферы"]
    assert rows["2026-09-11"]["comments"] == []


def test_an_unknown_message_matches_no_card():
    daily_review.record_card("2026-09-12", 200, chat_id=-100, data={"found": 2})
    assert daily_review.find_by_message(999) is None


def test_a_failed_write_keeps_the_existing_journal(monkeypatch, tmp_path):
    """
    Журнал переписывается целиком. Без os.replace падение посреди записи
    оставило бы обрезанный файл вместо накопленного за месяцы.
    """
    daily_review.record_card("2026-09-11", 100, chat_id=-100, data={"found": 1})
    before = (tmp_path / "daily-review.jsonl").read_text(encoding="utf-8")

    def boom(*a, **kw):
        raise OSError("диск кончился")

    monkeypatch.setattr(daily_review.json, "dumps", boom)
    assert daily_review.record_card("2026-09-12", 200, chat_id=-100, data={"found": 2}) is False
    assert (tmp_path / "daily-review.jsonl").read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("*.tmp")), "временный файл не должен оставаться"


# ---------- отправка ----------


def test_an_empty_day_is_not_asked_about(run_with_db, monkeypatch):
    """
    В пустой день не СПРАШИВАЮТ — но и не молчат.

    Прежде «как вам новости» просто не отправлялось: если бот пролежал сутки,
    вопрос был бы шумом. Мысль верная, а вывод из неё был сделан слишком
    широкий — молчали вообще. Между тем ноль новостей за сутки это не тихий
    день, а перечень аварий, и молчание делало их неотличимыми от субботы.

    Теперь вопрос не задаётся (шкалы нет), а предупреждение уходит.
    """
    sent = []

    class _Message:
        message_id = 42
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())

    async def scenario(maker):
        return await daily_review.ask()

    run_with_db(scenario)
    assert len(sent) == 1, "владелец не узнал о пустых сутках вовсе"
    assert sent[0].get("reply_markup") is None, (
        "в пустой день всё-таки спросили оценку — это предложение оценить аварию"
    )


def test_a_busy_day_is_asked_about_and_recorded(run_with_db, monkeypatch, tmp_path):
    now = time.time()

    class _Message:
        message_id = 777

    class _Bot:
        def __init__(self):
            self.text = None

        async def send_message(self, **kwargs):
            self.text = kwargs["text"]
            return _Message()

    fake = _Bot()
    monkeypatch.setattr(daily_review, "bot", fake)

    async def scenario(maker):
        async with maker() as session:
            session.add(_item("https://a.test/1", detected=now, strict=True, digested=True))
            await session.commit()
        return await daily_review.ask()

    assert run_with_db(scenario) is True
    assert "Итоги дня" in fake.text
    rows = daily_review._load()
    assert len(rows) == 1
    assert rows[0]["message_id"] == 777
    assert rows[0]["score"] is None


def test_a_telegram_failure_leaves_no_phantom_card(run_with_db, monkeypatch):
    """
    Карточка, записанная без отправки, приняла бы чужой ответ за свой: её
    message_id принадлежал бы другому сообщению канала.
    """

    class _Bot:
        async def send_message(self, **kwargs):
            raise RuntimeError("telegram недоступен")

    monkeypatch.setattr(daily_review, "bot", _Bot())
    now = time.time()

    async def scenario(maker):
        async with maker() as session:
            session.add(_item("https://a.test/1", detected=now, strict=True))
            await session.commit()
        return await daily_review.ask()

    assert run_with_db(scenario) is False
    assert daily_review._load() == []


def test_stats_average_the_last_week():
    """
    `now` передаётся явно: окно — семь КАЛЕНДАРНЫХ дней от сегодняшнего числа,
    а даты в выборке прибиты гвоздями. Без аргумента тест покраснел бы сам
    17 сентября, когда 10-е выпадет из окна, — без единой правки кода.
    """
    for n, score in enumerate([5, 7, 9], start=10):
        daily_review.record_card(f"2026-09-{n}", n, chat_id=-100, data={"found": 1})
        daily_review.record_score(f"2026-09-{n}", score, user_id=1)
    summary = daily_review.stats(now=MSK.localize(datetime(2026, 9, 12, 23, 0)).timestamp())
    assert summary["total"] == 3
    assert summary["week_avg"] == 7.0
    assert summary["last"]["score"] == 9


def test_stats_survive_an_unanswered_day():
    daily_review.record_card("2026-09-12", 1, chat_id=-100, data={"found": 1})
    summary = daily_review.stats()
    assert summary["total"] == 0 and summary["week_avg"] is None


def test_a_second_card_for_the_same_day_replaces_the_first():
    """
    Карточку за одни сутки можно отправить дважды — например, после рестарта
    или руками. Две строки на день означали бы, что балл уедет в старую, а
    ответ на новую карточку не найдёт себе дня.
    """
    daily_review.record_card("2026-09-12", 100, chat_id=-100, data={"found": 1})
    daily_review.record_card("2026-09-12", 200, chat_id=-100, data={"found": 5})

    rows = daily_review._load()
    assert len(rows) == 1, "на сутки приходится ровно одна строка"
    assert rows[0]["message_id"] == 200
    assert rows[0]["counters"] == {"found": 5}
    assert daily_review.find_by_message(100) is None
    assert daily_review.record_score("2026-09-12", 6, user_id=1)
    assert daily_review._load()[0]["score"] == 6


def test_a_replacement_card_keeps_the_owners_answers():
    """
    Вторая карточка за те же сутки — после рестарта, второго экземпляра бота
    или ручной отправки — стирала уже поставленную оценку и комментарий молча.
    Потерять ответ владельца хуже, чем показать карточку дважды.
    """
    daily_review.record_card("2026-09-12", 100, chat_id=-100, data={"found": 1})
    daily_review.record_score("2026-09-12", 9, user_id=42)
    daily_review.record_comment("2026-09-12", "лучшее за месяц")

    daily_review.record_card("2026-09-12", 200, chat_id=-100, data={"found": 5})

    card = daily_review.find_by_date("2026-09-12")
    assert card["score"] == 9, "оценка обязана пережить замену карточки"
    assert card["comments"] == ["лучшее за месяц"]
    assert card["message_id"] == 200, "отвечать теперь надо новой карточке"
    assert card["counters"] == {"found": 5}


def test_comments_accumulate_instead_of_overwriting():
    """Комментарий объявлен ценнее балла, а хранился в одном поле."""
    daily_review.record_card("2026-09-12", 100, chat_id=-100, data={"found": 1})
    daily_review.record_comment("2026-09-12", "первая мысль")
    daily_review.record_comment("2026-09-12", "и вторая")
    assert daily_review.find_by_date("2026-09-12")["comments"] == ["первая мысль", "и вторая"]


def test_a_comment_without_a_card_is_refused():
    assert daily_review.record_comment("2026-09-12", "в никуда") is False


def test_the_week_average_counts_days_not_answers():
    """
    Среднее считалось по последним семи ОЦЕНКАМ. Если владелец отвечал раз в
    неделю, подпись «за неделю» накрывала два месяца.
    """
    for date, score in [
        ("2026-07-01", 2),
        ("2026-08-01", 2),
        ("2026-09-10", 8),
        ("2026-09-12", 10),
    ]:
        daily_review.record_card(date, 1, chat_id=-100, data={"found": 1})
        daily_review.record_score(date, score, user_id=1)

    now = MSK.localize(datetime(2026, 9, 12, 22, 0)).timestamp()
    summary = daily_review.stats(now)
    assert summary["total"] == 4
    assert summary["week_days"] == 2, "в окно попадают только 10 и 12 сентября"
    assert summary["week_avg"] == 9.0


def test_a_card_that_was_not_journalled_is_not_reported_as_sent(run_with_db, monkeypatch):
    """
    Карточка в канале без строки в журнале — это живая клавиатура, на которую
    нельзя ответить: нажатие скажет «не удалось записать», ответ уйдёт в никуда.
    """

    class _Message:
        message_id = 777
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())
    monkeypatch.setattr(daily_review, "record_card", lambda *a, **kw: False)
    now = time.time()

    async def scenario(maker):
        async with maker() as session:
            session.add(_item("https://a.test/1", detected=now, strict=True))
            await session.commit()
        return await daily_review.ask()

    assert run_with_db(scenario) is False, "провал записи не должен выглядеть успехом"


# ---------- когда карточка должна уйти ----------
#
# Крон ловит момент, а на спящем маке момента нет: 13 сентября джоба была
# должна в 22:00:00, процесс получил управление в 22:01:13, и
# misfire_grace_time в тридцать секунд её снял. Карточка не ушла ни разу за
# двое суток. Поэтому теперь не «наступило 22:00», а «за какие сутки карточки
# ещё нет».


def _at(h, m=0, day=12):
    return MSK.localize(datetime(2026, 9, day, h, m)).timestamp()


def test_nothing_is_due_before_the_hour():
    assert daily_review.due_day(_at(21, 59)) is None


def test_today_is_due_after_the_hour():
    assert daily_review.due_day(_at(22, 0)) == "2026-09-12"
    assert daily_review.due_day(_at(23, 30)) == "2026-09-12"


def test_nothing_is_due_when_the_card_already_went_out():
    daily_review.record_card("2026-09-12", 1, chat_id=-100, data={"found": 3})
    assert daily_review.due_day(_at(23, 0)) is None


def test_a_missed_evening_is_caught_the_next_morning():
    """
    Мак проспал вечер — карточка обязана уйти при первом же пробуждении, а не
    пропасть. Иначе сутки молча выпадают из журнала, и через месяц пропуск
    неотличим от «владелец не ответил».
    """
    assert daily_review.due_day(_at(9, 0, day=13)) == "2026-09-12"


def test_a_long_outage_does_not_spam_old_cards():
    """
    После долгого простоя уходит карточка за последние завершённые сутки — и
    только одна. Вываливать в канал неделю задним числом незачем: оценивать их
    некому, а лента засорится.
    """
    # Бот лежал с 12-го, проснулся утром 15-го. Кандидат ровно один — 14-е.
    assert daily_review.due_day(_at(9, 0, day=15)) == "2026-09-14"
    assert daily_review.due_day(_at(9, 0, day=15)) != "2026-09-12"


def test_a_card_too_late_to_matter_is_dropped():
    """
    Позже полутора суток итог дня уже не спросить: мнение о нём стёрлось, а
    карточка в канале только путает. Такой день молча выпадает — сознательно.
    """
    # 22:00 тринадцатого + 14 часов = полдень четырнадцатого.
    assert daily_review.due_day(_at(11, 59, day=14)) == "2026-09-13"
    assert daily_review.due_day(_at(12, 30, day=14)) is None


def test_the_late_card_carries_the_right_day(run_with_db, monkeypatch):
    """Утренняя карточка подводит итог ВЧЕРАШНИХ суток, а не начавшихся."""

    class _Message:
        message_id = 777
        chat = type("C", (), {"id": -100})()

    class _Bot:
        def __init__(self):
            self.text = None

        async def send_message(self, **kwargs):
            self.text = kwargs["text"]
            return _Message()

    fake = _Bot()
    monkeypatch.setattr(daily_review, "bot", fake)
    yesterday = _at(15, 0, day=12)

    async def scenario(maker):
        async with maker() as session:
            session.add(_item("https://a.test/1", detected=yesterday, strict=True))
            await session.commit()
        return await daily_review.ask(for_date="2026-09-12", now=_at(9, 0, day=13))

    assert run_with_db(scenario) is True
    assert "12.09" in fake.text, f"карточка должна быть за 12-е, а в тексте: {fake.text[:80]}"
    assert daily_review._load()[0]["date"] == "2026-09-12"


def test_a_card_that_could_not_be_journalled_is_not_sent_again(run_with_db, monkeypatch):
    """
    Провал записи в журнал не должен превращаться в рассылку карточек.

    `due_day` решает «слать ли» по ОТСУТСТВИЮ строки в журнале. Если карточка
    ушла в канал, а запись не удалась, строки нет — и следующая проверка через
    двадцать минут отправляет её снова. За окно опоздания в четырнадцать часов
    это сорок две карточки в канале.

    Тот же класс, что и инвариант про долг по алерту: решение о повторе нельзя
    принимать по отсутствию записи об успехе, если сама попытка нигде не
    отмечена.
    """
    sent = []

    class _Message:
        message_id = 777
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())
    monkeypatch.setattr(daily_review, "record_card", lambda *a, **kw: False)

    evening = _at(22, 30)

    async def scenario(maker):
        async with maker() as session:
            session.add(_item("https://a.test/1", detected=_at(15), strict=True))
            await session.commit()
        for tick in range(5):
            await daily_review.ask_if_due(now=evening + tick * 20 * 60)

    run_with_db(scenario)

    assert len(sent) == 1, (
        f"карточка ушла в канал {len(sent)} раз(а): провал журнала превратился в рассылку"
    )


def test_the_catch_up_card_sums_the_day_it_is_about(run_with_db, monkeypatch):
    """
    Догоняющая карточка считает счётчики ТЕХ суток, за которые подводит итог.

    Планировщик зовёт только `ask_if_due` — `ask(for_date=...)` в бою не
    вызывается никем. Шов между ними не был покрыт: мутация
    `ask(for_date=date, now=now)` → `ask(now=now)` оставляла набор зелёным,
    и утренняя карточка подводила бы итог трём часам начавшейся ночи вместо
    прошедшего дня. Предыдущий тест проверяет `ask` напрямую и этого не видит.
    """

    class _Message:
        message_id = 777
        chat = type("C", (), {"id": -100})()

    class _Bot:
        def __init__(self):
            self.text = None

        async def send_message(self, **kwargs):
            self.text = kwargs["text"]
            return _Message()

    fake = _Bot()
    monkeypatch.setattr(daily_review, "bot", fake)

    async def scenario(maker):
        async with maker() as session:
            # Три новости во вчерашнем дне и одна в наступивших сутках.
            for n, moment in enumerate(
                (_at(11, 0, day=12), _at(15, 0, day=12), _at(19, 0, day=12), _at(2, 0, day=13))
            ):
                session.add(_item(f"https://a.test/{n}", detected=moment, strict=True))
            await session.commit()
        # Вечер 12-го проспан; первая проверка — утром 13-го.
        return await daily_review.ask_if_due(now=_at(9, 0, day=13))

    assert run_with_db(scenario) is True, "проспанный вечер должен догоняться утром"
    assert "12.09" in fake.text, f"карточка должна быть за 12-е, а в тексте: {fake.text[:80]}"

    card = daily_review._load()[0]
    assert card["date"] == "2026-09-12"
    assert card["counters"]["found"] == 3, (
        f"счётчики обязаны накрывать 12-е (три новости), а не начавшуюся ночь: {card['counters']}"
    )


# ---------- пустые сутки — это авария, а не тихий день ----------


def test_a_day_with_no_news_still_reaches_the_owner(run_with_db, monkeypatch):
    """
    При нуле найденных новостей уходит ПРЕДУПРЕЖДЕНИЕ, а не тишина.

    Карточка — единственное, что бот обязан присылать по расписанию, то есть
    единственный признак жизни между выпусками. Но при `found == 0` она не
    отправлялась вовсе, а ноль за сутки — это перечень аварий: замолчали все
    источники, база открыта только на чтение, диск полон. Здоровая суббота и
    мёртвый бот давали ровно одну картину — молчание.
    """
    sent = []

    class _Message:
        message_id = 555
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())

    async def scenario(maker):
        # Ни одной новости за сутки.
        return await daily_review.ask(for_date="2026-09-12", now=_at(23, 0))

    run_with_db(scenario)
    assert len(sent) == 1, f"при нуле новостей владелец не узнал ничего: {sent}"
    text = sent[0]["text"]
    assert "ни одной" in text.lower() or "не найдено" in text.lower(), (
        f"текст не говорит, что новостей не было: {text[:150]}"
    )


def test_the_empty_day_warning_names_the_silent_sources(run_with_db, monkeypatch):
    """
    В предупреждении названы молчащие источники.

    Счётчик пустых опросов уже ведётся и уже отличает сломанный источник от
    тихих новостей — ему не хватало только адресата. Без имён владелец узнаёт
    «что-то не так», но не узнаёт что, и идёт читать логи вместо того, чтобы
    чинить.
    """
    from app.services import scheduler as scheduler_module

    sent = []

    class _Message:
        message_id = 555
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())
    monkeypatch.setattr(
        scheduler_module,
        "_empty_polls",
        __import__("collections").defaultdict(int, {"SportsRu": 40}),
    )

    async def scenario(maker):
        return await daily_review.ask(for_date="2026-09-12", now=_at(23, 0))

    run_with_db(scenario)
    assert "SportsRu" in sent[0]["text"], f"молчащий источник не назван: {sent[0]['text'][:200]}"


def test_the_empty_day_warning_carries_no_rating_buttons(run_with_db, monkeypatch):
    """
    У предупреждения нет шкалы оценки.

    Спрашивать «как вам сегодняшние новости» в день, когда новостей не было, —
    значит просить оценить аварию по десятибалльной шкале и испортить выборку
    баллов, по которой считается недельное среднее.
    """
    sent = []

    class _Message:
        message_id = 555
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())

    async def scenario(maker):
        return await daily_review.ask(for_date="2026-09-12", now=_at(23, 0))

    run_with_db(scenario)
    assert sent[0].get("reply_markup") is None, (
        "под предупреждением о пустых сутках стоят кнопки оценки"
    )


def test_a_broken_line_in_the_journal_does_not_take_down_the_panel(tmp_path, monkeypatch):
    """
    Одна битая строка журнала не имеет права гасить админ-панель целиком.

    `stats()` зовёт `_load()`, тот зовёт `json.loads` без защиты, а панель
    зовёт `stats()` на `admin.py:105`. Любой огрызок в `daily-review.jsonl` —
    от прерванной записи, например — рушит ВСЮ панель, включая строки о
    здоровье источников. То есть инструмент разбора поломки ломается именно
    тогда, когда он нужен.

    Три соседние функции модуля уже обёрнуты try/except; эта была пропущена.
    """
    monkeypatch.setattr(daily_review, "REVIEW_PATH", tmp_path / "daily-review.jsonl")
    (tmp_path / "daily-review.jsonl").write_text(
        '{"date": "2026-10-06", "score": 8}\n{ это не json\n', encoding="utf-8"
    )

    out = daily_review.stats()
    assert isinstance(out, dict), "stats обязана вернуть сводку, а не упасть"
    assert out.get("total") == 1, f"целая строка обязана дойти до сводки, пришло: {out}"


def test_the_empty_day_warning_names_frozen_sources_too(run_with_db, monkeypatch):
    """
    Замёрзшая лента пустых опросов не даёт, и карточка пустого дня говорила
    «Источники отвечают — значит дело не в них» ровно тогда, когда дело в них:
    11 октября так лежал Sportsdaily. «Болен ли источник» — один ответ на весь
    бот, sick_sources(), как в /admin и report_sources.
    """
    from app.services import scheduler as scheduler_module
    from app.services import source_watch

    sent = []

    class _Message:
        message_id = 555
        chat = type("C", (), {"id": -100})()

    class _Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return _Message()

    monkeypatch.setattr(daily_review, "bot", _Bot())
    monkeypatch.setattr(
        scheduler_module, "_empty_polls", __import__("collections").defaultdict(int)
    )
    monkeypatch.setattr(source_watch, "alarmed", lambda: {"Sportsdaily"})

    async def scenario(maker):
        return await daily_review.ask(for_date="2026-09-12", now=_at(23, 0))

    run_with_db(scenario)
    text = sent[0]["text"]
    assert "Sportsdaily" in text, f"замёрзший источник не назван: {text[:250]}"
    assert "Источники отвечают" not in text, text[:250]
