"""
Тревога владельцу о молчащем источнике.

10–11 октября 2026 SportsRu (весь sports.ru отвечал 502/504) и Sportsdaily
(лента замёрзла у них) пролежали около 18 часов, и этого никто не заметил:
внешнему сторожу хватало четырёх живых источников из шести, а счётчик пустых
опросов не видит ленту, которая исправно отдаёт 27 давно виденных карточек.

Сигнал один: «нет НОВЫХ адресов N дневных часов», ночь 00:00–07:00 не
копится. Пороги — с настоящих классов парсеров: это замер, и тест обязан
краснеть, если его поменяют. Моменты пауз — из замера по корпусу, см.
docs/BASELINE.md, «Молчащий источник».

Время передаётся через now=. Бот — записывающий двойник поверх падающего из
конфтеста; пути состояния и журнала конфтест уже увёл в песочницу.
"""

import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core.config import settings
from app.services import scheduler, source_watch
from app.services.parser.championat import ChampionatParser
from app.services.parser.sovsport import SovsportParser
from app.services.parser.sport24 import Sport24Parser
from app.services.parser.sportexpress import SportExpressParser
from app.services.parser.sportsdaily import SportsdailyParser
from app.services.parser.sportsru import SportsRuParser

MSK = ZoneInfo("Europe/Moscow")


def at(day, hour, minute=0, month=10):
    """Момент по Москве в 2026 году как unix-время."""
    return datetime(2026, month, day, hour, minute, tzinfo=MSK).timestamp()


def card(url, published):
    """Элемент выдачи в той форме, в какой его отдаёт poll()."""
    dt = None if published is None else datetime.fromtimestamp(published, timezone.utc)
    return (url, "Заголовок карточки", dt)


def ticks(start, end, minutes=5):
    """Опросы от start до end включительно с шагом в minutes."""
    t = start
    while t <= end:
        yield t
        t += minutes * 60


@dataclass
class Sent:
    chat_id: int
    text: str
    kwargs: dict
    at: float

    @property
    def kind(self):
        if " молчит:" in self.text:
            return "alarm"
        if " вернулся:" in self.text:
            return "back"
        return "other"


@dataclass
class _Bot:
    """Двойник бота: помнит каждую попытку, первые `failures` отправок роняет."""

    failures: int = 0
    attempts: int = 0
    clock: float = 0.0
    sent: list = field(default_factory=list)

    async def send_message(self, chat_id, text, **kwargs):
        self.attempts += 1
        if self.failures:
            self.failures -= 1
            raise RuntimeError("Telegram не ответил")
        self.sent.append(Sent(chat_id, text, kwargs, self.clock))


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    monkeypatch.setattr(settings, "TZ", "Europe/Moscow")
    monkeypatch.setattr(settings, "NOTICE_PREFIX", "")
    double = _Bot()
    monkeypatch.setattr(source_watch, "bot", double)
    return double


@pytest.fixture(autouse=True)
def _own_empty_poll_counter(monkeypatch):
    """Опросы через run_parser копят счётчик пустых опросов в модуле."""
    monkeypatch.setattr(scheduler, "_empty_polls", Counter())


def play(bot, polls):
    """Прогнать опросы по порядку: (источник, выдача, порог, момент)."""

    async def main():
        for source, items, hours, now in polls:
            bot.clock = now
            await source_watch.observe(source, items, hours, now=now)

    asyncio.run(main())


