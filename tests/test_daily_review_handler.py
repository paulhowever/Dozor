"""
Обработчики вечернего опроса: права, границы, чужой чат.

Весь этот файл хендлеров не импортировался ни одним тестом — удаление проверки
прав проходило незамеченным. Для кнопок под алертами такая проверка закрыта
тестом с самого начала, для кнопок под карточкой дня не была: класс ошибки был
закрыт наполовину.
"""

import asyncio

import pytest

from app.bot.handlers import daily_review as handler
from app.core.config import settings
from app.services import daily_review


@pytest.fixture(autouse=True)
def _journal_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_review, "REVIEW_PATH", tmp_path / "daily-review.jsonl")
    monkeypatch.setattr(settings, "TELEGRAM_CHANNEL", "@example_channel")


class _Msg:
    def __init__(self, chat_id=-100, username="example_channel", text="норм", reply_to=None):
        self.chat = type("C", (), {"id": chat_id, "username": username})()
        self.text = text
        self.caption = None
        self.reply_to_message = type("R", (), {"message_id": reply_to})() if reply_to else None
        self.html_text = "карточка"
        self.edits = []
        self.markups = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)
        self.markups.append(kwargs.get("reply_markup"))


class _Callback:
    def __init__(self, data, user_id=42):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.message = _Msg()
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


def _card(date="2026-09-12", message_id=777, chat_id=-100):
    daily_review.record_card(date, message_id, chat_id=chat_id, data={"found": 5})


# ---------- права ----------


def test_a_stranger_cannot_score_the_day(monkeypatch):
    """
    Клавиатура путешествует вместе с сообщением: кто видит карточку, тот может
    нажать. Доверять самой кнопке нельзя.
    """
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    _card()
    callback = _Callback("day:2026-09-12:8", user_id=999)
    asyncio.run(handler.cb_daily_score(callback))

    assert callback.answers == ["Недостаточно прав."]
    assert daily_review.find_by_date("2026-09-12")["score"] is None


def test_the_owner_can_score_the_day(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    _card()
    callback = _Callback("day:2026-09-12:8")
    asyncio.run(handler.cb_daily_score(callback))

    assert daily_review.find_by_date("2026-09-12")["score"] == 8
    assert callback.message.edits, "балл должен остаться виден в тексте"
    assert callback.message.markups[-1] is not None, (
        "клавиатура остаётся: переоценка обещана и должна быть возможна"
    )


@pytest.mark.parametrize("raw", ["0", "11", "-1", "99"])
def test_a_score_outside_the_scale_is_refused(monkeypatch, raw):
    """Шкала 1–10. Балл вне её испортил бы статистику молча."""
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    _card()
    callback = _Callback(f"day:2026-09-12:{raw}")
    asyncio.run(handler.cb_daily_score(callback))

    assert daily_review.find_by_date("2026-09-12")["score"] is None
    assert "шкал" in (callback.answers[-1] or "").lower()


def test_a_malformed_button_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    callback = _Callback("day:мусор")
    asyncio.run(handler.cb_daily_score(callback))
    assert "разобрал" in (callback.answers[-1] or "")


# ---------- комментарий ----------


def test_a_comment_is_recorded(monkeypatch):
    _card()
    message = _Msg(reply_to=777)
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == ["норм"]


def test_a_reply_from_another_chat_is_ignored():
    """
    message_id уникален только внутри чата. Без сверки чата ответ из другого
    канала с тем же номером сообщения приписался бы нашему дню.

    Имя канала у сообщения совпадает намеренно: иначе его отсеет проверка
    канала, а проверку чата тест так и не тронет.
    """
    _card(chat_id=-100)
    message = _Msg(chat_id=-999, username="example_channel", reply_to=777)
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == []


def test_a_reply_from_a_foreign_chat_is_ignored_even_without_a_known_chat_id():
    """
    У карточки, записанной прежней версией, chat_id нет — тогда единственная
    граница это проверка канала, и снимать её нельзя.
    """
    daily_review.record_card("2026-09-12", 777, chat_id=None, data={"found": 5})
    message = _Msg(chat_id=-999, username="chuzhoy_kanal", reply_to=777)
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == []


def test_a_reply_to_something_else_is_ignored():
    _card()
    message = _Msg(reply_to=12345)
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == []


def test_a_long_comment_is_cut():
    """Пересланная простыня — не комментарий; журнал должен оставаться читаемым."""
    _card()
    message = _Msg(reply_to=777, text="а" * (handler.COMMENT_LIMIT + 500))
    asyncio.run(handler.on_comment(message))
    stored = daily_review.find_by_date("2026-09-12")["comments"][0]
    assert len(stored) == handler.COMMENT_LIMIT


def test_an_empty_reply_records_nothing():
    _card()
    message = _Msg(reply_to=777, text="   ")
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == []


def test_the_channel_is_matched_regardless_of_case(monkeypatch):
    """
    Telegram отдаёт канонический @username, а в .env его могли записать иначе.
    При точном сравнении настоящий канал не проходил бы проверку, и записи
    прекратились бы совсем — без единой строки в логе.
    """
    monkeypatch.setattr(settings, "TELEGRAM_CHANNEL", "@Example_Channel")
    _card()
    message = _Msg(reply_to=777, username="example_channel")
    asyncio.run(handler.on_comment(message))
    assert daily_review.find_by_date("2026-09-12")["comments"] == ["норм"]
