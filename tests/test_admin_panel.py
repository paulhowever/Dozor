"""
Панель администратора: каждая строка обязана разблокировать решение.

Проверяется не «панель собралась», а то, ради чего её переделывали: возраст
источника вместо пожизненного счётчика, честность про ночь и про выключенные
алерты, подтверждение перед необратимой публикацией.
"""

import asyncio
import time

import pytest

from app.bot.handlers import admin as admin_module
from app.core.config import settings
from app.core.database import DigestHistory, NewsItem
from app.core.utils import human_ago
from app.services import digest as digest_module
from app.services import scheduler as scheduler_module


@pytest.fixture(autouse=True)
def _admin_is_us(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")


@pytest.fixture
def panel(run_with_db, monkeypatch):
    """
    Собрать панель на временной базе.

    build_admin_panel держит собственную ссылку на async_session, поэтому
    подменять надо в его модуле, а не в app.core.database.
    """

    def build(rows=(), history=()):
        async def scenario(maker):
            monkeypatch.setattr(admin_module, "async_session", maker)
            async with maker() as session:
                for row in rows:
                    session.add(row)
                for entry in history:
                    session.add(entry)
                await session.commit()
            return (await admin_module.build_admin_panel())[0]

        return run_with_db(scenario)

    return build


def _news(
    url,
    title="Зенит подписал контракт",
    *,
    source="Championat",
    detected=None,
    strict=False,
    pending=False,
    digested=False,
):
    when = detected if detected is not None else time.time()
    return NewsItem(
        url=url,
        source=source,
        title=title,
        dt_pub_utc=when,
        dt_detect_utc=when,
        is_strict=strict,
        alert_pending=pending,
        in_digest=digested,
    )


# ---------- источники ----------


def test_sources_show_the_age_of_the_last_news(panel, monkeypatch):
    """
    «SportsRu: 431» выглядит одинаково и когда источник качает новости, и когда
    он умер неделю назад. Возраст отвечает на вопрос, счётчик — нет.
    """
    monkeypatch.setattr(scheduler_module, "_empty_polls", type(scheduler_module._empty_polls)())
    now = time.time()
    text = panel(
        rows=[
            _news("https://a.test/1", source="Championat", detected=now - 300),
            _news("https://a.test/2", source="Sovsport", detected=now - 3 * 86400),
        ]
    )
    assert "Championat: 5 мин назад" in text
    assert "Sovsport: 3 дня назад" in text
    # Не «Championat: 2» — это сработало бы и на легальном «Championat: 2 ч назад».
    assert "Championat: 1\n" not in text, "пожизненных счётчиков в панели быть не должно"


def test_a_switched_off_source_says_so(panel, monkeypatch):
    """
    Выключенный источник показывал исторический счётчик и в предупреждения
    попасть не мог — его не опрашивают. Панель молча утверждала, что он в строю.
    """
    monkeypatch.setattr(settings, "ENABLE_SOVSPORT", False)
    text = panel(rows=[_news("https://a.test/1", source="Championat")])
    assert "Sovsport: выключен" in text


def test_a_source_with_no_news_at_all_is_flagged(panel):
    text = panel(rows=[_news("https://a.test/1", source="Championat")])
    assert "SportExpress: ни одной новости ⚠️" in text


def test_the_alarm_waits_for_the_same_threshold_as_the_log(panel, monkeypatch):
    """
    Панель кричала с первого пустого опроса, а лог — с пятого. Предупреждение,
    загорающееся от сетевой икоты, через неделю перестают читать.
    """
    counter = type(scheduler_module._empty_polls)()
    counter["Championat"] = scheduler_module.EMPTY_POLL_THRESHOLD - 1
    monkeypatch.setattr(scheduler_module, "_empty_polls", counter)
    text = panel(rows=[_news("https://a.test/1", source="Championat")])
    assert "⚠️" not in text.split("Championat:")[1].split("\n")[0]

    counter["Championat"] = scheduler_module.EMPTY_POLL_THRESHOLD
    text = panel(rows=[_news("https://a.test/9", source="Championat")])
    assert "⚠️" in text.split("Championat:")[1].split("\n")[0]


def test_alarmed_source_is_flagged_in_panel(panel, monkeypatch):
    """
    Источник, о чьей тишине владельцу уже ушла тревога в личку, помечен и в
    панели — даже при нуле пустых опросов: замёрзшая лента отвечает исправно.
    Панель не должна говорить «здоров», когда личка говорит «молчит».

    Состояние читается из файла, как после рестарта: панель могут открыть
    раньше первого опроса.
    """
    import json

    from app.services import source_watch

    monkeypatch.setattr(scheduler_module, "_empty_polls", type(scheduler_module._empty_polls)())
    now = time.time()
    source_watch.PATH.write_text(
        json.dumps(
            {
                "Championat": {
                    "last_new_at": now - 5 * 3600,
                    "alarmed": now - 5 * 3600,
                    "seen": {},
                },
                "Sovsport": {"last_new_at": now - 600, "alarmed": None, "seen": {}},
            }
        ),
        encoding="utf-8",
    )
    # Как при старте: setup_scheduler регистрирует охраняемые источники.
    source_watch.watch("Championat", 3)
    source_watch.watch("Sovsport", 6)
    text = panel(
        rows=[
            _news("https://a.test/1", source="Championat"),
            _news("https://a.test/2", source="Sovsport"),
        ]
    )
    assert "⚠️" in text.split("Championat:")[1].split("\n")[0]
    assert "⚠️" not in text.split("Sovsport:")[1].split("\n")[0]


# ---------- честность ----------


def test_the_panel_admits_when_alerts_are_switched_off(panel, monkeypatch):
    """
    Печатать порог при выключенном рубильнике значило утверждать, что алерты
    идут, когда их нет вовсе.
    """
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)
    text = panel(rows=[_news("https://a.test/1")])
    assert "Мгновенные алерты выключены" in text
    assert "Порог алерта" not in text


