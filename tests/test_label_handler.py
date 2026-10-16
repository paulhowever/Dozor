"""
Слепая разметка в личке: /label и кнопки под карточкой.

Двойники — в стиле test_post_button: нажатие помнит ответы, сообщение —
отправленное и правки. Telegram здесь не нужен вовсе: всё уходит ответом в
ту же личку, а настоящий `bot` во всех модулях подменён двойником, который
громко падает.
"""

import asyncio
import json

import pytest
from sqlalchemy import delete, select

from app.bot.handlers import label
from app.core.config import settings
from app.core.constants import importance_emoji, importance_label
from app.core.database import NewsItem
from app.services import feedback, relevance, survey

ADMIN = 42
STRANGER = 999
WINDOW = survey.WINDOW_START_UTC.timestamp()
DAY = 86400


@pytest.fixture(autouse=True)
def _admin_is_42(monkeypatch):
    # ADMIN_IDS — вычисляемое свойство поверх строки из .env, подменяем её.
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", str(ADMIN))


class _User:
    def __init__(self, user_id):
        self.id = user_id


class _Chat:
    def __init__(self, kind):
        self.type = kind


class _Msg:
    """Двойник сообщения: помнит, что ему ответили и как его правили."""

    def __init__(self, chat="private", user_id=ADMIN, text="/label"):
        self.chat = _Chat(chat)
        self.from_user = _User(user_id)
        self.text = text
        self.html_text = "карточка"
        self.sent = []
        self.edits = []
        self.markup_edits = []

    async def answer(self, text, **kwargs):
        self.sent.append((text, kwargs))

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def edit_reply_markup(self, **kwargs):
        self.markup_edits.append(kwargs)


class _Gone:
    """Как InaccessibleMessage: чат и ответ есть, ни правки, ни html_text нет."""

    def __init__(self):
        self.chat = _Chat("private")
        self.sent = []

    async def answer(self, text, **kwargs):
        self.sent.append((text, kwargs))


_OWN_MESSAGE = object()


class _Callback:
    def __init__(self, data, user_id=ADMIN, message=_OWN_MESSAGE):
        self.data = data
        self.from_user = _User(user_id)
        self.message = _Msg() if message is _OWN_MESSAGE else message
        self.answers = []

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append(text)