def state():
    """Состояние на диске; нет файла или он битый — пустой словарь."""
    try:
        return json.loads(source_watch.PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


SR = "https://www.sports.ru/football/{}.html"
SD = "https://www.sportsdaily.ru/football/news-{}"

# Замёрзшая страница Sportsdaily 11.10: 27 карточек, все уже виденные.
FROZEN = [card(SD.format(i), at(10, 23, 30) - i * 600) for i in range(27)]


# ---------- часы без ночи ----------


def test_counted_hours_skips_the_night():
    hours = source_watch.counted_hours
    assert hours(at(9, 23, 0), at(10, 8, 45)) == pytest.approx(2.75)
    assert hours(at(11, 1, 59), at(11, 10, 0)) == pytest.approx(3.0)
    assert hours(at(10, 23, 30), at(11, 11, 30)) == pytest.approx(5.0)
    # Через две ночи: 2 ч вечера 09.10, 17 ч дня 10.10 и 2 ч утра 11.10.
    assert hours(at(9, 22, 0), at(11, 9, 0)) == pytest.approx(21.0)
    assert hours(at(11, 1, 0), at(11, 6, 0)) == pytest.approx(0.0)


# ---------- обе формы аварии 10–11.10 ----------


def test_dead_feed_alarms_at_ten(bot):
    """
    SportsRu: последний новый адрес в 01:59, дальше 502 — пустая выдача.

    Ночью тишина не копится, поэтому порог в 3 ч истекает в 10:00, а не в
    04:59. Тревога одна, без напоминаний.
    """
    hours = SportsRuParser.SILENCE_HOURS
    polls = [("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59))]
    polls += [("SportsRu", [], hours, t) for t in ticks(at(11, 2, 0), at(11, 14, 0))]
    play(bot, polls)

    assert [m.at for m in bot.sent] == [at(11, 10, 0)], (
        f"ждали одну тревогу в 10:00, пришло в "
        f"{[datetime.fromtimestamp(m.at, MSK).strftime('%H:%M') for m in bot.sent]}"
    )
    alarm = bot.sent[0]
    assert alarm.chat_id == 42
    assert alarm.text.startswith("SportsRu молчит")
    assert "с 11.10 01:59" in alarm.text
    assert "не вернул ни одного материала" in alarm.text
    assert "уже виденные" not in alarm.text


def test_frozen_listing_alarms_at_the_measured_moment(bot):
    """
    Sportsdaily: замёрзшая лента отдаёт 27 давно виденных карточек вперемешку
    с пустыми ответами. Для счётчика пустых опросов она здорова.

    Последний новый адрес — 10.10 в 23:30, порог 5 дневных часов: тревога в
    11:30, а не около 18 ч спустя, как было на деле.
    """
    hours = SportsdailyParser.SILENCE_HOURS
    polls = [("Sportsdaily", FROZEN, hours, at(10, 23, 30))]
    for t in ticks(at(10, 23, 40), at(11, 14, 0), 10):
        # В :10 и :40 — пусто или 159 байт ошибки, в остальное время — та же лента.
        empty = datetime.fromtimestamp(t, MSK).minute in (10, 40)
        polls.append(("Sportsdaily", [] if empty else FROZEN, hours, t))
    play(bot, polls)

    assert [m.at for m in bot.sent] == [at(11, 11, 30)], (
        f"ждали одну тревогу в 11:30, пришло в "
        f"{[datetime.fromtimestamp(m.at, MSK).strftime('%d.%m %H:%M') for m in bot.sent]}"
    )
    alarm = bot.sent[0]
    assert alarm.chat_id == 42
    assert alarm.text.startswith("Sportsdaily молчит")
    assert "с 10.10 23:30" in alarm.text
    assert "27" in alarm.text and "уже виденные" in alarm.text


# ---------- законные паузы ----------

WORST_PAUSES = [
    # Худшие дневные паузы октября по моментам обнаружения (det).
    ("Championat", ChampionatParser, (3, 7, 24), (3, 9, 15)),  # сб, 1.84 ч днём
    ("Championat", ChampionatParser, (4, 5, 6), (4, 7, 26)),  # вс, через утро
    ("SportsRu", SportsRuParser, (8, 1, 3), (8, 7, 40)),  # чт, 6.62 ч по часам
    ("SportExpress", SportExpressParser, (4, 7, 36), (4, 10, 0)),  # вс, 2.42 ч днём
    ("Sportsdaily", SportsdailyParser, (9, 23, 0), (10, 8, 45)),  # пт–сб, 9.74 ч по часам
    ("Sovsport", SovsportParser, (5, 23, 59), (6, 10, 56)),  # пн–вт, 10.94 ч по часам
    ("Sovsport", SovsportParser, (6, 13, 34), (6, 17, 37)),  # вт, 4.05 ч днём
]


@pytest.mark.parametrize(
    "source, parser, start, end",
    WORST_PAUSES,
    ids=[f"{p[0]}-{p[2][0]:02}.10-{p[2][1]:02}h" for p in WORST_PAUSES],
)
def test_worst_measured_pauses_stay_silent(bot, source, parser, start, end):
    """
    Самые длинные законные паузы корпуса не будят владельца, и возврат после
    них не шлёт «вернулся»: тревоги не было.
    """
    hours = parser.SILENCE_HOURS
    t0, t1 = at(*start), at(*end)
    old = card(f"https://example.com/{source}/old", t0)
    polls = [(source, [old], hours, t0)]
    polls += [(source, [old], hours, t) for t in ticks(t0 + 300, t1 - 1)]
    polls.append((source, [old, card(f"https://example.com/{source}/new", t1)], hours, t1))
    play(bot, polls)

    assert bot.sent == [], f"{source}: законная пауза разбудила владельца: {bot.sent}"
    # Контроль: источник действительно охранялся, иначе тишина ничего не доказывает.
    assert state().get(source, {}).get("last_new_at") == t1


# ---------- возврат ----------


def test_back_message_once_and_silent(bot):
    """
    «Вернулся» приходит один раз, без звука, с началом тишины в тексте. Новая
    тишина после возврата снова может поднять тревогу.
    """
    hours = SportsdailyParser.SILENCE_HOURS
    a, b, c, d = (card(SD.format(n), at(10, 23, 30)) for n in "abcd")
    polls = [("Sportsdaily", [a], hours, at(10, 23, 30))]
    polls += [("Sportsdaily", [a], hours, t) for t in ticks(at(10, 23, 35), at(11, 11, 55))]
    polls += [
        ("Sportsdaily", [a, b], hours, at(11, 12, 0)),
        ("Sportsdaily", [a, b, c], hours, at(11, 12, 5)),
        ("Sportsdaily", [a, b, c, d], hours, at(11, 12, 10)),
    ]
    polls += [("Sportsdaily", [a, b, c, d], hours, t) for t in ticks(at(11, 12, 15), at(11, 18, 0))]
    play(bot, polls)

    assert [(m.kind, m.at) for m in bot.sent] == [
        ("alarm", at(11, 11, 30)),
        ("back", at(11, 12, 0)),
        ("alarm", at(11, 17, 10)),
    ]
    alarm, back, _ = bot.sent
    assert back.kwargs.get("disable_notification") is True, "возврат обязан прийти без звука"
    assert alarm.kwargs.get("disable_notification") is not True, "тревога обязана прийти со звуком"
    assert back.text.startswith("Sportsdaily вернулся")
    assert "с 10.10 23:30" in back.text


# ---------- доставка ----------


def test_alarm_is_marked_only_after_delivery(bot, caplog):
    """
    Сорвавшаяся тревога не помечается доставленной и повторяется не раньше
    чем через 15 мин. Без отсрочки постоянная ошибка (Forbidden от админа, не
    нажимавшего /start) писала бы ERROR каждую минуту.
    """
    hours = SportsRuParser.SILENCE_HOURS
    bot.failures = 1
    with caplog.at_level(logging.ERROR, logger="SourceWatch"):
        play(
            bot,
            [
                ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
                ("SportsRu", [], hours, at(11, 10, 0)),
            ],
        )
    assert bot.attempts == 1 and bot.sent == []
    assert any(r.levelno >= logging.ERROR for r in caplog.records), "сбой отправки не в логе"
    entry = state().get("SportsRu")
    assert entry is not None and entry["alarmed"] is None, (
        "недоставленная тревога помечена доставленной"
    )

    play(bot, [("SportsRu", [], hours, at(11, 10, 1)), ("SportsRu", [], hours, at(11, 10, 14))])
    assert bot.attempts == 1, "повтор раньше 15 мин"

    play(bot, [("SportsRu", [], hours, t) for t in ticks(at(11, 10, 15), at(11, 12, 0), 1)])
    assert bot.attempts == 2
    assert [(m.kind, m.at) for m in bot.sent] == [("alarm", at(11, 10, 15))]

    # Вариант: доставка сорвалась, а до повтора пришло новое. Владелец о
    # тишине не узнал — значит, и «вернулся» ему ни к чему.
    hours = SportExpressParser.SILENCE_HOURS
    bot.failures, bot.attempts, bot.sent = 1, 0, []
    se = "https://www.sport-express.ru/football/{}.html"
    play(
        bot,
        [("SportExpress", [card(se.format(1), at(11, 1, 0))], hours, at(11, 1, 0))]
        + [("SportExpress", [], hours, t) for t in ticks(at(11, 10, 30), at(11, 11, 5))]
        + [("SportExpress", [card(se.format(2), at(11, 11, 10))], hours, at(11, 11, 10))]
        + [("SportExpress", [], hours, t) for t in ticks(at(11, 11, 15), at(11, 13, 0))],
    )
    assert bot.attempts == 1, "контроль: тревога пыталась уйти в 11:00"
    assert bot.sent == [], f"тревога не дошла, а сообщения пришли: {bot.sent}"


def test_send_is_plain_and_bounded(bot):
    """
    parse_mode=None: у бота по умолчанию HTML, и `<` или `&` в тексте
    превратили бы отправку в постоянную ошибку. request_timeout=10: зависший
    Telegram держит опрос и его save_items не дольше 10 с на админа.
    """
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert len(bot.sent) == 1
    kwargs = bot.sent[0].kwargs
    assert "parse_mode" in kwargs and kwargs["parse_mode"] is None
    assert kwargs.get("request_timeout") == 10
    assert kwargs.get("disable_web_page_preview") is True


def test_the_test_bot_marks_its_notices(bot, monkeypatch):
    """
    На тестовом боте каждое сообщение начинается с «[ТЕСТ] ». Тревога,
    пришедшая в мессенджер, неотличима от настоящей.
    """
    monkeypatch.setattr(settings, "NOTICE_PREFIX", "[ТЕСТ] ")
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert len(bot.sent) == 1
    assert bot.sent[0].text.startswith("[ТЕСТ] SportsRu молчит")


# ---------- рестарты ----------


def test_restart_keeps_timer_and_memory(bot):
    """
    Рестарт посреди аварии не обнуляет таймер, не забывает виденное и не
    повторяет уже доставленную тревогу.
    """
    hours = SportsdailyParser.SILENCE_HOURS
    a = card(SD.format("a"), at(11, 12, 0))
    play(bot, [("Sportsdaily", [a], hours, at(11, 12, 0))])
    source_watch.reset()
    play(bot, [("Sportsdaily", [a], hours, at(11, 17, 0))])
    assert [m.kind for m in bot.sent] == ["alarm"]
    source_watch.reset()
    play(bot, [("Sportsdaily", [a], hours, at(11, 18, 0))])
    assert [m.kind for m in bot.sent] == ["alarm"], "после рестарта тревога пришла второй раз"


def test_bot_downtime_is_not_an_alarm(bot):
    """
    Бот стоял десять часов. Первый опрос после старта видит всё, что вышло
    за простой, и сбрасывает таймер — ложной тревоги «10 ч» нет.
    """
    a, b = SR.format(1), SR.format(2)
    source_watch.PATH.write_text(
        json.dumps(
            {
                "SportsRu": {
                    "last_new_at": at(11, 10, 0),
                    "alarmed": None,
                    "seen": {a: at(11, 10, 0)},
                }
            }
        ),
        encoding="utf-8",
    )
    source_watch.reset()
    play(
        bot,
        [
            (
                "SportsRu",
                [card(a, at(11, 10, 0)), card(b, at(11, 19, 30))],
                SportsRuParser.SILENCE_HOURS,
                at(11, 20, 0),
            )
        ],
    )
    assert bot.sent == []
    assert state().get("SportsRu", {}).get("last_new_at") == at(11, 20, 0)


def test_source_dead_from_the_first_poll(bot):
    """Файла нет, источник мёртв с первого опроса: таймер идёт от этого опроса."""
    hours = SportsRuParser.SILENCE_HOURS
    play(bot, [("SportsRu", [], hours, t) for t in (at(11, 9, 0), at(11, 10, 0), at(11, 11, 59))])
    assert bot.sent == []
    play(bot, [("SportsRu", [], hours, at(11, 12, 0))])
    assert [(m.kind, m.at) for m in bot.sent] == [("alarm", at(11, 12, 0))]


def test_a_broken_state_file_starts_over(bot, caplog):
    """Битый файл — пустое состояние и WARNING, а не упавший опрос."""
    source_watch.PATH.write_text("{ это не json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="SourceWatch"):
        play(
            bot,
            [
                (
                    "SportsRu",
                    [card(SR.format(1), at(11, 12, 0))],
                    SportsRuParser.SILENCE_HOURS,
                    at(11, 12, 0),
                )
            ],
        )
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert state().get("SportsRu", {}).get("last_new_at") == at(11, 12, 0)


def test_memory_is_flushed_hourly_while_nothing_changes(bot):
    """
    Если замолчат все источники, файл без часовой записи не обновлялся бы, и
    после рестарта через 48 ч замёрзшие карточки «забылись» бы — ложный
    «вернулся».
    """
    a = card(SR.format(1), at(11, 12, 0))
    hours = SportsRuParser.SILENCE_HOURS
    play(bot, [("SportsRu", [a], hours, t) for t in ticks(at(11, 12, 0), at(11, 13, 5))])
    seen = state().get("SportsRu", {}).get("seen", {})
    assert seen.get(SR.format(1), 0) >= at(11, 13, 0), "память не сброшена на диск за час"


# ---------- что не охраняется и что не новое ----------


def test_sport24_is_not_guarded(bot):
    """Норма Sport24 — 37.7 ч тишины: охранять его значит будить впустую."""
    polls = []
    for t in ticks(at(10, 0, 0), at(11, 16, 0), 60):
        polls.append(("Sport24", [], Sport24Parser.SILENCE_HOURS, t))
        polls.append(("SportsRu", [], SportsRuParser.SILENCE_HOURS, t))
    play(bot, polls)

    assert [m.text.split()[0] for m in bot.sent] == ["SportsRu"], (
        "контроль SportsRu обязан поднять одну тревогу, Sport24 — ни одной"
    )
    assert "Sport24" not in state()


@pytest.mark.parametrize(
    "source, parser, dated",
    [
        ("Sportsdaily", SportsdailyParser, True),  # sportsdaily.poll ставит now()
        ("Sovsport", SovsportParser, False),  # карточка Sovsport без даты
    ],
    ids=["sportsdaily-now", "sovsport-none"],
)
def test_evergreen_undated_card_never_becomes_new(bot, source, parser, dated):
    """
    Вечная карточка в замёрзшей ленте свежа всегда: у Sportsdaily ей ставится
    now(), у Sovsport даты нет вовсе. Память забывает адрес через 48 ч после
    ПОСЛЕДНЕГО появления, а не первого, иначе через двое суток карточка
    стала бы «новой» и прислала бы ложный «вернулся».
    """
    url = f"https://example.com/{source}/transfers-table"
    hours = parser.SILENCE_HOURS
    start = at(10, 23, 0)
    polls = [
        (source, [card(url, t if dated else None)], hours, t)
        for t in ticks(start, start + 66 * 3600, 60)
    ]
    play(bot, polls)
    assert [m.kind for m in bot.sent] == ["alarm"]


def test_stale_item_is_not_new(bot):
    """Впервые увиденный материал суточной давности тишину не прерывает."""
    hours = SportsRuParser.SILENCE_HOURS
    a = card(SR.format(1), at(11, 7, 0))
    stale = card(SR.format("old"), at(11, 8, 0) - 30 * 3600)
    polls = [("SportsRu", [a], hours, t) for t in ticks(at(11, 7, 0), at(11, 7, 55))]
    polls += [("SportsRu", [a, stale], hours, t) for t in ticks(at(11, 8, 0), at(11, 11, 30))]
    play(bot, polls)
    assert [(m.kind, m.at) for m in bot.sent] == [("alarm", at(11, 10, 0))]


def test_other_silent_sources_are_named(bot):
    """Если молчат почти все — дело вероятнее в нашем сервере, а не в сайтах."""
    polls = [
        (at(10, 23, 30), "Sportsdaily", FROZEN, SportsdailyParser.SILENCE_HOURS),
        (
            at(11, 1, 59),
            "SportsRu",
            [card(SR.format(1), at(11, 1, 59))],
            SportsRuParser.SILENCE_HOURS,
        ),
    ]
    polls += [
        (t, "Sportsdaily", FROZEN, SportsdailyParser.SILENCE_HOURS)
        for t in ticks(at(10, 23, 40), at(11, 12, 0), 10)
    ]
    polls += [
        (t, "SportsRu", [], SportsRuParser.SILENCE_HOURS)
        for t in ticks(at(11, 2, 0), at(11, 12, 0), 10)
    ]
    polls.sort(key=lambda p: p[0])
    play(bot, [(source, items, hours, t) for t, source, items, hours in polls])

    assert [(m.text.split()[0], m.at) for m in bot.sent] == [
        ("SportsRu", at(11, 10, 0)),
        ("Sportsdaily", at(11, 11, 30)),
    ]
    first, second = bot.sent
    assert "Молчат и" not in first.text
    assert "Молчат и: SportsRu (с 01:59)" in second.text


def test_no_admins_no_watch(bot, monkeypatch):
    """Пустой ADMIN_IDS выключает функцию: ни состояния, ни отправок."""
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "")
    hours = SportsRuParser.SILENCE_HOURS
    play(bot, [("SportsRu", [], hours, t) for t in ticks(at(11, 9, 0), at(11, 14, 0), 30)])
    assert not source_watch.PATH.exists()
    assert bot.attempts == 0
    assert source_watch.alarmed() == set()

    # Контроль: с админом тот же опрос ведёт состояние.
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    play(bot, [("SportsRu", [], hours, at(11, 14, 5))])
    assert source_watch.PATH.exists()


# ---------- журнал пауз ----------


def test_pause_journal_records_detection_moments(bot):
    """
    Пауза от 1 ч, закрытая новым адресом, пишется в журнал с моментами
    обнаружения. Паузу, внутри которой стартовал процесс, пересчёт около
    11.11 исключит — для этого restart_inside.
    """
    hours = SportsRuParser.SILENCE_HOURS
    a, b, c, d = (card(SR.format(n), at(11, 12, 0)) for n in "abcd")
    polls = [("SportsRu", [a], hours, at(11, 12, 0))]
    polls += [("SportsRu", [a], hours, t) for t in ticks(at(11, 12, 5), at(11, 12, 25))]
    polls += [("SportsRu", [a, b], hours, at(11, 12, 30))]  # пауза 30 мин — не пишется
    polls += [("SportsRu", [a, b], hours, t) for t in ticks(at(11, 12, 35), at(11, 14, 25))]
    polls += [("SportsRu", [a, b, c], hours, at(11, 14, 30))]  # пауза 2 ч
    play(bot, polls)
    source_watch.reset()  # процесс стартует в 15:30
    play(
        bot,
        [
            ("SportsRu", [a, b, c], hours, at(11, 15, 30)),
            ("SportsRu", [a, b, c, d], hours, at(11, 16, 30)),
        ],
    )  # пауза 2 ч через рестарт

    journal = source_watch.JOURNAL
    lines = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    rows = [json.loads(line) for line in lines]
    pauses = [r for r in rows if r.get("event") == "pause"]
    assert len(pauses) == 2, f"ждали две паузы, в журнале: {rows}"
    first, second = pauses
    assert first["source"] == "SportsRu"
    assert datetime.fromisoformat(first["from"]).timestamp() == at(11, 12, 30)
    assert datetime.fromisoformat(first["to"]).timestamp() == at(11, 14, 30)
    assert first["hours"] == pytest.approx(2.0)
    assert first["counted"] == pytest.approx(2.0)
    assert first["restart_inside"] is False
    assert datetime.fromisoformat(second["from"]).timestamp() == at(11, 14, 30)
    assert second["restart_inside"] is True


# ---------- подключение к опросу ----------


def test_poll_feeds_the_watch_before_saving(monkeypatch):
    """
    Здоровье источника не зависит от базы. Выдача уходит сторожу ДО
    сохранения: иначе save_items, бросающий исключение, ослеплял бы сторожа
    на всё время сбоя базы. Само исключение сохранения идёт наружу как раньше.
    """
    calls = []

    async def fake_observe(source, items, hours, now=None):
        calls.append(("observe", source, items, hours))

    monkeypatch.setattr(source_watch, "observe", fake_observe)
    items = [("https://a.test/1", "Заголовок", None)]

    class _Parser:
        SILENCE_HOURS = 3

        async def poll(self):
            return list(items)

        async def save_items(self, source, got):
            calls.append(("save", source))
            raise RuntimeError("база недоступна")

    with pytest.raises(RuntimeError, match="база недоступна"):
        asyncio.run(scheduler.run_parser(_Parser, "Probe"))
    assert calls == [("observe", "Probe", items, 3), ("save", "Probe")]


def test_watch_never_breaks_the_poll(monkeypatch, tmp_path, caplog):
    """Сломанный сторож пишет ERROR, но опрос доходит до save_items."""

    class _Refusing:
        async def send_message(self, *args, **kwargs):
            raise RuntimeError("Telegram не ответил")

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    monkeypatch.setattr(source_watch, "bot", _Refusing())
    plain = tmp_path / "plain-file"
    plain.write_text("это файл, а не каталог", encoding="utf-8")
    monkeypatch.setattr(source_watch, "PATH", plain / "source_watch.json")
    monkeypatch.setattr(source_watch, "JOURNAL", plain / "source_watch.jsonl")
    saved = []

    class _Parser:
        SILENCE_HOURS = 3

        async def poll(self):
            return []

        async def save_items(self, source, items):
            saved.append(source)

    with caplog.at_level(logging.ERROR, logger="SourceWatch"):
        asyncio.run(scheduler.run_parser(_Parser, "Probe"))
    assert saved == ["Probe"]
    assert any(r.name == "SourceWatch" and r.levelno >= logging.ERROR for r in caplog.records), (
        "сломанный сторож промолчал"
    )


# ---------- правки по ревью ----------


def test_an_empty_first_poll_after_restart_does_not_count_the_downtime(bot):
    """
    Бот стоял пять часов, и первый опрос после старта пришёлся на разовый 502.

    Тишина считалась от последнего нового адреса вместе с простоем, и сразу
    после выкатки уходила тревога со звуком: «нового нет 5 ч». Простой — это
    не наблюдение. Пока после старта не было ни одного непустого опроса,
    отсчёт идёт от старта; дальше пустые опросы копят тишину как обычно.
    """
    a = SR.format(1)
    source_watch.PATH.write_text(
        json.dumps(
            {
                "SportsRu": {
                    "last_new_at": at(11, 12, 0),
                    "alarmed": None,
                    "seen": {a: at(11, 12, 0)},
                }
            }
        ),
        encoding="utf-8",
    )
    source_watch.reset()
    hours = SportsRuParser.SILENCE_HOURS
    play(bot, [("SportsRu", [], hours, t) for t in ticks(at(11, 17, 0), at(11, 19, 55))])
    assert bot.sent == [], "простой бота засчитан в тишину источника"
    play(bot, [("SportsRu", [], hours, at(11, 20, 0))])
    assert [(m.kind, m.at) for m in bot.sent] == [("alarm", at(11, 20, 0))], (
        "после старта три дневных часа пустых опросов — это уже авария"
    )


def test_a_frozen_listing_after_restart_still_counts_from_the_last_new(bot):
    """
    Обратная сторона правки: непустой ответ после старта, в котором всё уже
    виденное, — это наблюдение, что нового не было и за простой. Отсчёт —
    от последнего нового, как и было.
    """
    a = SD.format("a")
    source_watch.PATH.write_text(
        json.dumps(
            {
                "Sportsdaily": {
                    "last_new_at": at(11, 12, 0),
                    "alarmed": None,
                    "seen": {a: at(11, 12, 0)},
                }
            }
        ),
        encoding="utf-8",
    )
    source_watch.reset()
    play(
        bot,
        [("Sportsdaily", [card(a, at(11, 12, 0))], SportsdailyParser.SILENCE_HOURS, at(11, 17, 0))],
    )
    assert [m.kind for m in bot.sent] == ["alarm"]


def test_an_alarm_on_an_unwatched_source_does_not_hang_forever(bot):
    """
    Тревога доставлена, а источник потом выключили рубильником или сняли с
    охраны. «Вернулся» прийти не может — источник больше не наблюдается, и
    тревога висела вечно: ⚠️ в панели и «Молчат и» во всех будущих тревогах.
    Тревогой считается только то, за чем этот процесс действительно следит.
    """
    hours = SportsdailyParser.SILENCE_HOURS
    play(
        bot,
        [
            ("Sportsdaily", [card(SD.format("a"), at(11, 8, 0))], hours, at(11, 8, 0)),
            ("Sportsdaily", [], hours, at(11, 13, 0)),
        ],
    )
    assert [m.kind for m in bot.sent] == ["alarm"]
    assert source_watch.alarmed() == {"Sportsdaily"}

    source_watch.reset()  # рестарт: Sportsdaily выключен и больше не опрашивается
    sr = SportsRuParser.SILENCE_HOURS
    play(bot, [("SportsRu", [card(SR.format(1), at(11, 14, 0))], sr, at(11, 14, 0))])
    assert source_watch.alarmed() == set(), "тревога выключенного источника висит"
    play(bot, [("SportsRu", [], sr, at(11, 17, 0))])
    assert "Молчат и" not in bot.sent[-1].text, bot.sent[-1].text

    play(bot, [("Sportsdaily", [], None, at(11, 18, 0))])
    assert "Sportsdaily" not in state(), "снятый с охраны источник остался в файле"


def test_seen_addresses_are_forgotten_after_two_days(bot):
    """
    Адрес забывается через FORGET_AFTER после последнего появления. Без
    забывания файл растёт без предела (около 600 новых адресов в сутки), а
    после простоя дольше двух суток та же карточка уже не новая — хотя
    за это время она законно могла вернуться в выдачу.
    """
    hours = SportsRuParser.SILENCE_HOURS
    a, b, c = SR.format("a"), SR.format("b"), SR.format("c")
    t0 = at(9, 12, 0)
    play(bot, [("SportsRu", [card(a, t0)], hours, t0)])
    later = t0 + source_watch.FORGET_AFTER + 3600
    play(bot, [("SportsRu", [card(b, later)], hours, later)])
    assert a not in state()["SportsRu"]["seen"], "давно не виденный адрес не забыт"
    assert b in state()["SportsRu"]["seen"]
    back = later + 3600
    play(bot, [("SportsRu", [card(a, back), card(c, back - 7200)], hours, back)])
    assert state()["SportsRu"]["last_new_at"] == back


# Пороги из замера, docs/BASELINE.md «Молчащий источник». Литералами, а не
# с класса: ожидание, взятое из того же числа, которое проверяется, не
# покраснело бы ни на какой правке порога.
MEASURED_THRESHOLDS = [
    (ChampionatParser, 3),
    (SportsRuParser, 3),
    (SportExpressParser, 4),
    (SportsdailyParser, 5),
    (SovsportParser, 6),
]


@pytest.mark.parametrize("parser, expected_hours", MEASURED_THRESHOLDS)
def test_each_threshold_fires_exactly_on_time(bot, parser, expected_hours):
    """
    Пороги — замер: тест краснеет, если порог сдвинуть в ЛЮБУЮ сторону.

    Худшие паузы держат порог только снизу; поднять его они не мешают, и
    Sovsport с порогом 12 молча прислал бы тревогу к вечеру вместо обеда.
    Днём, без ночи посередине: последний новый в 08:00, дальше пусто каждую
    минуту — тревога ровно через SILENCE_HOURS.
    """
    source = parser.__name__.removesuffix("Parser")
    hours = parser.SILENCE_HOURS
    start = at(12, 8, 0)
    polls = [(source, [card(f"https://{source}.test/one", start)], hours, start)]
    polls += [(source, [], hours, t) for t in ticks(start + 60, start + 8 * 3600, 1)]
    play(bot, polls)
    due = start + expected_hours * 3600
    assert [m.at for m in bot.sent] == [due], (
        f"{source}: по замеру порог {expected_hours} ч — тревога ждалась в "
        f"{datetime.fromtimestamp(due, MSK):%H:%M}, у класса стоит {hours}"
    )


@pytest.mark.parametrize("raw", ["[ТЕСТ]", "[ТЕСТ] ", "[ТЕСТ]   "])
def test_the_prefix_is_separated_by_exactly_one_space(bot, monkeypatch, raw):
    """
    python-dotenv срезает хвостовой пробел у значения без кавычек, и
    «NOTICE_PREFIX=[ТЕСТ] » из .env.dev приходит как «[ТЕСТ]». Склейка
    «[ТЕСТ]SportsRu молчит» — то, что видел бы владелец. Разделитель ставит
    код, а не память о кавычках.
    """
    monkeypatch.setattr(settings, "NOTICE_PREFIX", raw)
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert bot.sent[0].text.startswith("[ТЕСТ] SportsRu молчит"), bot.sent[0].text


def test_one_admin_reached_is_a_delivery(bot, monkeypatch):
    """
    Удача — дошло хотя бы до одного админа. Второй админ не нажимал /start
    (Forbidden), и тревога не должна повторяться каждые 15 минут из-за него.
    """
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42,43")

    @dataclass
    class _Picky(_Bot):
        async def send_message(self, chat_id, text, **kwargs):
            self.attempts += 1
            if chat_id == 43:
                raise RuntimeError("Forbidden: bot can't initiate conversation")
            self.sent.append(Sent(chat_id, text, kwargs, self.clock))

    picky = _Picky()
    monkeypatch.setattr(source_watch, "bot", picky)
    hours = SportsRuParser.SILENCE_HOURS
    polls = [("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59))]
    polls += [("SportsRu", [], hours, t) for t in ticks(at(11, 10, 0), at(11, 11, 0))]
    play(picky, polls)
    assert [(m.chat_id, m.kind) for m in picky.sent] == [(42, "alarm")]
    assert state()["SportsRu"]["alarmed"] is not None


def test_a_naive_publication_time_is_utc(bot):
    """
    Наивный dt — UTC, как в is_news_too_old. Материал, вышедший 23 часа назад
    по UTC, свежий; прочитанный как московский, он постарел бы на три часа,
    вышел за сутки и не сбросил бы тишину.
    """
    hours = SportsRuParser.SILENCE_HOURS
    now = at(12, 10, 0)
    naive = (datetime.fromtimestamp(now - 23 * 3600, timezone.utc)).replace(tzinfo=None)
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(12, 8, 0))], hours, at(12, 8, 0)),
            ("SportsRu", [(SR.format(2), "Заголовок карточки", naive)], hours, now),
        ],
    )
    assert state()["SportsRu"]["last_new_at"] == now