def test_the_threshold_comes_with_its_price(panel, monkeypatch):
    """Порог без расхода — число, на которое нельзя опереться."""
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", True)
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", 3)
    text = panel(rows=[_news("https://a.test/1")])
    assert "Порог алерта:</b> 3" in text
    assert "ложных в сутки" in text
    assert "строже 4" in text and "мягче 2" in text


def test_the_price_is_read_from_the_measurement_in_config(panel, monkeypatch):
    """
    Цена порога — замер, и живёт он в одном месте, рядом с таблицей замера в
    config.py. Панель держала ручную копию: перемерь порог, поправь config — и
    панель продолжала бы печатать старые числа.
    """
    from app.core.config import Settings

    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", True)
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", 3)
    monkeypatch.setattr(
        Settings, "ALERT_FALSE_POSITIVES_PER_DAY", {4: 1.2, 3: 6.4, 2: 11.0, 1: 40.0}, raising=False
    )
    text = panel(rows=[_news("https://a.test/1")])
    assert "по замеру ~6 ложных в сутки; строже 4 (~1), мягче 2 (~11)" in text


@pytest.mark.parametrize(
    "level, consequence",
    [
        (0, "на каждую новость"),
        (5, "не уйдут никогда"),
    ],
)
def test_a_threshold_outside_one_to_four_is_called_out(panel, monkeypatch, level, consequence):
    """
    Шкала порога — 1..4 явно. В IMPORTANCE_SCALE есть уровень 0 («не про
    нас»), и проверка «есть ли такой уровень на шкале важности» пропустила бы
    порог 0 как допустимый. А последствия у двух краёв противоположные: выше
    четвёртого не уйдёт ничего, ниже первого — всё подряд.
    """
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", True)
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", level)
    text = panel(rows=[_news("https://a.test/1")])
    assert "вне шкалы 1–4" in text
    assert consequence in text


def test_night_mode_says_what_actually_goes_silent(panel, monkeypatch):
    """
    «🌙 Ночной режим» читалось как «бот спит», и владелец решал, что жать
    кнопку бесполезно. Молчит только автодайджест.
    """
    monkeypatch.setattr(digest_module.DigestService, "is_night_mode", lambda self: True)
    text = panel(rows=[_news("https://a.test/1")])
    assert "алерты идут" in text
    assert "принудительно" in text