def _journal():
    rows = []
    for path in sorted(feedback.FEEDBACK_DIR.glob("survey-*.jsonl")):
        rows += [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return rows


def _cards_sent(msg):
    """Карточки среди отправленного: у них клавиатура из кнопок разметки."""
    return [(text, kw) for text, kw in msg.sent if kw.get("reply_markup") is not None]


def _press(card, code="y", **kwargs):
    return _Callback(f"lbl:{code}:{card.id}:{survey.tag(card.url)}", **kwargs)


async def _seed(maker, n=2, prefix="label"):
    """n новостей в окне. Возвращает карточки в порядке выдачи."""
    async with maker() as session:
        for i in range(n):
            when = WINDOW + DAY + i * 3600
            session.add(
                NewsItem(
                    url=f"https://a.test/{prefix}-{i}",
                    source="Championat",
                    title=f"Зенит провёл тренировку номер {i}",
                    dt_pub_utc=when - 60,
                    dt_detect_utc=when,
                    importance_level=1,
                )
            )
        await session.commit()
    cards = [await survey.lookup(news_id) for news_id in range(1, n + 1)]
    return sorted(cards, key=lambda card: survey.order_key(card.url))


# ---------- права и место ----------


def test_a_stranger_gets_nothing(run_with_db):
    """
    Постороннему /label не отвечает ничего, как и /admin. Кнопка — «Недостаточно
    прав.», и оценка постороннего не попадает в журнал: это отравило бы P-17.
    """

    async def scenario(maker):
        first, _ = await _seed(maker)
        command = _Msg(user_id=STRANGER)
        await label.cmd_label(command)
        rate = _press(first, user_id=STRANGER)
        await label.cb_label(rate)
        go = _Callback("lbl:go", user_id=STRANGER)
        await label.cb_label(go)
        return command, rate, go

    command, rate, go = run_with_db(scenario)
    assert command.sent == [], f"посторонний получил ответ на /label: {command.sent}"
    assert rate.answers == ["Недостаточно прав."]
    assert _journal() == [], "оценка постороннего записана"
    assert go.answers == ["Недостаточно прав."]
    assert go.message.sent == [], "посторонний получил карточку по кнопке"


def test_labelling_only_in_private(run_with_db):
    """
    В группе карточку увидели бы все: и её, и кнопки. Поэтому только личка.
    """

    async def scenario(maker):
        await _seed(maker)
        in_group = _Msg(chat="group")
        await label.cmd_label(in_group)
        go_in_group = _Callback("lbl:go", message=_Msg(chat="supergroup"))
        await label.cb_label(go_in_group)
        private = _Msg()
        await label.cmd_label(private)
        return in_group, go_in_group, private

    in_group, go_in_group, private = run_with_db(scenario)
    assert [text for text, _ in in_group.sent] == [label.ONLY_PRIVATE]
    assert go_in_group.answers == [label.ONLY_PRIVATE]
    assert go_in_group.message.sent == [], "карточка ушла в группу"

    cards = _cards_sent(private)
    assert len(cards) == 1, f"в личке не пришла карточка: {private.sent}"
    buttons = [b for row in cards[0][1]["reply_markup"].inline_keyboard for b in row]
    assert len(buttons) == 4


# ---------- карточка ----------


def test_the_card_hides_the_verdict_and_escapes():
    """
    В карточке нет вердикта правил ни в каком виде: ни значка уровня, ни
    подписи, ни «Главного». Заголовок и ссылка экранированы. Кнопки влезают
    в 64 байта даже при предельном id.
    """
    title = "«Зенит» объявил о переходе <Иванова> & Ко"
    assert relevance.calculate_importance(title)[0] == 4, "образец обязан быть срочным"
    url = "https://a.test/it's-a-deal/" + "very-long-path-segment-" * 3
    card = survey.Card(
        id=2**31 - 1,
        url=url,
        title=title,
        source="Championat",
        level=4,
        dt_pub_utc=WINDOW + DAY,
        dt_detect_utc=WINDOW + DAY,
    )

    text = survey.render_card(card, 215)
    for level in (1, 2, 3, 4):
        assert importance_emoji(level) not in text, f"значок уровня {level} в карточке"
        assert importance_label(level) not in text, f"подпись уровня {level} в карточке"
    assert "Главное" not in text
    assert "&lt;" in text and "&amp;" in text, "заголовок не экранирован"
    assert "&#39;" in text, "ссылка не экранирована"
    assert "<Иванова>" not in text

    data = [b.callback_data for row in survey.card_keyboard(card).inline_keyboard for b in row]
    assert len(data) == 4
    for item in data:
        assert len(item.encode()) <= 64, f"callback_data длиннее 64 байт: {item}"


# ---------- нажатие ----------


def test_a_press_writes_collapses_and_shows_the_next(run_with_db):
    """
    Нажатие: одна строка в журнале, карточка свёрнута без кнопок, ниже —
    следующая новость. Следующая считается после записи, иначе пришла бы та же.
    """

    async def scenario(maker):
        first, second = await _seed(maker)
        cb = _press(first, "y")
        await label.cb_label(cb)
        return first, second, cb

    first, second, cb = run_with_db(scenario)
    rows = _journal()
    assert [(r["url"], r["important"]) for r in rows] == [(first.url, True)]
    assert cb.answers == ["✅ записано"]

    msg = cb.message
    assert len(msg.edits) == 1, "карточка не свёрнута"
    edited, kwargs = msg.edits[0]
    assert kwargs.get("reply_markup") is None, "у свёрнутой карточки остались кнопки"
    assert edited.startswith("✅") and first.title in edited

    cards = _cards_sent(msg)
    assert len(cards) == 1, f"следующая карточка не пришла: {msg.sent}"
    assert second.title in cards[0][0], "пришла не следующая новость"
    data = [b.callback_data for row in cards[0][1]["reply_markup"].inline_keyboard for b in row]
    assert all(f":{second.id}:" in d for d in data)


def test_a_double_press_writes_once(run_with_db, monkeypatch):
    """
    ✅, затем ❌ на одной карточке — одна строка с первой меткой, второй ответ
    «Уже записано», следующая карточка отправлена один раз. Два нажатия
    одновременно — тоже одна строка: проверка и запись идут без await.

    Одновременность обеспечена явно: оба нажатия ждут друг друга после поиска
    новости и входят в запись вместе. Без этого второе отставало на поиске в
    базе, и await между проверкой и записью тест не замечал — проверено.
    """

    async def scenario(maker):
        first, second = await _seed(maker)
        msg = _Msg()
        yes = _press(first, "y", message=msg)
        no = _press(first, "n", message=msg)
        await label.cb_label(yes)
        await label.cb_label(no)

        real_lookup = survey.lookup
        arrived = []
        together = asyncio.Event()

        async def lookup_together(news_id):
            card = await real_lookup(news_id)
            arrived.append(news_id)
            if len(arrived) == 2:
                together.set()
            await together.wait()
            return card

        monkeypatch.setattr(survey, "lookup", lookup_together)
        racers = [_press(second, "y"), _press(second, "n")]
        await asyncio.gather(*(label.cb_label(cb) for cb in racers))
        return first, second, msg, yes, no

    first, second, msg, yes, no = run_with_db(scenario)
    rows = _journal()
    firsts = [r for r in rows if r["url"] == first.url]
    assert len(firsts) == 1 and firsts[0]["important"] is True, firsts
    assert no.answers == ["Уже записано"]
    assert len(_cards_sent(msg)) == 1, "следующая карточка ушла дважды"
    assert len([r for r in rows if r["url"] == second.url]) == 1, (
        "два одновременных нажатия записали две строки"
    )


def test_a_deleted_or_reused_id_writes_nothing(run_with_db):
    """
    (а) Новость удалили — оценка не пишется, приходит следующая.
    (б) SQLite без AUTOINCREMENT отдаёт удалённый максимальный id новой
    новости. Старая кнопка несёт отпечаток старой ссылки и обязана не лечь на
    чужой заголовок.
    """

    async def scenario(maker):
        await _seed(maker, n=3)

        # (б) первым: SQLite выдаёт max(id) + 1, то есть удалённый id
        # возвращается, только если он был максимальным, а под ним строки есть.
        async with maker() as session:
            top = await session.scalar(select(NewsItem.id).order_by(NewsItem.id.desc()).limit(1))
        old = await survey.lookup(top)
        async with maker() as session:
            await session.execute(delete(NewsItem).where(NewsItem.id == top))
            await session.commit()
            fresh = NewsItem(
                url="https://a.test/reused",
                source="Championat",
                title="Зенит провёл открытую тренировку",
                dt_pub_utc=WINDOW + DAY,
                dt_detect_utc=WINDOW + DAY,
                importance_level=1,
            )
            session.add(fresh)
            await session.commit()
            reused_id = fresh.id
        stale = _press(old)
        await label.cb_label(stale)

        # (а) новость удалили, кнопка осталась.
        doomed = await survey.lookup(1)
        async with maker() as session:
            await session.execute(delete(NewsItem).where(NewsItem.id == doomed.id))
            await session.commit()
        gone = _press(doomed)
        await label.cb_label(gone)
        return gone, old, reused_id, stale

    gone, old, reused_id, stale = run_with_db(scenario)
    assert reused_id == old.id, "предусловие: SQLite обязан был выдать удалённый id заново"

    assert "нет в базе" in gone.answers[0]
    assert gone.message.markup_edits, "у карточки удалённой новости не сняты кнопки"
    assert _cards_sent(gone.message), "после удалённой новости не пришла следующая"

    assert "нет в базе" in stale.answers[0]
    assert [r for r in _journal() if r.get("url") == "https://a.test/reused"] == [], (
        "оценка старой кнопки легла на новую новость с тем же id"
    )
    assert _journal() == []


def test_telegram_failures_after_the_write_lose_nothing(run_with_db):
    """
    Сбой Telegram после записи оценку не отменяет и следующую карточку не
    теряет: «query is too old» после простоя, правка устаревшего сообщения,
    сообщение без правки вовсе.
    """

    class _BrokenCallback(_Callback):
        async def answer(self, text=None, show_alert=False, **kwargs):
            self.answers.append(text)
            raise RuntimeError("query is too old")

    class _BrokenMsg(_Msg):
        async def edit_text(self, text, **kwargs):
            raise RuntimeError("message is not modified")

    async def scenario(maker):
        cards = await _seed(maker, n=4)
        broken = _BrokenCallback(
            f"lbl:y:{cards[0].id}:{survey.tag(cards[0].url)}", message=_BrokenMsg()
        )
        await label.cb_label(broken)

        lost = _press(cards[1], message=None)
        await label.cb_label(lost)

        gone = _press(cards[2], message=_Gone())
        await label.cb_label(gone)
        return cards, broken, lost, gone

    cards, broken, lost, gone = run_with_db(scenario)
    written = {r["url"] for r in _journal()}
    assert written == {cards[0].url, cards[1].url, cards[2].url}, written

    assert _cards_sent(broken.message), "после сбоя Telegram не пришла следующая"
    assert "/label" in (lost.answers[0] or ""), (
        f"без сообщения не сказано, где следующая: {lost.answers}"
    )
    assert _cards_sent(gone.message), "у сообщения без правки не пришла следующая"


def test_a_failed_write_keeps_the_card(run_with_db, monkeypatch, tmp_path):
    """
    Не записалось — карточка остаётся с живыми кнопками, и следующей нет:
    повтором служит та же кнопка. Свернуть её значило бы потерять оценку.
    """
    occupied = tmp_path / "occupied"
    occupied.write_text("не каталог", encoding="utf-8")

    async def scenario(maker):
        first, _ = await _seed(maker)
        monkeypatch.setattr(feedback, "FEEDBACK_DIR", occupied)
        cb = _press(first)
        await label.cb_label(cb)
        return cb

    cb = run_with_db(scenario)
    assert "не записано" in (cb.answers[0] or "").lower()
    assert cb.message.edits == [], "карточку свернули, хотя оценка не записана"
    assert cb.message.sent == [], "следующая пришла, хотя оценка не записана"


# ---------- ровно один ответ ----------


class _DownSession:
    def __call__(self, *args, **kwargs):
        raise OSError("database is locked")


@pytest.mark.parametrize(
    "branch",
    [
        "stranger",
        "garbage",
        "not_private",
        "deleted",
        "foreign_tag",
        "db_down",
        "journal_unreadable",
        "write_failed",
        "already",
        "success",
        "go",
        "empty_queue",
    ],
)
def test_every_press_is_answered(branch, run_with_db, monkeypatch, tmp_path):
    """
    Нажатие без ответа Telegram показывает бесконечным вращением, а второй
    ответ на то же нажатие он отвергает. Поэтому в каждой ветке — ровно один.
    """

    async def scenario(maker):
        cards = [] if branch == "empty_queue" else await _seed(maker)
        first = cards[0] if cards else None
        cb = {
            "stranger": lambda: _press(first, user_id=STRANGER),
            "garbage": lambda: _Callback("lbl:q:1:zz"),
            "not_private": lambda: _press(first, message=_Msg(chat="group")),
            "deleted": lambda: _Callback(f"lbl:y:404:{survey.tag(first.url)}"),
            "foreign_tag": lambda: _Callback(f"lbl:y:{first.id}:00000000"),
            "go": lambda: _Callback("lbl:go"),
            "empty_queue": lambda: _Callback("lbl:go"),
        }.get(branch, lambda: _press(first))()

        if branch == "db_down":
            monkeypatch.setattr(survey, "async_session", _DownSession())
        if branch == "journal_unreadable":
            (feedback.FEEDBACK_DIR / "survey-2026-10-05.jsonl").mkdir(parents=True)
        if branch == "write_failed":
            occupied = tmp_path / "occupied"
            occupied.write_text("не каталог", encoding="utf-8")
            monkeypatch.setattr(feedback, "FEEDBACK_DIR", occupied)
        if branch == "already":
            assert survey.record_once(first, "important") == "written"

        await label.cb_label(cb)
        return cb

    cb = run_with_db(scenario)
    assert len(cb.answers) == 1, f"ветка {branch}: ответов {len(cb.answers)}: {cb.answers}"


def test_every_card_button_records_what_it_says(run_with_db):
    """
    Надпись на кнопке → буква → вердикт → метка в журнале.

    Остальные тесты собирают нажатие руками, и перепутанные буквы у «✅ Важно»
    и «❌ Не важно» переворачивали бы каждую слепую метку, не задев ни одного
    из них, — яд для P-17. Здесь жмётся ровно то, что выпускает card_keyboard,
    а ожидание задано надписью, которую видит владелец.
    """
    expected = {
        "✅ Важно": ("important", True, True),
        "❌ Не важно": ("not_important", False, True),
        "🚫 Не про «Зенит»": ("not_zenit", False, False),
        "🤷 Не знаю": ("skip", None, None),
    }

    async def scenario(maker):
        cards = await _seed(maker, n=len(expected), prefix="button")
        pressed = {}
        for card, text in zip(cards, expected):
            buttons = [b for row in survey.card_keyboard(card).inline_keyboard for b in row]
            assert sorted(b.text for b in buttons) == sorted(expected), "у карточки другие кнопки"
            button = next(b for b in buttons if b.text == text)
            await label.cb_label(_Callback(button.callback_data))
            pressed[card.url] = text
        return pressed

    pressed = run_with_db(scenario)
    rows = {row.get("url") or row.get("skipped_url"): row for row in _journal()}
    assert set(rows) == set(pressed)
    for url, text in pressed.items():
        verdict, important, relevant = expected[text]
        row = rows[url]
        assert row["verdict"] == verdict, f"«{text}» записала {row['verdict']}"
        assert (row.get("important"), row.get("relevant")) == (important, relevant), (text, row)
