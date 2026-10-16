"""
Блок «У соперников» в дайджесте (P-44).

Заголовки — из замера на корпусе 4–15 октября: верные факты и все виды мусора,
которые давал черновой детектор (таблица, будущее время, условие, отрицание,
лондонский «Арсенал», клуб ФНЛ, шансы). Подогнано на том же корпусе — так и
помечено в docs/BASELINE.md.
"""

import time

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import NewsItem, RivalNews
from app.services import digest as digest_module
from app.services import rivals
from app.services.parser import base as base_module
from app.services.parser.base import BaseParser

FACTS = [
    "«Спартак» продлил контракт с Барко до 2030 года",
    "Маргарян покинул пост спортивного директора «Балтики»",
    "«Факел» объявил об уходе Олега Василенко с поста главного тренера команды",
    "Альба возглавил «Родину». Контракт – до 2028-го",
    "«Динамо» объявило об уходе грузина Гагнидзе",
]
NOT_FACTS = [
    "ЦСКА разгромил «Родину» и возглавил турнирную таблицу РПЛ, Обляков оформил дубль",
    "Альба подпишет контракт с «Родиной» до лета 2028 года",
    "Дмитрий Пятибратов: если Рахимов возглавит «Факел», их ждёт однозначный успех",
    "Бубнов объяснил, почему «Факел» не уволил Василенко во время паузы на матчи сборных",
    "Артета подписал новый контракт с «Арсеналом» до 2030 года",
    "72-летний Тарханов возглавил «Енисей». Клуб идет 13-м в Лиге Pari",
    "Спортивный директор «Факела» Пименов: у Ребко хорошие шансы стать главным тренером",
    "«Зенит» продлил контракт с Венделом до 2029 года",
]


@pytest.mark.parametrize("title", FACTS)
def test_a_finished_personnel_fact_at_a_rival_is_caught(title):
    assert rivals.is_fact(title)


@pytest.mark.parametrize("title", NOT_FACTS)
def test_rumours_tables_futures_and_other_leagues_are_not(title):
    assert not rivals.is_fact(title)


class _Parser(BaseParser):
    async def poll(self):
        return []


class _Bot:
    def __init__(self, fail=False):
        self.messages, self.fail = [], fail

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            raise RuntimeError("telegram недоступен")
        self.messages.append(text)


class _NoAlerts:
    def __init__(self):
        self.sent = []

    async def send_alert(self, *args, **kwargs):
        self.sent.append(args)
        return True

    async def clear_debt(self, news_id):
        return True


def _item(url, title):
    from datetime import datetime, timezone

    return (url, title, datetime.now(timezone.utc))


@pytest.fixture(autouse=True)
def _day_and_quick_digest(monkeypatch):
    monkeypatch.setattr(digest_module.DigestService, "is_night_mode", lambda self: False)
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 1, raising=False)
    base_module._seeded_sources.clear()
    yield
    base_module._seeded_sources.clear()


def test_a_rival_fact_is_saved_aside_and_never_alerted(run_with_db, monkeypatch):
    """
    Соперник — в rival_news, не в news_items: иначе его увидели бы счётчики
    «Найдено о Зените», слепая разметка и подписки. Алерта нет.
    """
    alerts = _NoAlerts()
    monkeypatch.setattr(base_module, "alert_service", alerts)

    async def scenario(maker):
        parser = _Parser()
        await parser.save_items(
            "Sovsport", [_item("https://a.test/seed", "Зенит провёл тренировку")]
        )
        await parser.save_items("Sovsport", [_item("https://a.test/r1", FACTS[0])])
        # Повтор соперника в одной пачке с новостью о «Зените»: дубль адреса в
        # rival_news уронил бы коммит, и новость о «Зените» пропала бы вместе с ним.
        await parser.save_items(
            "Sovsport",
            [
                _item("https://a.test/r1", FACTS[0]),
                _item("https://a.test/z2", "Зенит подписал контракт с защитником"),
            ],
        )
        async with maker() as session:
            news = (await session.execute(select(NewsItem.url))).scalars().all()
            rival = (await session.execute(select(RivalNews.url))).scalars().all()
        return news, rival

    news, rival = run_with_db(scenario)
    assert "https://a.test/r1" not in news
    assert "https://a.test/z2" in news, "новость о «Зените» пропала вместе с пачкой"
    assert rival == ["https://a.test/r1"], "факт соперника сохраняется один раз"
    assert not [a for a in alerts.sent if "a.test/r1" in str(a)], "алерт по сопернику"