def test_the_training_gate_counts_blind_marks_only(panel):
    """
    Ворота P-17 считаются только по слепым оценкам.

    Кнопки стоят лишь под тем, что правила уже назвали важным, и их «важно»
    приближали к порогу модель, которой на уровнях 1–2 учиться не на чем. 79
    кнопочных «важно» и одна слепая — это «1/80», а не «80/80». Кнопочные
    показываются отдельной строкой, без ворот.
    """
    from app.services import feedback, survey
    from app.services.importance import MIN_EXAMPLES, MIN_POSITIVES

    for i in range(79):
        assert feedback.record(
            "Championat",
            f"https://a.test/button-{i}",
            "Зенит подписал контракт",
            True,
            origin="alert",
            level=4,
        )
    blind = survey.Card(
        id=1,
        url="https://a.test/blind",
        title="Зенит провёл тренировку",
        source="Championat",
        level=1,
        dt_pub_utc=time.time(),
        dt_detect_utc=time.time(),
    )
    assert survey.record_once(blind, "important") == "written"

    text = panel(rows=[_news("https://a.test/1")])
    gate = [line for line in text.split("\n") if "Вслепую" in line]
    buttons = [line for line in text.split("\n") if "Под алертами" in line]
    assert len(gate) == 1, f"нет строки слепых ворот:\n{text}"
    assert len(buttons) == 1, f"нет строки кнопочных оценок:\n{text}"
    assert f"1/{MIN_EXAMPLES}" in gate[0] and f"1/{MIN_POSITIVES}" in gate[0], gate[0]
    assert "79" in buttons[0], buttons[0]
    assert f"/{MIN_EXAMPLES}" not in buttons[0] and f"/{MIN_POSITIVES}" not in buttons[0], (
        f"кнопочные оценки снова показаны прогрессом к обучению: {buttons[0]}"
    )
    assert f"{MIN_POSITIVES}/{MIN_POSITIVES}" not in text


def test_the_dictionary_drift_line_appears_only_when_it_matters(panel):
    """
    Раньше рядом печаталось «Релевантных Зениту», почти всегда копия строки
    выше. Разница появляется только после правки словарей — её и показываем.
    """
    clean = panel(rows=[_news("https://a.test/1")])
    assert "По текущему словарю выпало" not in clean

    drifted = panel(
        rows=[
            _news("https://a.test/3"),
            _news("https://a.test/4", title="Соболенко вышла в полуфинал US Open"),
        ]
    )
    assert "По текущему словарю выпало: 1" in drifted


def test_lifetime_counters_are_gone(panel):
    """Монотонно растущее число не меняло ничьё поведение ни разу."""
    text = panel(
        rows=[_news("https://a.test/1")],
        history=[DigestHistory(items_count=3, dt_created=time.time())],
    )
    assert "Всего новостей" not in text
    assert "Дайджестов отправлено" not in text


def test_the_last_digest_says_how_long_ago(panel):
    """Абсолютная метка требовала помнить окно и вычитать в уме."""
    text = panel(
        rows=[_news("https://a.test/1")],
        history=[DigestHistory(items_count=3, dt_created=time.time() - 9000)],
    )
    assert "2 ч 30 мин назад" in text


# ---------- необратимая кнопка ----------


class _FakeMessage:
    def __init__(self):
        self.answers = []
        self.edits = []
        self.keyboards = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)
        self.keyboards.append(kwargs.get("reply_markup"))

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


class _FakeCallback:
    def __init__(self):
        self.from_user = type("U", (), {"id": 1})()
        self.message = _FakeMessage()
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


def test_publishing_the_digest_asks_first(run_with_db, monkeypatch):
    """
    Публикация необратима так же, как удаление: сообщение из канала не вынуть,
    а очередь съедена. Подтверждение для чистки написали именно из-за
    соседства кнопок — эта стояла прямо над ней и уходила с одного тапа.
    """
    published = []

    async def must_not_run(self, force=False):
        published.append(force)
        return digest_module.DigestOutcome.SENT

    monkeypatch.setattr(digest_module.DigestService, "generate_digest", must_not_run)

    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        async with maker() as session:
            session.add(_news("https://a.test/1"))
            await session.commit()
        callback = _FakeCallback()
        await admin_module.cb_force_digest(callback)
        return callback

    callback = run_with_db(scenario)
    assert published == [], "первое нажатие не должно ничего публиковать"
    assert "уйдёт новостей: <b>1</b>" in callback.message.answers[-1], (
        "владелец должен видеть, что именно улетит"
    )
    assert callback.message.keyboards[-1] is not None, "нужны кнопки подтверждения"


def test_an_empty_queue_is_not_worth_a_question(run_with_db, monkeypatch):
    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        callback = _FakeCallback()
        await admin_module.cb_force_digest(callback)
        return callback

    callback = run_with_db(scenario)
    assert "Нет новых новостей" in callback.message.answers[-1]
    assert callback.message.keyboards[-1] is None


