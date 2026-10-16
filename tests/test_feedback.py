"""
Оценка важности от владельца канала.

Смысл механизма — в app/services/feedback.py: обучать классификатор не на чем,
потому что размеченных положительных примеров шестнадцать и разметка эта не
редакционная. Кнопка под алертом это и закрывает.
"""

import asyncio
import json
from pathlib import Path

import pytest

from app.services import feedback
from app.services.alerts import AlertService


@pytest.fixture
def feedback_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    return tmp_path


def _rows(directory: Path):
    rows = []
    for path in sorted(directory.glob("feedback-*.jsonl")):
        rows += [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return rows


def test_a_mark_is_written(feedback_dir):
    assert (
        feedback.record(
            "Championat", "https://a.test/1", "Зенит подписал контракт", True, 42, origin="alert"
        )
        is True
    )
    rows = _rows(feedback_dir)
    assert len(rows) == 1
    assert rows[0]["important"] is True
    assert "labeled_by" not in rows[0], (
        "Telegram-id оценивающего не должен попадать в корпус: оценивающий один, "
        "информации поле не несёт, а файл коммитится в репозиторий"
    )
    assert rows[0]["title"] == "Зенит подписал контракт"


def test_the_format_matches_the_labelled_corpora(feedback_dir):
    """
    scripts/evaluate.py читает размеченные корпуса по полям source/url/title и
    булевой метке. Формат обязан совпадать, иначе накопленное придётся
    перекладывать перед каждым замером.
    """
    feedback.record(
        "Championat", "https://a.test/1", "Зенит подписал контракт", True, 42, origin="alert"
    )
    row = _rows(feedback_dir)[0]
    assert {"source", "url", "title", "important"} <= set(row)
    assert isinstance(row["important"], bool)
    assert "relevant" not in row, (
        "оценка владельца — только про важность; вписывать сюда суждение "
        "фильтра о релевантности значит выдавать его за мнение владельца"
    )


def test_an_empty_title_is_not_recorded(feedback_dir):
    assert feedback.record("Championat", "https://a.test/1", "", True, 42, origin="alert") is False
    assert _rows(feedback_dir) == []


def test_a_broken_directory_does_not_raise(tmp_path, monkeypatch):
    """
    Сбой записи не должен ломать ответ на нажатие: владелец увидел бы ошибку
    вместо подтверждения, а причина была бы в файле, к сообщению отношения не
    имеющем.
    """
    busy = tmp_path / "occupied"
    busy.write_text("не каталог")
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", busy)
    assert (
        feedback.record("Championat", "https://a.test/1", "Зенит", True, 42, origin="alert")
        is False
    )


def test_stats_counts_marks(feedback_dir):
    feedback.record(
        "Championat", "https://a.test/1", "Зенит подписал контракт", True, 42, origin="alert"
    )
    feedback.record(
        "Championat", "https://a.test/2", "Зенит провёл тренировку", False, 42, origin="alert"
    )
    feedback.record(
        "Championat", "https://a.test/3", "Зенит объявил о травме", True, 42, origin="alert"
    )
    assert feedback.stats() == {"total": 3, "important": 2}


def test_stats_on_an_empty_directory(feedback_dir):
    assert feedback.stats() == {"total": 0, "important": 0}


# ---------- клавиатура под алертом ----------


def test_alert_keyboard_carries_the_news_id():
    kb = AlertService.feedback_keyboard(176)
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert data == ["fb:1:176", "fb:0:176"]
    for d in data:
        assert len(d.encode()) <= 64, "Telegram обрезает callback_data на 64 байтах"


def test_alert_without_an_id_has_no_keyboard(monkeypatch):
    """
    Алерт может уйти и без идентификатора — тогда кнопок быть не должно, а не
    кнопки, ведущие в никуда.
    """
    import app.services.alerts as alerts_module

    sent = {}

    class _Bot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.update(kwargs)

    monkeypatch.setattr(alerts_module, "bot", _Bot())
    asyncio.run(
        alerts_module.AlertService().send_alert(
            "Championat", "Зенит подписал контракт", "https://a.test/1"
        )
    )
    assert sent.get("reply_markup") is None


def test_alert_with_an_id_gets_the_keyboard(monkeypatch):
    import app.services.alerts as alerts_module

    sent = {}

    class _Bot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.update(kwargs)

    monkeypatch.setattr(alerts_module, "bot", _Bot())
    asyncio.run(
        alerts_module.AlertService().send_alert(
            "Championat", "Зенит подписал контракт", "https://a.test/1", news_id=7
        )
    )
    kb = sent.get("reply_markup")
    assert kb is not None
    assert [b.callback_data for row in kb.inline_keyboard for b in row] == ["fb:1:7", "fb:0:7"]


# ---------- права на нажатие ----------


class _Callback:
    """Минимальный двойник CallbackQuery: нужны только data и from_user."""

    def __init__(self, data, user_id):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.message = None
        self.answers = []

    async def answer(self, text="", show_alert=False):
        self.answers.append(text)


def test_a_stranger_cannot_label(feedback_dir, monkeypatch):
    """
    Канал закрытый, но клавиатура путешествует вместе с сообщением. Если канал
    когда-нибудь откроют, оценка постороннего попадёт в обучающую выборку и
    отравит её молча.
    """
    from app.bot.handlers import admin as admin_module
    from app.bot.handlers import feedback as handler

    # ADMIN_IDS — вычисляемое свойство поверх строки из .env, подменяем её.
    monkeypatch.setattr(admin_module.settings, "ADMIN_IDS_STR", "42")
    cb = _Callback("fb:1:1", user_id=999)
    asyncio.run(handler.cb_feedback(cb))

    assert _rows(feedback_dir) == [], "оценка постороннего не должна записываться"
    assert any("прав" in a for a in cb.answers), "и ему надо об этом сказать"


def test_a_malformed_button_is_rejected(feedback_dir, monkeypatch):
    from app.bot.handlers import admin as admin_module
    from app.bot.handlers import feedback as handler

    monkeypatch.setattr(admin_module.settings, "ADMIN_IDS_STR", "42")
    cb = _Callback("fb:мусор", user_id=42)
    asyncio.run(handler.cb_feedback(cb))
    assert _rows(feedback_dir) == []


# ---------- кнопки под дайджестом ----------


def test_digest_feedback_records_and_drops_only_its_own_row(monkeypatch, tmp_path):
    """
    Нажатие правит клавиатуру, а не текст: дайджест общий на десяток новостей,
    и дописывать в его конец «отмечено важной» бессмысленно. Исчезнуть должна
    ровно та пара кнопок, которую нажали.
    """
    import asyncio

    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.bot.handlers import feedback as handler
    from app.core.config import settings
    from app.services import feedback as feedback_service

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")
    monkeypatch.setattr(feedback_service, "FEEDBACK_DIR", tmp_path)

    class _Item:
        id, source, url, title = 7, "Championat", "https://a.test/7", "Зенит подписал контракт"
        importance_level = 4

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def scalar(self, *a, **kw):
            return _Item()

    monkeypatch.setattr(handler, "async_session", lambda: _Session())

    edited = {}

    class _Msg:
        html_text = (
            "🔥 <b>1.</b> <a href='https://a.test/7'>Первая</a> <i>— Championat</i>\n"
            "⚡️ <b>2.</b> <a href='https://a.test/9'>Вторая</a> <i>— SportsRu</i>"
        )
        reply_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="1 ✅", callback_data="fbd:1:7"),
                    InlineKeyboardButton(text="1 ❌", callback_data="fbd:0:7"),
                ],
                [
                    InlineKeyboardButton(text="2 ✅", callback_data="fbd:1:9"),
                    InlineKeyboardButton(text="2 ❌", callback_data="fbd:0:9"),
                ],
            ]
        )

        async def edit_text(self, text, **kwargs):
            edited["text"] = text
            edited["kb"] = kwargs.get("reply_markup")

    class _Callback:
        data = "fbd:1:7"
        from_user = type("U", (), {"id": 1})()
        message = _Msg()

        def __init__(self):
            self.answers = []

        async def answer(self, text=None, **kwargs):
            self.answers.append(text)

    callback = _Callback()
    asyncio.run(handler.cb_digest_feedback(callback))

    rows = [
        line
        for line in (
            tmp_path
            / f"feedback-{__import__('datetime').datetime.now(__import__('datetime').timezone.utc):%Y-%m-%d}.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]
    assert len(rows) == 1, "оценка обязана записаться"
    assert __import__("json").loads(rows[0])["important"] is True

    left = [b.callback_data for row in edited["kb"].inline_keyboard for b in row]
    assert left == ["fbd:1:9", "fbd:0:9"], "снимать надо только нажатую пару"

    # Пометка остаётся в тексте: иначе через день непонятно, оценивал ты эту
    # строку или пролистал. Правится ровно одна строка — чужие не трогаем.
    lines = edited["text"].split("\n")
    assert lines[0].endswith(" ✅"), f"нет пометки на оценённой строке: {lines[0]!r}"
    assert not lines[1].endswith(" ✅") and not lines[1].endswith(" ❌"), (
        "соседняя строка помечена чужой оценкой"
    )


def test_digest_feedback_is_closed_to_strangers(monkeypatch):
    """Клавиатура путешествует с сообщением — доверять ей самой нельзя."""
    import asyncio

    from app.bot.handlers import feedback as handler
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")

    class _Callback:
        data = "fbd:1:7"
        from_user = type("U", (), {"id": 999})()
        message = None

        def __init__(self):
            self.answers = []

        async def answer(self, text=None, **kwargs):
            self.answers.append(text)

    callback = _Callback()
    asyncio.run(handler.cb_digest_feedback(callback))
    assert callback.answers == ["Недостаточно прав."]


def test_one_news_item_counts_once_even_if_labelled_twice(monkeypatch, tmp_path):
    """
    Важная новость штатно получает и кнопку под алертом, и кнопку под блоком
    «Главное». Обе клавиатуры живы, и журнал копил две строки на один
    заголовок: в метрике он считался дважды, а при расхождении оценок давал
    гарантированную пару ошибок на одном и том же тексте.
    """
    import json as _json

    from app.services import feedback as feedback_service

    monkeypatch.setattr(feedback_service, "FEEDBACK_DIR", tmp_path)
    feedback_service.record(
        "Championat", "https://a.test/1", "Зенит подписал контракт", True, 42, origin="alert"
    )
    feedback_service.record(
        "Championat", "https://a.test/1", "Зенит подписал контракт", False, 42, origin="alert"
    )
    feedback_service.record(
        "Championat", "https://a.test/2", "Зенит провёл тренировку", False, 42, origin="alert"
    )

    rows = [
        _json.loads(row)
        for row in (
            tmp_path
            / f"feedback-{__import__('datetime').datetime.now(__import__('datetime').timezone.utc):%Y-%m-%d}.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(rows) == 3, "журнал остаётся дописываемым — видно, как владелец передумал"

    assert feedback_service.stats() == {"total": 2, "important": 0}, (
        "в выборке заголовок считается один раз, побеждает последняя оценка"
    )


def test_rows_without_a_url_do_not_erase_each_other(monkeypatch, tmp_path):
    """Ключ схлопывания — url; у строк без него ключ был бы общий."""
    import json as _json

    from app.services import feedback as feedback_service

    monkeypatch.setattr(feedback_service, "FEEDBACK_DIR", tmp_path)
    (tmp_path / "feedback-2026-09-12.jsonl").write_text(
        _json.dumps({"important": True, "title": "раз"}, ensure_ascii=False)
        + "\n"
        + _json.dumps({"important": True, "title": "два"}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    assert feedback_service.stats()["total"] == 2


def test_a_failed_write_is_not_reported_as_success(monkeypatch):
    """
    Владелец получал «Важно ✅», а строки в корпусе не появлялось. Снятие этой
    проверки не красило ни один тест.
    """
    import asyncio as _asyncio

    from app.bot.handlers import feedback as handler
    from app.core.config import settings
    from app.services import feedback as feedback_service

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")
    monkeypatch.setattr(feedback_service, "record", lambda *a, **kw: False)

    class _Item:
        id, source, url, title = 7, "Championat", "https://a.test/7", "Зенит подписал контракт"
        importance_level = 4

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def scalar(self, *a, **kw):
            return _Item()

    monkeypatch.setattr(handler, "async_session", lambda: _Session())

    class _Callback:
        data = "fbd:1:7"
        from_user = type("U", (), {"id": 1})()
        message = None

        def __init__(self):
            self.answers = []

        async def answer(self, text=None, **kwargs):
            self.answers.append(text)

    callback = _Callback()
    _asyncio.run(handler.cb_digest_feedback(callback))
    assert "Не удалось записать" in (callback.answers[-1] or "")


def test_a_deleted_news_item_is_reported_not_crashed(monkeypatch):
    """
    Чистка удаляет строки физически, а клавиатура в канале живёт вечно.
    Удаление этой ветки давало AttributeError и ни один тест не краснел.
    """
    import asyncio as _asyncio

    from app.bot.handlers import feedback as handler
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def scalar(self, *a, **kw):
            return None

    monkeypatch.setattr(handler, "async_session", lambda: _Session())

    class _Callback:
        data = "fbd:1:7"
        from_user = type("U", (), {"id": 1})()
        message = None

        def __init__(self):
            self.answers = []

        async def answer(self, text=None, **kwargs):
            self.answers.append(text)

    callback = _Callback()
    _asyncio.run(handler.cb_digest_feedback(callback))
    assert "удалена" in (callback.answers[-1] or "")


# ---------- пометка строки в дайджесте ----------


def test_mark_line_touches_only_the_rated_line():
    from app.bot.handlers.feedback import mark_line

    text = (
        "🔥 <b>1.</b> <a href='https://a.test/1'>Первая</a> <i>— Championat</i>\n"
        "⚡️ <b>2.</b> <a href='https://a.test/2'>Вторая</a> <i>— SportsRu</i>\n"
        "📊 Всего: 2 новостей"
    )
    out = mark_line(text, "https://a.test/2", important=True).split("\n")
    assert out[0].endswith("</i>"), "чужая строка изменилась"
    assert out[1].endswith(" ✅")
    assert out[2] == "📊 Всего: 2 новостей", "хвост выпуска трогать нельзя"


def test_a_second_press_replaces_the_mark_instead_of_stacking():
    """
    Кнопки после нажатия исчезают, но правка могла не пройти — сеть, старое
    сообщение. Тогда нажмут ещё раз, и хвост из значков рос бы бесконечно.
    """
    from app.bot.handlers.feedback import mark_line

    text = "▫️ <a href='https://a.test/1'>Заголовок</a>"
    once = mark_line(text, "https://a.test/1", important=True)
    twice = mark_line(once, "https://a.test/1", important=False)
    assert twice.count("✅") == 0 and twice.count("❌") == 1
    assert twice.endswith(" ❌")


def test_an_unknown_url_changes_nothing():
    from app.bot.handlers.feedback import mark_line

    text = "▫️ <a href='https://a.test/1'>Заголовок</a>"
    assert mark_line(text, "https://a.test/999", important=True) == text


def test_an_empty_url_changes_nothing():
    """Пустая ссылка совпала бы с каждой строкой и пометила весь выпуск."""
    from app.bot.handlers.feedback import mark_line

    text = "▫️ <a href='https://a.test/1'>Раз</a>\n▫️ <a href='https://a.test/2'>Два</a>"
    assert mark_line(text, "", important=True) == text


def test_mark_line_finds_a_link_with_an_ampersand():
    """
    В сообщении ссылка уже экранирована при сборке дайджеста. Поиск сырого url
    не находил строку с «&» в пути — пометка молча не проставлялась, и владелец
    видел исчезнувшие кнопки без следа своей оценки.
    """
    from app.bot.handlers.feedback import mark_line
    from app.core.constants import escape_attr

    url = "https://a.test/news?a=1&b=2"
    text = f"▫️ <a href='{escape_attr(url)}'>Заголовок</a>"
    assert "&amp;" in text, "образец должен содержать экранированную ссылку"
    assert mark_line(text, url, important=True).endswith(" ✅")


def test_mark_line_finds_a_link_with_an_apostrophe():
    from app.bot.handlers.feedback import mark_line
    from app.core.constants import escape_attr

    url = "https://a.test/it's-a-deal"
    text = f"▫️ <a href='{escape_attr(url)}'>Заголовок</a>"
    assert mark_line(text, url, important=True).endswith(" ✅")


def test_a_broken_button_gets_an_answer(monkeypatch):
    """
    Кнопку с непонятным содержимым отклоняем ЯВНО, а не молча.

    Нажатие без ответа Telegram показывает как бесконечное вращение: для
    владельца это неотличимо от зависшего бота, и он идёт смотреть логи вместо
    того, чтобы нажать ещё раз.

    Кнопки живут в переписке вечно, а формат callback_data менялся уже дважды —
    так что старая кнопка из прошлогоднего сообщения это не экзотика.
    """
    from app.bot.handlers import admin as admin_module
    from app.bot.handlers import feedback as handler

    monkeypatch.setattr(admin_module.settings, "ADMIN_IDS_STR", "1")
    cb = _Callback("fb:не-число", user_id=1)
    asyncio.run(handler.cb_feedback(cb))
    assert cb.answers, "нажатие на битую кнопку осталось без ответа — она крутится"
    assert "разобрал" in cb.answers[0].lower(), f"ответ не объясняет, что не так: {cb.answers[0]!r}"


# ---------- происхождение оценки ----------


def _rated_news(session, level):
    """
    Новость с уровнем, заданным явно, а не пересчитанным.

    Заголовок по правилам даёт уровень 1, а в базе стоит другой: так видно,
    откуда пишется `level` — из сохранённой страты или из пересчёта.
    """
    import time

    from app.core.database import NewsItem
    from app.services import relevance

    title = "Зенит провёл открытую тренировку"
    assert relevance.calculate_importance(title)[0] != level, (
        "образец обязан расходиться с правилами, иначе пересчёт неотличим от базы"
    )
    now = time.time()
    item = NewsItem(
        url="https://a.test/origin",
        source="Championat",
        title=title,
        dt_pub_utc=now,
        dt_detect_utc=now,
        importance_level=level,
    )
    session.add(item)
    return item


def test_alert_and_digest_marks_carry_their_origin(run_with_db, monkeypatch):
    """
    Кнопочная оценка помнит, под чем её поставили.

    Без этого её не отличить от слепой (P-39): оценка под алертом дана новости,
    которую уже выбрали правила, и для ворот обучения P-17 она не годится.
    `origin` обязателен: забытый аргумент обязан падать, а не молча писать
    «alert».
    """
    from app.bot.handlers import feedback as handler
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")

    async def scenario(maker):
        async with maker() as session:
            item = _rated_news(session, level=4)
            await session.commit()
            news_id = item.id
        await handler.cb_feedback(_Callback(f"fb:1:{news_id}", user_id=42))
        await handler.cb_digest_feedback(_Callback(f"fbd:0:{news_id}", user_id=42))

    run_with_db(scenario)
    rows = _rows(feedback.FEEDBACK_DIR)
    assert [r.get("origin") for r in rows] == ["alert", "digest"], rows
    assert [r.get("level") for r in rows] == [4, 4], (
        f"уровень обязан браться из базы, а не пересчитываться: {rows}"
    )
    assert [r["important"] for r in rows] == [True, False]

    with pytest.raises(TypeError):
        feedback.record("Championat", "https://a.test/x", "Зенит", True, 42)


def test_digest_feedback_survives_an_inaccessible_message(run_with_db, monkeypatch):
    """
    Сообщение старше двух суток приходит как InaccessibleMessage: чат есть, а
    ни `reply_markup`, ни `html_text` у него нет.

    Тот же класс, что уже чинили для `html_text`: `msg.reply_markup` читался
    вне `try`, и после записи оценки обработчик падал с AttributeError.
    """
    from aiogram.types import Chat, InaccessibleMessage

    from app.bot.handlers import feedback as handler
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")

    async def scenario(maker):
        async with maker() as session:
            item = _rated_news(session, level=3)
            await session.commit()
            news_id = item.id
        cb = _Callback(f"fbd:1:{news_id}", user_id=42)
        cb.message = InaccessibleMessage(chat=Chat(id=-100, type="channel"), message_id=5)
        await handler.cb_digest_feedback(cb)
        return cb

    cb = run_with_db(scenario)
    rows = _rows(feedback.FEEDBACK_DIR)
    assert len(rows) == 1 and rows[0]["important"] is True, "оценка обязана записаться"
    assert cb.answers, "нажатие осталось без ответа"