def test_a_failed_back_message_is_retried_without_new_news(bot):
    """
    «Вернулся» сорвался — повтор через RETRY_AFTER, даже если нового больше
    нет: иначе он ждал бы следующего нового адреса и мог потеряться.
    """
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert [m.kind for m in bot.sent] == ["alarm"]
    bot.failures = 1
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(2), at(11, 11, 0))], hours, at(11, 11, 0)),
            ("SportsRu", [card(SR.format(2), at(11, 11, 0))], hours, at(11, 11, 5)),
            ("SportsRu", [card(SR.format(2), at(11, 11, 0))], hours, at(11, 11, 15)),
        ],
    )
    assert [(m.kind, m.at) for m in bot.sent] == [
        ("alarm", at(11, 10, 0)),
        ("back", at(11, 11, 15)),
    ]


def test_the_state_file_is_not_rewritten_on_every_poll(bot, monkeypatch):
    """
    Шесть источников раз в минуту: запись на каждом опросе — 8600 перезаписей
    файла в сутки ни о чём. Пишется при изменении и раз в FLUSH_EVERY.
    """
    hours = SportsRuParser.SILENCE_HOURS
    a = card(SR.format(1), at(12, 8, 0))
    play(bot, [("SportsRu", [a], hours, at(12, 8, 0))])
    writes = []
    real = source_watch._save
    monkeypatch.setattr(source_watch, "_save", lambda now: (writes.append(now), real(now)))
    play(bot, [("SportsRu", [a], hours, t) for t in ticks(at(12, 8, 1), at(12, 8, 50), 1)])
    assert writes == [], f"неизменившееся состояние переписано {len(writes)} раз"


# ---------- беседа вместо лички ----------


def test_alerts_go_to_the_group_once_when_it_is_set(bot, monkeypatch):
    """
    Тревога уходит в служебную беседу одним сообщением, а не каждому админу в
    личку: в беседе все свои, а писать первым в личку бот может не всем —
    второму админу Telegram ответил Forbidden.
    """
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42,43")
    monkeypatch.setattr(settings, "ALERT_CHAT_ID", -4012345678, raising=False)
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert [(m.chat_id, m.kind) for m in bot.sent] == [(-4012345678, "alarm")]


def test_the_group_alone_switches_the_watch_on(bot, monkeypatch):
    """Беседа задана, админов нет — сторож работает: адресат есть."""
    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "")
    monkeypatch.setattr(settings, "ALERT_CHAT_ID", -4012345678, raising=False)
    hours = SportsRuParser.SILENCE_HOURS
    play(
        bot,
        [
            ("SportsRu", [card(SR.format(1), at(11, 1, 59))], hours, at(11, 1, 59)),
            ("SportsRu", [], hours, at(11, 10, 0)),
        ],
    )
    assert [m.chat_id for m in bot.sent] == [-4012345678]