def test_the_confirmation_disarms_itself(panel, monkeypatch):
    """Иначе подтверждение нажимается второй раз и в канал уходят два выпуска."""

    async def sent(self, force=False):
        return digest_module.DigestOutcome.SENT

    monkeypatch.setattr(digest_module.DigestService, "generate_digest", sent)
    callback = _FakeCallback()
    asyncio.run(admin_module.cb_digest_confirmed(callback))
    assert callback.message.edits, "клавиатура подтверждения должна сниматься"


def test_cancelling_publishes_nothing(monkeypatch):
    published = []

    async def must_not_run(self, force=False):
        published.append(force)

    monkeypatch.setattr(digest_module.DigestService, "generate_digest", must_not_run)
    callback = _FakeCallback()
    asyncio.run(admin_module.cb_digest_cancelled(callback))
    assert published == []
    assert "отменена" in callback.message.edits[-1]


# ---------- вспомогательное ----------


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (10, "только что"),
        (300, "5 мин назад"),
        (3600, "1 ч назад"),
        (9000, "2 ч 30 мин назад"),
        (86400, "1 день назад"),
        (3 * 86400, "3 дня назад"),
        (10 * 86400, "10 дней назад"),
    ],
)
def test_human_ago(seconds, expected):
    assert human_ago(seconds) == expected


def test_human_ago_survives_a_clock_jump():
    """
    Часы могут уехать назад — «минус две минуты назад» в панели не нужно.
    Отдельной защиты это не требует, и тест фиксирует именно то, что её не
    надо добавлять: отрицательная величина и так короче минуты.
    """
    assert human_ago(-120) == "только что"
    assert human_ago(-86400) == "только что"


def test_the_panel_survives_an_empty_database(panel):
    text = panel()
    assert "Панель администратора" in text
    assert "Найдено о «Зените»: 0" in text


def test_the_keyboard_is_disarmed_before_the_digest_goes_out(monkeypatch):
    """
    Порядок и есть защита: снять кнопки ПОСЛЕ публикации значит оставить окно,
    в котором подтверждение нажимается второй раз и в канал уходят два выпуска.
    Прежний тест проверял только что правка была, а не что она была раньше.
    """
    seen = {}

    async def publish(self, force=False):
        seen["edits_at_publish"] = list(callback.message.edits)
        return digest_module.DigestOutcome.SENT

    monkeypatch.setattr(digest_module.DigestService, "generate_digest", publish)
    callback = _FakeCallback()
    asyncio.run(admin_module.cb_digest_confirmed(callback))

    assert seen["edits_at_publish"], "к моменту публикации клавиатура должна быть снята"


def test_the_day_score_reaches_the_panel(panel, monkeypatch, tmp_path):
    """Строку «Оценка дня» не проверял ни один тест — её можно было убрать молча."""
    from app.services import daily_review

    monkeypatch.setattr(daily_review, "REVIEW_PATH", tmp_path / "daily-review.jsonl")
    daily_review.record_card("2026-09-12", 1, chat_id=-100, data={"found": 3})
    daily_review.record_score("2026-09-12", 8, user_id=1)

    text = panel(rows=[_news("https://a.test/1")])
    assert "Оценка дня:</b> 8/10" in text


def test_the_next_digest_line_names_a_job_that_exists(panel, monkeypatch):
    """
    Строка «Следующий» берёт время у планировщика по id. Опечатка в id делала
    её молча пустой, и ни один тест этого не замечал.
    """
    import datetime as dt

    class _Job:
        next_run_time = dt.datetime(2026, 9, 12, 16, 30, tzinfo=dt.timezone.utc)

    asked = {}

    def get_job(job_id):
        asked["id"] = job_id
        return _Job()

    monkeypatch.setattr(scheduler_module.scheduler, "get_job", get_job)
    text = panel(rows=[_news("https://a.test/1")])
    assert asked["id"] == "digest", "в планировщике джоба дайджеста зовётся digest"
    assert "Следующий: 19:30" in text, "время показывается в поясе канала"


def test_a_threshold_outside_the_scale_is_called_out(panel, monkeypatch):
    """При пороге 5 строка «строже 4» указывала на более мягкое значение."""
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", True)
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", 5)
    text = panel(rows=[_news("https://a.test/1")])
    assert "вне шкалы" in text
    assert "строже 4" not in text