def _seed_rivals(session, n, detected=None):
    when = detected if detected is not None else time.time() - 60
    for i, title in enumerate(FACTS[:n]):
        session.add(
            RivalNews(
                url=f"https://a.test/rival-{i}",
                source="Sovsport",
                title=title,
                dt_pub_utc=when,
                dt_detect_utc=when + i,
            )
        )


def _zenit(session):
    session.add(
        NewsItem(
            url="https://a.test/z1",
            source="Championat",
            title="Зенит подписал контракт с нападающим",
            dt_pub_utc=time.time() - 60,
            dt_detect_utc=time.time() - 60,
        )
    )


def test_the_block_rides_at_the_end_capped_and_marked_after_sending(run_with_db, monkeypatch):
    """
    Блок идёт после новостей о «Зените», не больше трёх строк; отправленным
    помечается ровно то, что вошло в блок, остальное ждёт следующего выпуска.
    """
    bot = _Bot()
    monkeypatch.setattr(digest_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _zenit(session)
            _seed_rivals(session, 5)
            await session.commit()
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            return (await session.execute(select(RivalNews).order_by(RivalNews.id))).scalars().all()

    rows = run_with_db(scenario)
    text = bot.messages[0]
    assert text.index("Зенит подписал контракт") < text.index("У соперников")
    block = text[text.index("У соперников") :].split("\n")
    assert sum(1 for line in block if line.startswith("• ")) == rivals.MAX_LINES
    assert sum(r.in_digest for r in rows) == rivals.MAX_LINES
    assert [r.in_digest for r in rows][-2:] == [False, False], "лишнее ждёт следующего выпуска"


def test_a_failed_send_marks_no_rival(run_with_db, monkeypatch):
    """Ничего не помечать отправленным, пока отправка не удалась — и здесь."""
    monkeypatch.setattr(digest_module, "bot", _Bot(fail=True))

    async def scenario(maker):
        async with maker() as session:
            _zenit(session)
            _seed_rivals(session, 2)
            await session.commit()
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            return (await session.execute(select(RivalNews))).scalars().all()

    assert not any(r.in_digest for r in run_with_db(scenario))


def test_rivals_alone_do_not_make_a_digest(run_with_db, monkeypatch):
    """Блок едет с выпуском о «Зените», но сам выпуска не создаёт."""
    bot = _Bot()
    monkeypatch.setattr(digest_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _seed_rivals(session, 2)
            await session.commit()
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert bot.messages == []


def test_stale_rival_facts_are_retired(run_with_db):
    """Вышедшее из окна не уйдёт никогда — списывается вместе с новостями о «Зените»."""

    async def scenario(maker):
        async with maker() as session:
            _seed_rivals(session, 1, detected=time.time() - 13 * 3600)
            await session.commit()
        await digest_module.DigestService().retire_stale()
        async with maker() as session:
            return (await session.execute(select(RivalNews))).scalars().all()

    assert all(r.in_digest for r in run_with_db(scenario))


def test_rivals_are_marked_only_if_their_own_part_went_out(run_with_db, monkeypatch):
    """
    Выпуск в две части, блок соперников — в последней. Первая ушла, вторая
    сорвалась: новости первой помечены, а соперники — нет, они не дошли.
    """
    monkeypatch.setattr(settings, "MAX_DIGEST_PARTS", 2, raising=False)

    class _FailSecond(_Bot):
        async def send_message(self, chat_id, text, **kwargs):
            if self.messages:
                raise RuntimeError("telegram отвалился на второй части")
            self.messages.append(text)

    bot = _FailSecond()
    monkeypatch.setattr(digest_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            for i in range(60):
                session.add(
                    NewsItem(
                        url=f"https://a.test/z{i}",
                        source=("Championat", "SportsRu", "Sovsport")[i % 3],
                        title=f"Зенит провёл открытую тренировку перед матчем, выпуск номер {i} "
                        f"с длинным заголовком, чтобы выпуск не влез в одно сообщение",
                        dt_pub_utc=time.time() - 60,
                        dt_detect_utc=time.time() - 60,
                    )
                )
            _seed_rivals(session, 2)
            await session.commit()
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            return (await session.execute(select(RivalNews))).scalars().all()

    rows = run_with_db(scenario)
    assert len(bot.messages) == 1, "предусловие: первая часть ушла, вторая сорвалась"
    assert "У соперников" not in bot.messages[0], "предусловие: блок — в последней части"
    assert not any(r.in_digest for r in rows), "соперники не дошли, а помечены"