def test_the_panel_and_the_digest_see_the_same_queue(run_with_db, monkeypatch):
    """
    Панель обязана считать ровно то множество, которое отправит дайджест.

    Предикат «ждёт отправки в текущем окне» был написан руками в четырёх местах,
    и совпадение держалось на том, что четыре копии одинаковы. Расхождение уже
    случалось: панель показывала 44 там, где в канал уходила одна новость.

    Тест сравнивает не числа с константой, а два множества между собой — так он
    ловит расхождение, каким бы оно ни было.
    """
    import time as _time

    from app.core.database import NewsItem as _NewsItem
    from app.services import digest as digest_module

    now = _time.time()
    window = digest_module.DigestService.WINDOW_HOURS * 3600

    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        monkeypatch.setattr(digest_module, "async_session", maker)
        async with maker() as session:
            for n, age in enumerate(
                [0, 60, window / 2, window - 60, window + 60, window * 2, window * 10]
            ):
                session.add(
                    _NewsItem(
                        url=f"https://a.test/{n}",
                        source="Championat",
                        title="Зенит провёл открытую тренировку",
                        dt_pub_utc=now - age,
                        dt_detect_utc=now - age,
                        in_digest=False,
                    )
                )
            # Уже отправленная — её не должен видеть никто.
            session.add(
                _NewsItem(
                    url="https://a.test/sent",
                    source="Championat",
                    title="Зенит провёл открытую тренировку",
                    dt_pub_utc=now,
                    dt_detect_utc=now,
                    in_digest=True,
                )
            )
            await session.commit()

        panel_text = (await admin_module.build_admin_panel())[0]
        by_button = await admin_module._pending_in_window()
        picked = await digest_module.DigestService()._pending_items()
        return panel_text, by_button, len(picked)

    panel_text, by_button, by_digest = run_with_db(scenario)
    line = [row for row in panel_text.split("\n") if "Ждут отправки" in row]
    assert line, f"в панели нет строки очереди: {panel_text}"
    by_panel = int(line[0].split(":")[-1].strip())

    assert by_panel == by_digest, f"панель показывает {by_panel}, а дайджест возьмёт {by_digest}"
    assert by_button == by_digest, f"кнопка обещает {by_button}, а дайджест возьмёт {by_digest}"


def test_an_unreadable_blind_journal_costs_one_line_not_the_panel(panel):
    """
    Журнал разметки не читается — в панели одна строка об этом, а не отказ.

    Журнал по замыслу бросает на нечитаемом файле: пустой ответ выдал бы уже
    оценённое заново. Но панель — это ещё и здоровье источников, очередь и
    кнопки дайджеста и чистки; терять их из-за журнала разметки несоразмерно.
    Каталог с именем журнала glob находит, а прочитать его нельзя.
    """
    from app.services import feedback

    (feedback.FEEDBACK_DIR / "survey-2026-10-05.jsonl").mkdir(parents=True)
    text = panel(rows=[_news("https://a.test/1")])

    assert "Найдено о «Зените»" in text, f"панель не собралась:\n{text}"
    blind = [line for line in text.split("\n") if "Вслепую" in line]
    assert len(blind) == 1 and "не читается" in blind[0], text
    assert any("Под алертами" in line for line in text.split("\n")), text


def test_chatid_tells_an_admin_where_alerts_can_go(monkeypatch):
    """
    ID обычной группы не узнать ни из ссылки-приглашения, ни из меню
    сообщения: ссылок на сообщения у неё нет. Команда отвечает админу ID той
    беседы, где её написали, — значение для ALERT_CHAT_ID. Постороннему —
    ничего, как и /admin.
    """
    import asyncio

    class _Chat:
        id = -4012345678

    class _User:
        def __init__(self, user_id):
            self.id = user_id

    class _Msg:
        def __init__(self, user_id):
            self.from_user = _User(user_id)
            self.chat = _Chat()
            self.sent = []

        async def answer(self, text, **kwargs):
            self.sent.append(text)

    own, stranger = _Msg(1), _Msg(999)
    asyncio.run(admin_module.cmd_chatid(own))
    asyncio.run(admin_module.cmd_chatid(stranger))
    assert len(own.sent) == 1 and "ALERT_CHAT_ID=-4012345678" in own.sent[0], own.sent
    assert stranger.sent == []
