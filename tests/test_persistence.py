"""
Тесты работы с базой: сохранение новостей и сборка дайджеста.

Оба места уже приносили дефекты, и все они были невидимы без БД: пачка
терялась целиком из-за конфликта уникального URL, алерты уходили до коммита и
дублировались при сбое, «лишние» новости помечались отправленными раньше самой
отправки и пропадали навсегда. Тесты гоняются на временной базе; сеть и
Telegram подменены заглушками.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.core.database import Base, DigestHistory, NewsItem
from app.services import alerts as alerts_module
from app.services import dedup, maintenance
from app.services import digest as digest_module
from app.services.parser import base as base_module
from app.services.parser.base import BaseParser


class _Parser(BaseParser):
    """poll() не используется: save_items кормим напрямую."""

    async def poll(self):
        return []


class _RealDebt:
    """
    Двойник подменяет только поход в Telegram.

    Снятие долга остаётся настоящим: подменив и его, тест проверял бы заглушку
    вместо инварианта «долг снимается после каждой подтверждённой отправки».
    async_session внутри сервиса уже указывает на временную базу — это делает
    фикстура run_with_db.
    """

    async def clear_debt(self, news_id):
        return await alerts_module.AlertService().clear_debt(news_id)


class _AlertRecorder(_RealDebt):
    """
    Заглушка вместо отправки в Telegram.

    Возвращает признак успеха, как настоящий send_alert: по нему вызывающий
    решает, снимать ли долг. Заглушка, всегда молча возвращавшая None, сделала
    бы «не отправилось» неотличимым от «отправилось».
    """

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_alert(self, source, title, url, news_id=None, published=None):
        if self.fail:
            return False
        self.sent.append((source, title, url, news_id))
        return True


class _BotRecorder:
    def __init__(self, fail=False):
        self.messages = []
        self.fail = fail

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            raise RuntimeError("telegram недоступен")
        self.messages.append(text)


class _FailingCommit:
    """
    Сессия, у которой падает ТОЛЬКО commit.

    Подменять AsyncSession.commit глобально нельзя: тогда упадёт и
    подготовительный save_items, который наполняет базу и снимает защиту
    холодного старта, — и тест перестанет проверять то, ради чего написан.
    """

    def __init__(self, ctx):
        self._ctx = ctx

    async def __aenter__(self):
        session = await self._ctx.__aenter__()

        async def boom():
            raise RuntimeError("база недоступна")

        session.commit = boom
        return session

    async def __aexit__(self, *exc):
        return await self._ctx.__aexit__(*exc)


@pytest.fixture(autouse=True)
def _forget_seeded_sources():
    """Защита от залпа на холодном старте держит состояние в модуле."""
    base_module._seeded_sources.clear()
    yield
    base_module._seeded_sources.clear()


@pytest.fixture(autouse=True)
def _digest_goes_out_at_once(monkeypatch):
    """
    Порог накопления выпуска убран для тестов, которые проверяют не его.

    Полтора десятка тестов дайджеста писались, когда выпуск уходил при любом
    размере очереди, и каждый из них ставит одну-две новости. Порог связал бы
    их с настройкой, к которой они отношения не имеют: сломав отправку частей,
    получили бы падение теста про кнопки.

    Тесты самого порога ставят его себе сами; поставляемое значение закреплено
    отдельно — test_the_shipped_threshold_actually_holds_a_thin_queue.
    """
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 1, raising=False)


def _item(url, title, minutes_ago=5):
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return (url, title, moment)


async def _titles(maker):
    async with maker() as session:
        rows = await session.execute(select(NewsItem))
        return [r.title for r in rows.scalars().all()]


# ---------- сохранение новостей ----------


def test_relevant_news_is_saved(run_with_db):
    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт с нападающим"),
                _item("https://a.test/2", "Спартак обыграл ЦСКА"),
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert titles == ["Зенит подписал контракт с нападающим"]


def test_duplicate_url_is_not_saved_twice(run_with_db):
    async def scenario(maker):
        batch = [_item("https://a.test/1", "Зенит подписал контракт")]
        await _Parser().save_items("Championat", batch)
        await _Parser().save_items("Championat", batch)
        return await _titles(maker)

    assert len(run_with_db(scenario)) == 1


def test_urls_colliding_after_normalization_do_not_lose_the_batch(run_with_db):
    """
    Два сырых URL из одной пачки нормализуются в один — сохраниться должна
    одна запись, а соседняя новость не пострадать.

    Честная оговорка: этот тест НЕ отличает наличие seen_in_batch от его
    отсутствия — проверено мутацией, с отключённым набором он остаётся
    зелёным. У сессии включён autoflush, поэтому запрос на дубль сбрасывает
    уже добавленный элемент и находит его сам. Тест фиксирует наблюдаемое
    поведение, а не конкретную реализацию защиты.
    """
    from app.core.utils import normalize_url

    assert normalize_url("https://a.test/news/1") == normalize_url("https://a.test/news/1/"), (
        "ссылки обязаны схлопываться, иначе тест не проверяет конфликт"
    )

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/news/1", "Зенит подписал контракт"),
                _item("https://a.test/news/1/", "Зенит подписал контракт"),
                _item("https://a.test/news/2?utm_source=tg", "Зенит объявил о травме Вендела"),
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert len(titles) == 2, "вторая новость не должна пострадать из-за дубля первой"


def test_old_news_is_skipped(run_with_db):
    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт", minutes_ago=60 * 48),
            ],
        )
        return await _titles(maker)

    assert run_with_db(scenario) == []


# ---------- алерты ----------


def test_alerts_are_sent_after_the_commit(run_with_db, monkeypatch):
    """
    Регрессия: алерты уходили до commit. Если commit падал, новость в базу не
    попадала, и следующий опрос слал тот же алерт заново.
    """
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        # Источник уже известен — иначе сработает защита холодного старта.
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert len(titles) == 2
    assert len(recorder.sent) == 1
    assert "подписал" in recorder.sent[0][1]


def test_alert_uses_the_normalized_url(run_with_db, monkeypatch):
    """В базу шла нормализованная ссылка, а в канал — сырая, с utm-метками."""
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1?utm_source=telegram", "Зенит официально подписал контракт"),
            ],
        )

    run_with_db(scenario)
    assert recorder.sent[0][2] == "https://a.test/1"


def test_cold_start_saves_without_alerting(run_with_db, monkeypatch):
    """
    Первый батч источника, по которому в базе пусто, — это бэклог страницы,
    а не срочные новости. Без этого перезапуск на чистой базе заливал канал.
    """
    from app.services import importance

    assert importance.should_alert("Зенит официально подписал контракт с нападающим"), (
        "заголовок обязан быть алертным, иначе тест не проверяет подавление"
    )

    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                _item("https://a.test/2", "Зенит объявил о травме Вендела"),
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert len(titles) == 2, "новости обязаны сохраниться"
    assert recorder.sent == [], "но алертов быть не должно"


def test_a_failed_commit_sends_no_alerts(run_with_db, monkeypatch):
    """
    Алерты копятся и уходят только после успешного коммита: отправить раньше —
    значит при откате транзакции разослать их повторно на следующем опросе.

    Порядок был выбран намеренно, но ни один тест не ронял commit, поэтому
    перенос отправки ПЕРЕД коммитом проходил незамеченным.
    """
    from app.services import importance

    assert importance.should_alert("Зенит официально подписал контракт с нападающим"), (
        "заголовок обязан быть алертным, иначе pending_alerts пуст в любом случае"
    )

    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        # Прогреваем источник: на пустой базе сработает защита холодного старта
        # и алертов не будет независимо от коммита — тест стал бы вакуумным.
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/0", "Зенит провёл тренировку"),
            ],
        )
        recorder.sent.clear()

        monkeypatch.setattr(base_module, "async_session", lambda: _FailingCommit(maker()))
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
            ],
        )

    run_with_db(scenario)
    assert recorder.sent == [], "коммит не прошёл — в канал уходить нечему"


def test_a_mixed_batch_does_not_lose_the_new_item(run_with_db, monkeypatch):
    """
    В пачке приходит и уже сохранённый URL, и новый. Проверка дубля по базе
    отбрасывает первый до session.add.

    Без неё уникальный индекс ронял бы commit целиком — и новая новость
    терялась бы вместе с дубликатом. Тест зелёный с самого начала: его смысл в
    мутационной проверке, а не в текущем дефекте.
    """
    # Заголовок про травму проходит порог алерта, и без подмены этот тест
    # дёргал настоящий bot.send_message — то есть ходил в сеть.
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),
            ],
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),  # уже в базе
                _item("https://a.test/2", "Зенит объявил о травме Вендела"),  # новая
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert "Зенит объявил о травме Вендела" in titles, (
        "новая новость не должна теряться из-за дубликата в той же пачке"
    )
    assert len(titles) == 2


def test_restart_with_history_still_alerts(run_with_db, monkeypatch):
    """Защита холодного старта не должна глушить алерты на наполненной базе."""
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        base_module._seeded_sources.clear()  # имитируем перезапуск бота
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт"),
            ],
        )

    run_with_db(scenario)
    assert len(recorder.sent) == 1


# ---------- дайджест ----------


def _force_day(monkeypatch):
    monkeypatch.setattr(digest_module.DigestService, "is_night_mode", lambda self: False)


def test_digest_sends_and_marks_items(run_with_db, monkeypatch):
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт с нападающим"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            items = rows.scalars().all()
            history = (await session.execute(select(DigestHistory))).scalars().all()
        return items, history

    items, history = run_with_db(scenario)
    assert len(bot.messages) == 1
    assert "Зенит подписал контракт" in bot.messages[0]
    assert all(i.in_digest for i in items), "отправленное помечается"
    assert len(history) == 1 and history[0].items_count == 1


def test_failed_send_marks_nothing(run_with_db, monkeypatch):
    """
    Регрессия: при сбое отправки часть новостей уже была помечена
    отправленными и пропадала навсегда. Ничего не помечаем — следующий цикл
    попробует снова.
    """
    monkeypatch.setattr(digest_module, "bot", _BotRecorder(fail=True))
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт с нападающим"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            items = rows.scalars().all()
            history = (await session.execute(select(DigestHistory))).scalars().all()
        return items, history

    items, history = run_with_db(scenario)
    assert not any(i.in_digest for i in items), "при сбое ничего не теряем"
    assert history == []


def test_digest_retries_after_a_failure(run_with_db, monkeypatch):
    """Продолжение предыдущего: следующий цикл должен отправить те же новости."""
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт с нападающим"),
            ],
        )
        monkeypatch.setattr(digest_module, "bot", _BotRecorder(fail=True))
        await digest_module.DigestService().generate_digest()

        working = _BotRecorder()
        monkeypatch.setattr(digest_module, "bot", working)
        await digest_module.DigestService().generate_digest()
        return working.messages

    assert len(run_with_db(scenario)) == 1


def test_a_long_digest_is_split_into_parts(run_with_db, monkeypatch):
    """
    Длинный дайджест не влезает в одно сообщение Telegram, поэтому делится на
    части. Раньше всё сверх лимита просто выбрасывалось.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    # Бюджет в один символ: гарантирует разбиение на любых данных.
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    _force_day(monkeypatch)

    async def scenario(maker):
        # Заголовки первого уровня намеренно: важное уезжает в блок «Главное»
        # первой части и по сообщениям не делится, так что делить было бы нечего.
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит провёл открытую тренировку"),
                _item("https://a.test/2", "Болельщики Зенита выбрали лучшего игрока"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return rows.scalars().all()

    items = run_with_db(scenario)
    assert len(bot.messages) == 2, "две новости обязаны уехать двумя сообщениями"
    assert all("часть" in m for m in bot.messages), "части должны быть пронумерованы"
    assert all(i.in_digest for i in items), "обе отправлены — обе помечены"


def test_items_beyond_the_part_limit_are_deferred_not_lost(run_with_db, monkeypatch):
    """
    Регрессия: не поместившееся помечалось отправленным, не будучи отправленным,
    и пропадало навсегда. Теперь оно ждёт следующего выпуска.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    monkeypatch.setattr(digest_module.settings, "MAX_DIGEST_PARTS", 1)
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит провёл открытую тренировку"),
                _item("https://a.test/2", "Болельщики Зенита выбрали лучшего игрока"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            pending = [i.title for i in rows.scalars().all() if not i.in_digest]

        # Следующий выпуск обязан довезти отложенное.
        await digest_module.DigestService().generate_digest()
        return pending

    pending = run_with_db(scenario)
    assert len(bot.messages) == 2, "одно сообщение в первый выпуск, одно во второй"
    assert len(pending) == 1, "не поместившаяся новость остаётся непомеченной"
    assert pending[0] in bot.messages[1], "и уезжает следующим выпуском"


def test_night_mode_skips_the_digest(run_with_db, monkeypatch):
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    monkeypatch.setattr(digest_module.DigestService, "is_night_mode", lambda self: True)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        # Замер ДО force обязателен. Прежняя версия проверяла только итог после
        # обоих вызовов: без ночного режима первый вызов отправлял дайджест,
        # второй не находил ничего — итог тот же, и удаление защиты проходило
        # незамеченным.
        sent_at_night = list(bot.messages)
        await digest_module.DigestService().generate_digest(force=True)
        return sent_at_night

    sent_at_night = run_with_db(scenario)
    assert sent_at_night == [], "ночью в канал не уходит ничего"
    assert len(bot.messages) == 1, "но force обязан сработать"


def test_a_second_digest_does_not_resend_the_first(run_with_db, monkeypatch):
    """
    Фильтр `in_digest == False` отсекает уже отправленное. Ни один тест не
    делал двух успешных отправок подряд, поэтому удаление фильтра проходило
    незаметно — а в канале это выглядело бы как повтор всей пачки.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        after_first = list(bot.messages)
        await digest_module.DigestService().generate_digest()
        return after_first

    after_first = run_with_db(scenario)
    assert len(after_first) == 1, "первый дайджест обязан уйти"
    assert len(bot.messages) == 1, "второй не должен слать то же самое заново"


def test_items_outside_the_window_are_not_sent(run_with_db, monkeypatch):
    """
    Дайджест берёт только обнаруженное за последние 12 часов. Ничто не
    создавало старую недоставленную новость, поэтому окно можно было убрать,
    не уронив набор.

    Такие хвосты реальны: они остаются в базе, когда бот стоял дольше окна.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        stale = datetime.now(timezone.utc).timestamp() - 13 * 3600
        # Напрямую в базу: save_items проставляет dt_detect_utc текущим временем.
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/stale",
                    source="Championat",
                    title="Зенит подписал контракт",
                    dt_pub_utc=stale,
                    dt_detect_utc=stale,
                )
            )
            await session.commit()
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert bot.messages == [], "новость старше окна в дайджест не попадает"


def test_generate_digest_reports_what_actually_happened(run_with_db, monkeypatch):
    """
    Кнопка админки безусловно отвечала «✅ Дайджест отправлен!», потому что
    generate_digest ничего не возвращал. Отличить успех от молчания и от сбоя
    было нельзя — а обе эти ситуации операторy как раз и важны.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        outcomes = []
        # Нечего слать: база пуста.
        outcomes.append(await digest_module.DigestService().generate_digest())
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),
            ],
        )
        outcomes.append(await digest_module.DigestService().generate_digest())
        # Второй вызов подряд: всё уже отправлено.
        outcomes.append(await digest_module.DigestService().generate_digest())
        return outcomes

    empty, sent, again = run_with_db(scenario)
    assert empty is digest_module.DigestOutcome.NOTHING
    assert sent is digest_module.DigestOutcome.SENT
    assert again is digest_module.DigestOutcome.NOTHING


def test_a_failed_send_is_reported_as_failure(run_with_db, monkeypatch):
    """Сбой отправки обязан быть отличим от «нечего слать»."""
    monkeypatch.setattr(digest_module, "bot", _BotRecorder(fail=True))
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит подписал контракт"),
            ],
        )
        return await digest_module.DigestService().generate_digest()

    assert run_with_db(scenario) is digest_module.DigestOutcome.FAILED


class _FakeMessage:
    def __init__(self):
        self.answers = []
        self.edits = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


class _FakeCallback:
    """Минимальный двойник CallbackQuery: хватает from_user и message."""

    def __init__(self, user_id=1):
        self.from_user = type("U", (), {"id": user_id})()
        self.message = _FakeMessage()
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


def test_every_outcome_has_an_admin_message(monkeypatch):
    """
    Добавить новый исход и забыть сообщение — значит вернуть кнопке невнятный
    ответ. Проверяется вызовом, а не поиском подстрок в исходнике: греп ловит
    название исхода где угодно в функции, в том числе в комментарии.
    """
    from app.bot.handlers import admin as admin_module
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "1")
    seen = {}
    for outcome in digest_module.DigestOutcome:

        async def fake_digest(self, force=False, _o=outcome):
            return _o

        monkeypatch.setattr(digest_module.DigestService, "generate_digest", fake_digest)
        callback = _FakeCallback()
        asyncio.run(admin_module.cb_digest_confirmed(callback))
        reply = callback.message.answers[-1]
        assert "Неизвестный исход" not in reply, (
            f"для исхода {outcome.name} нет ответа в кнопке админки"
        )
        seen[outcome] = reply
    assert len(set(seen.values())) == len(seen), f"исходы отвечают одинаково и неразличимы: {seen}"


def test_cleanup_removes_only_irrelevant_news(run_with_db, monkeypatch):
    """Чистка идёт страницами; удалиться должно только нерелевантное."""
    monkeypatch.setattr(maintenance, "CLEANUP_BATCH", 2)

    async def scenario(maker):
        async with maker() as session:
            for i, title in enumerate(
                [
                    "Зенит подписал контракт",
                    "Теннисистка вышла в четвертьфинал",
                    "Зенит объявил о травме Вендела",
                    "Соболенко вышла в полуфинал US Open",
                    "Семак прокомментировал победу",
                ]
            ):
                session.add(
                    NewsItem(
                        url=f"https://a.test/{i}",
                        source="X",
                        title=title,
                        dt_pub_utc=datetime.now(timezone.utc).timestamp(),
                    )
                )
            await session.commit()

        removed = await maintenance.cleanup_irrelevant()
        return removed, await _titles(maker)

    removed, titles = run_with_db(scenario)
    assert removed == 2
    assert sorted(titles) == sorted(
        [
            "Зенит подписал контракт",
            "Зенит объявил о травме Вендела",
            "Семак прокомментировал победу",
        ]
    )


def test_cleanup_on_empty_database(run_with_db):
    async def scenario(maker):
        return await maintenance.cleanup_irrelevant()

    assert run_with_db(scenario) == 0


def test_irrelevant_items_are_retired_not_sent(run_with_db, monkeypatch):
    """Нерелевантное помечается отправленным, чтобы не перебирать его вечно."""
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        # Кладём в базу напрямую: save_items такое не пропустит.
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/x",
                    source="Championat",
                    title="Теннисистка вышла в четвертьфинал",
                    dt_pub_utc=datetime.now(timezone.utc).timestamp(),
                )
            )
            await session.commit()
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return rows.scalars().all()

    items = run_with_db(scenario)
    assert bot.messages == [], "нерелевантное в канал не уходит"
    assert all(i.in_digest for i in items), "но и перебирать его больше не нужно"


# ---------- админка ----------


def test_panel_counts_the_queue_by_the_digest_window(run_with_db, monkeypatch):
    """
    Панель показывала все строки с in_digest = 0, включая хвосты старше окна:
    «В очереди: 44» там, где в канал уходила одна. Протухшие не отправятся
    никогда, и смешивать их с очередью — врать оператору.
    """
    from app.bot.handlers import admin as admin_module

    monkeypatch.setattr(admin_module, "async_session", None, raising=False)

    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        now = datetime.now(timezone.utc).timestamp()
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/fresh",
                    source="Championat",
                    title="Зенит подписал контракт с нападающим",
                    dt_pub_utc=now,
                    dt_detect_utc=now,
                )
            )
            for i in range(3):
                old = now - 13 * 3600
                session.add(
                    NewsItem(
                        url=f"https://a.test/stale{i}",
                        source="Championat",
                        title="Зенит объявил о травме Вендела",
                        dt_pub_utc=old,
                        dt_detect_utc=old,
                    )
                )
            await session.commit()
        return (await admin_module.build_admin_panel())[0]

    text = run_with_db(scenario)
    assert "Ждут отправки: 1" in text, "в очереди только то, что попадёт в дайджест"
    assert "Протухло вне окна: 3" in text, "протухшие показываются отдельно"


def test_panel_and_evening_card_agree_on_the_day(run_with_db, monkeypatch):
    """
    Панель и вечерняя карточка показывают одни и те же три числа за сутки.

    Считали их порознь: своё «алерт ушёл», своё начало суток. Панель брала
    строго «после полуночи», карточка — «с полуночи», и новость, найденная в
    00:00:00, была в карточке и не была в панели. Владелец сравнивает эти
    числа между собой — расхождение читается как ошибка счёта, и оно ею было.
    """
    import re

    from app.bot.handlers import admin as admin_module
    from app.services import daily_review

    monkeypatch.setattr(admin_module, "async_session", None, raising=False)

    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        _, start, end = daily_review.day_bounds()
        rows = [
            # Ровно на границе суток: важная, алерт ушёл.
            dict(url="https://a.test/midnight", dt=start, strict=True, pending=False, digest=False),
            # Важная, долг не снят — срочной не считается.
            dict(url="https://a.test/owed", dt=start + 60, strict=True, pending=True, digest=False),
            dict(
                url="https://a.test/digested",
                dt=start + 120,
                strict=False,
                pending=False,
                digest=True,
            ),
            # Вчерашняя — не в счёт ни там, ни там.
            dict(
                url="https://a.test/yesterday",
                dt=start - 60,
                strict=True,
                pending=False,
                digest=True,
            ),
        ]
        async with maker() as session:
            for r in rows:
                session.add(
                    NewsItem(
                        url=r["url"],
                        source="Championat",
                        title="Зенит подписал контракт с нападающим",
                        dt_pub_utc=r["dt"],
                        dt_detect_utc=r["dt"],
                        is_strict=r["strict"],
                        alert_pending=r["pending"],
                        in_digest=r["digest"],
                    )
                )
            await session.commit()
        panel = (await admin_module.build_admin_panel())[0]
        card = await daily_review.counters(start, end)
        return panel, card

    panel, card = run_with_db(scenario)

    def number(label):
        return int(re.search(label + r":\s*(\d+)", panel).group(1))

    assert card == {**card, "found": 3, "alerts": 1, "digested": 1}, card
    assert (number("Найдено о «Зените»"), number("Ушло срочными"), number("В дайджестах")) == (
        card["found"],
        card["alerts"],
        card["digested"],
    )


def test_panel_renders_times_in_the_configured_timezone(run_with_db, monkeypatch):
    """
    «Новостей сегодня» и «Последний дайджест» считались по часам хоста. На
    сервере это UTC, и обе цифры уехали бы на три часа относительно канала.

    Тест поведенческий намеренно. Прежняя версия искала подстроки в исходнике и
    пропускала тонкую мутацию: достаточно было убрать TZ только у последнего
    дайджеста, не трогая грепаемые строки, и она оставалась зелёной.
    """
    import pytz

    from app.bot.handlers import admin as admin_module

    # 10 сентября 2026, 23:30 UTC = 11 сентября 02:30 по Москве. Момент выбран
    # так, чтобы дата в двух поясах отличалась — иначе тест ничего не различит.
    moment = datetime(2026, 9, 10, 23, 30, tzinfo=timezone.utc).timestamp()

    # Новость, попадающая в «сегодня» по Москве, но не по UTC: полночь в
    # Москве наступает на три часа раньше. Без такой строки счётчик «Новостей
    # сегодня» в обоих поясах совпал бы на машине, где хост и есть Москва, и
    # тест не заметил бы возврата к часам хоста.
    # Час берём фиксированный, а не «сейчас». С реальными часами тест падал в
    # окне 00:00–03:00 по Москве — двенадцать процентов суток, без единой
    # правки кода: «сегодня» у панели считается от текущего момента, а образец
    # строился от того же момента и уезжал во вчера.
    msk = pytz.timezone("Europe/Moscow")
    frozen = msk.localize(datetime(2026, 9, 11, 14, 0))

    class _Clock:
        @staticmethod
        def time():
            return frozen.timestamp()

    monkeypatch.setattr(admin_module, "time", _Clock)
    only_in_moscow = (frozen.replace(hour=0, minute=30)).timestamp()

    async def scenario(maker):
        monkeypatch.setattr(admin_module, "async_session", maker)
        async with maker() as session:
            session.add(DigestHistory(items_count=3, dt_created=moment))
            session.add(
                NewsItem(
                    url="https://a.test/edge",
                    source="Championat",
                    title="Зенит подписал контракт",
                    dt_pub_utc=only_in_moscow,
                    dt_detect_utc=only_in_moscow,
                )
            )
            await session.commit()

        # Два места зависят от пояса: время выпуска рисует панель (её TZ),
        # «сегодня» считает вечерняя карточка (settings.TZ) — панель берёт
        # числа у неё. Переключаем оба, иначе тест проверял бы половину.
        monkeypatch.setattr(admin_module, "TZ", pytz.timezone("Europe/Moscow"))
        monkeypatch.setattr(settings, "TZ", "Europe/Moscow")
        moscow = (await admin_module.build_admin_panel())[0]
        monkeypatch.setattr(admin_module, "TZ", pytz.utc)
        monkeypatch.setattr(settings, "TZ", "UTC")
        utc = (await admin_module.build_admin_panel())[0]
        return moscow, utc

    moscow, utc = run_with_db(scenario)
    assert "Последний дайджест: 02:30" in moscow, "в поясе канала это 02:30"
    assert "Последний дайджест: 23:30" in utc, "в UTC — 23:30"
    assert moscow != utc, "панель обязана зависеть от настроенного пояса"
    assert "Найдено о «Зените»: 1" in moscow, "по Москве новость сегодняшняя"
    assert "Найдено о «Зените»: 0" in utc, "по UTC она ещё вчерашняя"


def test_counting_irrelevant_news_changes_nothing(run_with_db):
    """Подсчёт для подтверждения не должен ничего удалять."""

    async def scenario(maker):
        async with maker() as session:
            for i, title in enumerate(
                [
                    "Зенит подписал контракт",
                    "Теннисистка вышла в четвертьфинал",
                    "Соболенко вышла в полуфинал US Open",
                ]
            ):
                session.add(
                    NewsItem(
                        url=f"https://a.test/{i}",
                        source="X",
                        title=title,
                        dt_pub_utc=datetime.now(timezone.utc).timestamp(),
                    )
                )
            await session.commit()
        doomed = await maintenance.count_irrelevant()
        return doomed, len(await _titles(maker))

    doomed, left = run_with_db(scenario)
    assert doomed == 2, "две новости не про Зенит"
    assert left == 3, "подсчёт ничего не удаляет"


def test_the_alert_carries_the_news_id(run_with_db, monkeypatch):
    """
    Без идентификатора кнопки «важно / не важно» ведут в никуда: обработчик по
    нему находит новость, чтобы записать оценку владельца.

    Идентификатор появляется только после коммита, а очередь алертов набирается
    до него — поэтому в очередь кладётся сам объект, а не готовое число.
    """
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        # Прогреваем источник: на пустой базе сработает защита холодного старта.
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/0", "Зенит провёл тренировку"),
            ],
        )
        recorder.sent.clear()
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
            ],
        )
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return {i.url: i.id for i in rows.scalars().all()}

    ids = run_with_db(scenario)
    assert len(recorder.sent) == 1
    _, _, url, news_id = recorder.sent[0]
    assert news_id is not None, "алерт обязан нести идентификатор новости"
    assert news_id == ids[url], "и именно той новости, о которой сообщает"


def test_items_leaving_the_window_are_retired(run_with_db, monkeypatch):
    """
    Новость, вышедшая из окна неотправленной, не уйдёт уже никогда — но с
    in_digest = 0 она остаётся «в очереди» и врёт счётчикам. На 12 сентября так
    висело сорок три штуки, накопившиеся, пока бот стоял дольше окна.

    Пометка здесь значит «больше не ждёт отправки», а не «отправлено»: эти
    строки отправить нельзя в принципе.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)

    async def scenario(maker):
        stale = datetime.now(timezone.utc).timestamp() - 13 * 3600
        fresh = datetime.now(timezone.utc).timestamp()
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/stale",
                    source="Championat",
                    title="Зенит подписал контракт",
                    dt_pub_utc=stale,
                    dt_detect_utc=stale,
                )
            )
            session.add(
                NewsItem(
                    url="https://a.test/fresh",
                    source="Championat",
                    title="Зенит объявил о травме Вендела",
                    dt_pub_utc=fresh,
                    dt_detect_utc=fresh,
                )
            )
            await session.commit()

        await digest_module.DigestService().generate_digest()

        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return {i.url: i.in_digest for i in rows.scalars().all()}

    marks = run_with_db(scenario)
    assert marks["https://a.test/stale"] is True, "протухшая списана"
    assert marks["https://a.test/fresh"] is True, "свежая ушла в дайджест"
    assert len(bot.messages) == 1
    assert "Зенит подписал контракт" not in bot.messages[0], (
        "протухшую списали, но в канал она уйти не должна"
    )


def test_retiring_is_not_a_silent_delete(run_with_db, monkeypatch):
    """Списание помечает, а не удаляет: данные для корпуса остаются."""
    _force_day(monkeypatch)

    async def scenario(maker):
        stale = datetime.now(timezone.utc).timestamp() - 13 * 3600
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/stale",
                    source="Championat",
                    title="Зенит подписал контракт",
                    dt_pub_utc=stale,
                    dt_detect_utc=stale,
                )
            )
            await session.commit()
        retired = await digest_module.DigestService().retire_stale()
        return retired, len(await _titles(maker))

    retired, left = run_with_db(scenario)
    assert retired == 1
    assert left == 1, "строка остаётся в базе"


# ---------- долг по мгновенному алерту ----------
#
# До этого сбой отправки писался в лог и на том заканчивался. Новость
# оставалась в базе помеченной важной, алерт не уходил никогда, и никакой
# счётчик об этом не знал — ровно тот класс тихой потери, от которого
# защищает инвариант «не помечать отправленным, пока отправка не удалась».


def _strict_item(
    title="Зенит официально подписал контракт с нападающим",
    url="https://a.test/strict",
    detected=None,
):
    """Заголовок, гарантированно проходящий порог алерта."""
    dt = datetime.now(timezone.utc)
    return {"url": url, "title": title, "dt": dt, "detected": detected}


async def _seed_and_save(maker, items, source="Championat"):
    """Снять защиту холодного старта, затем сохранить настоящую пачку."""
    parser = _Parser()
    await parser.save_items(
        source, [("https://a.test/seed", "Зенит провёл тренировку", datetime.now(timezone.utc))]
    )
    await parser.save_items(source, items)


def test_a_failed_alert_keeps_the_debt(run_with_db, monkeypatch):
    """Отправка не удалась — долг остаётся, новость ждёт повтора."""
    recorder = _AlertRecorder(fail=True)
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _seed_and_save(
            maker,
            [
                (
                    "https://a.test/strict",
                    "Зенит официально подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                )
            ],
        )
        async with maker() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsItem).where(NewsItem.url == "https://a.test/strict")
                    )
                )
                .scalars()
                .all()
            )
        return rows

    rows = run_with_db(scenario)
    assert len(rows) == 1
    assert rows[0].is_strict is True
    assert rows[0].alert_pending is True, "сорвавшаяся отправка обязана оставить долг"


def test_a_delivered_alert_clears_the_debt(run_with_db, monkeypatch):
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _seed_and_save(
            maker,
            [
                (
                    "https://a.test/strict",
                    "Зенит официально подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                )
            ],
        )
        async with maker() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsItem).where(NewsItem.url == "https://a.test/strict")
                    )
                )
                .scalars()
                .all()
            )
        return rows

    rows = run_with_db(scenario)
    assert rows[0].is_strict is True
    assert rows[0].alert_pending is False, "успешная отправка обязана снять долг"


def test_a_failed_alert_stops_the_rest_of_the_batch(run_with_db, monkeypatch):
    """
    Первая отправка сорвалась — вторую не пробуем: Telegram, скорее всего,
    недоступен целиком, и каждая попытка — до шестидесяти секунд таймаута
    aiogram внутри опроса. Долг остаётся у обеих, повтор заберёт.
    """
    recorder = _AlertRecorder(fail=True)
    attempts = []
    original = recorder.send_alert

    async def counting(*args, **kwargs):
        attempts.append(args[2])
        return await original(*args, **kwargs)

    recorder.send_alert = counting
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _seed_and_save(
            maker,
            [
                (
                    "https://a.test/strict-1",
                    "Зенит официально подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                ),
                (
                    "https://a.test/strict-2",
                    "Зенит официально подписал контракт с защитником",
                    datetime.now(timezone.utc),
                ),
            ],
        )
        async with maker() as session:
            return (
                (
                    await session.execute(
                        select(NewsItem).where(NewsItem.url.like("https://a.test/strict-%"))
                    )
                )
                .scalars()
                .all()
            )

    rows = run_with_db(scenario)
    assert len(rows) == 2 and all(r.is_strict for r in rows), "обе новости обязаны быть срочными"
    assert len(attempts) == 1, f"после сорвавшейся отправки пробовали ещё: {attempts}"
    assert all(r.alert_pending for r in rows)


def test_batch_summary_is_info_only_when_something_was_saved(run_with_db, caplog):
    """
    «saved=0» шесть раз в минуту — 8600 строк в сутки, в которых тонет всё
    остальное. Пустой итог уходит в DEBUG, непустой остаётся в INFO.
    """
    batch = [_item("https://a.test/1", "Зенит подписал контракт с нападающим")]

    async def scenario(maker):
        await _Parser().save_items("Championat", batch)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await _Parser().save_items("Championat", batch)
        empty = [
            r for r in caplog.records if "saved=" in r.getMessage() and r.levelno >= logging.INFO
        ]
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await _Parser().save_items(
                "Championat", [_item("https://a.test/2", "Зенит подписал контракт с защитником")]
            )
        full = [
            r for r in caplog.records if "saved=1" in r.getMessage() and r.levelno == logging.INFO
        ]
        return empty, full

    empty, full = run_with_db(scenario)
    assert empty == [], "пустой итог не должен попадать в INFO"
    assert len(full) == 1


def test_a_cold_start_owes_no_alerts(run_with_db, monkeypatch):
    """
    На холодном старте бэклог сохраняется без алертов. Долг ставить нельзя:
    повтор вывалил бы в канал всю историю через пять минут после запуска.
    """
    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        parser = _Parser()
        await parser.save_items(
            "Championat",
            [
                (
                    "https://a.test/strict",
                    "Зенит официально подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                )
            ],
        )
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().all()

    rows = run_with_db(scenario)
    assert rows[0].is_strict is True, "важность оценивается и на холодном старте"
    assert rows[0].alert_pending is False
    assert recorder.sent == []


def test_disabled_alerts_owe_nothing(run_with_db, monkeypatch):
    """С выключенным рубильником долг не копится — иначе включение даст залп."""
    from app.core.config import settings

    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)

    async def scenario(maker):
        await _seed_and_save(
            maker,
            [
                (
                    "https://a.test/strict",
                    "Зенит официально подписал контракт с нападающим",
                    datetime.now(timezone.utc),
                )
            ],
        )
        async with maker() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsItem).where(NewsItem.url == "https://a.test/strict")
                    )
                )
                .scalars()
                .all()
            )
        return rows

    rows = run_with_db(scenario)
    assert rows[0].alert_pending is False
    assert recorder.sent == []


def _pending_row(url, title, detected_ago):
    import time as _time

    now = _time.time()
    return NewsItem(
        url=url,
        source="Championat",
        title=title,
        dt_pub_utc=now - detected_ago,
        dt_detect_utc=now - detected_ago,
        is_strict=True,
        alert_pending=True,
    )


def test_retry_resends_a_debt_and_clears_it(run_with_db, monkeypatch):
    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/late", "Зенит подписал контракт", 600))
            await session.commit()
        resent, abandoned = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, abandoned, rows

    resent, abandoned, rows = run_with_db(scenario)
    assert (resent, abandoned) == (1, 0)
    assert len(bot.messages) == 1
    assert rows[0].alert_pending is False


def test_retry_leaves_a_freshly_detected_item_alone(run_with_db, monkeypatch):
    """
    Новость, найденную секунду назад, прямо сейчас рассылает цикл парсера: он
    коммитит пачку и только потом отправляет. Без отсрочки повтор схватил бы ту
    же строку и выслал алерт вторым экземпляром.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/fresh", "Зенит подписал контракт", 1))
            await session.commit()
        resent, abandoned = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, abandoned, rows

    resent, abandoned, rows = run_with_db(scenario)
    assert (resent, abandoned) == (0, 0)
    assert bot.messages == []
    assert rows[0].alert_pending is True, "долг снимать рано — его закроет сам парсер"


def test_retry_gives_up_past_the_window(run_with_db, monkeypatch):
    """
    Новость часовой давности под значком «СРОЧНО» врёт сильнее, чем её
    отсутствие. Долг закрывается, но с записью в лог, а не молча.
    """
    from app.core.config import settings

    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)
    monkeypatch.setattr(settings, "ALERT_RETRY_WINDOW_MINUTES", 60)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/stale", "Зенит подписал контракт", 7200))
            await session.commit()
        resent, abandoned = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, abandoned, rows

    resent, abandoned, rows = run_with_db(scenario)
    assert (resent, abandoned) == (0, 1)
    assert bot.messages == [], "просроченное не досылаем"
    assert rows[0].alert_pending is False, "иначе долг висел бы вечно"


def test_retry_keeps_the_debt_when_telegram_is_still_down(run_with_db, monkeypatch):
    bot = _BotRecorder(fail=True)
    monkeypatch.setattr(alerts_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/late", "Зенит подписал контракт", 600))
            await session.commit()
        resent, _ = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, rows

    resent, rows = run_with_db(scenario)
    assert resent == 0
    assert rows[0].alert_pending is True, "повтор обязан оставить долг до успеха"


def test_migration_adds_the_column_to_an_existing_database(tmp_path):
    """
    create_all() достраивает только отсутствующие ТАБЛИЦЫ. На живой базе новый
    столбец не появился бы, и первый запрос упал бы на OperationalError —
    посреди работы, а не при старте.
    """
    import sqlite3

    from app.core import database as db_module

    db_path = tmp_path / "old.db"
    con = sqlite3.connect(db_path)
    con.execute("""CREATE TABLE news_items (
        id INTEGER PRIMARY KEY, url TEXT, source TEXT, title TEXT,
        dt_pub_utc REAL, dt_detect_utc REAL, is_strict BOOLEAN, in_digest BOOLEAN)""")
    con.execute(
        "INSERT INTO news_items (url, source, title, dt_pub_utc, dt_detect_utc,"
        " is_strict, in_digest) VALUES ('u', 's', 't', 0, 0, 1, 0)"
    )
    con.commit()
    con.close()

    async def migrate():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await db_module._add_missing_columns(conn)
        await engine.dispose()

    asyncio.run(migrate())

    con = sqlite3.connect(db_path)
    columns = {row[1] for row in con.execute("PRAGMA table_info(news_items)")}
    debts = con.execute("SELECT alert_pending FROM news_items").fetchall()
    con.close()
    assert "alert_pending" in columns
    assert debts == [(0,)], "уже лежащая строка не должна получить долг задним числом"


def test_a_debt_is_cleared_per_item_not_per_batch(run_with_db, monkeypatch):
    """
    Долг снимается сразу после каждой отправки.

    Пачкой было нельзя: отсрочка у джобы повтора отсчитывается от обнаружения
    новости, и стоит рассылке затянуться дольше отсрочки — повтор увидит уже
    доставленные строки непогашенными и вышлет их вторым экземпляром. Здесь это
    проверяется прямо: заглушка на каждой отправке смотрит в базу и запоминает,
    сколько долгов уже закрыто.
    """
    seen = []

    class _WatchingRecorder(_RealDebt):
        def __init__(self, maker):
            self.maker = maker
            self.sent = []

        async def send_alert(self, source, title, url, news_id=None, published=None):
            async with self.maker() as session:
                closed = (
                    (
                        await session.execute(
                            select(NewsItem).where(
                                NewsItem.is_strict == True,  # noqa: E712
                                NewsItem.alert_pending == False,  # noqa: E712
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            seen.append(len(closed))
            self.sent.append(url)
            return True

    async def scenario(maker):
        monkeypatch.setattr(base_module, "alert_service", _WatchingRecorder(maker))
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт"),
                _item("https://a.test/2", "Зенит объявил о травме Вендела"),
                _item("https://a.test/3", "Зенит объявил об уходе тренера"),
            ],
        )

    run_with_db(scenario)
    assert len(seen) == 3, "ожидали три отправки"
    assert seen == [0, 1, 2], (
        f"долг должен закрываться после каждой отправки, а закрывался так: {seen}"
    )


def test_one_failed_send_does_not_clear_the_others_debt(run_with_db, monkeypatch):
    """
    Отправили одну — списали долг у всех: ровно то, от чего защищает WHERE в
    запросе. При единственной строке в базе такая потеря неотличима от нормы,
    поэтому строк здесь две.
    """

    class _SecondFails(_RealDebt):
        def __init__(self):
            self.sent = []

        async def send_alert(self, source, title, url, news_id=None, published=None):
            if len(self.sent) >= 1:
                return False
            self.sent.append(url)
            return True

    recorder = _SecondFails()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт"),
                _item("https://a.test/2", "Зенит объявил о травме Вендела"),
            ],
        )
        async with maker() as session:
            rows = (
                (await session.execute(select(NewsItem).where(NewsItem.is_strict == True)))  # noqa: E712
                .scalars()
                .all()
            )
        return {r.url: r.alert_pending for r in rows}

    debts = run_with_db(scenario)
    assert debts["https://a.test/1"] is False, "доставленная новость должна потерять долг"
    assert debts["https://a.test/2"] is True, "недоставленная обязана долг сохранить"


def test_retry_still_waits_out_a_whole_poll_interval(run_with_db, monkeypatch):
    """
    Отсрочка обязана перекрывать интервал опроса источников (60 с), иначе она
    не защищает от гонки с циклом парсера. Секунды для этой проверки мало:
    зелёной осталась бы и отсрочка в пять секунд.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/mid", "Зенит подписал контракт", 60))
            await session.commit()
        resent, _ = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, rows

    resent, rows = run_with_db(scenario)
    assert resent == 0, "минутной давности новость всё ещё может рассылать парсер"
    assert rows[0].alert_pending is True


def test_retry_does_nothing_while_alerts_are_switched_off(run_with_db, monkeypatch):
    """
    Рубильник выключен — повтор не имеет права слать. Иначе, выключив алерты,
    владелец получал бы их ещё час.
    """
    from app.core.config import settings

    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)
    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/off", "Зенит подписал контракт", 600))
            await session.commit()
        resent, dropped = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, dropped, rows

    resent, dropped, rows = run_with_db(scenario)
    assert (resent, dropped) == (0, 1)
    assert bot.messages == []
    assert rows[0].alert_pending is False, "долг не должен копиться до включения рубильника"


def test_retry_takes_a_bounded_batch(run_with_db, monkeypatch):
    """
    После простоя все накопленные долги залпом поймали бы 429 на середине.
    Остаток подождёт следующего захода — он всё равно в пределах окна.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(alerts_module, "bot", bot)
    limit = alerts_module.AlertService.RETRY_BATCH

    async def scenario(maker):
        async with maker() as session:
            for n in range(limit + 5):
                session.add(_pending_row(f"https://a.test/{n}", "Зенит подписал контракт", 600))
            await session.commit()
        resent, _ = await alerts_module.AlertService().retry_pending()
        return resent

    assert run_with_db(scenario) == limit
    assert len(bot.messages) == limit


def test_init_db_runs_the_migration(tmp_path, monkeypatch):
    """
    Раньше тест звал помощника напрямую и боевой путь не проверял: уберите
    вызов из init_db — и всё остаётся зелёным, а на живой базе первый запрос
    падает посреди работы.
    """
    import sqlite3

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core import database as db_module

    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.execute("""CREATE TABLE news_items (
        id INTEGER PRIMARY KEY, url TEXT, source TEXT, title TEXT,
        dt_pub_utc REAL, dt_detect_utc REAL, is_strict BOOLEAN, in_digest BOOLEAN)""")
    con.commit()
    con.close()

    async def go():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        monkeypatch.setattr(db_module, "engine", engine)
        await db_module.init_db()
        await engine.dispose()

    asyncio.run(go())

    con = sqlite3.connect(db_path)
    columns = {row[1] for row in con.execute("PRAGMA table_info(news_items)")}
    indexes = {row[1] for row in con.execute("PRAGMA index_list(news_items)")}
    con.close()
    assert "alert_pending" in columns
    # Имена закреплены списком, а не взяты из самого модуля: перебор по
    # _ADDED_INDEXES был бы верен и после удаления записи оттуда — тест
    # обезоружил бы сам себя. Каждый индекс здесь закрывает измеренный полный
    # скан, см. EXPLAIN QUERY PLAN в database.py.
    expected = {
        "ix_news_items_alert_pending",  # джоба повтора ходит по долгам
        "ix_news_items_dt_detect_utc",  # счётчики панели и итоги дня
        "ix_news_items_queue",  # очередь дайджеста, самый частый
    }
    missing = expected - indexes
    assert not missing, f"на живой базе не создались индексы: {sorted(missing)}"
    # И наоборот: объявленное в модуле обязано доезжать до базы.
    for name in db_module._ADDED_INDEXES:
        assert name in indexes, f"индекс {name} объявлен, но не создан"


def test_retry_clears_only_the_debt_it_delivered(run_with_db, monkeypatch):
    """
    «Отправили одну — списали долг у всех»: при единственной строке в базе
    такая потеря неотличима от нормы, поэтому строк здесь две, и вторая
    отправка срывается.
    """

    class _FailsAfterFirst:
        def __init__(self):
            self.messages = []

        async def send_message(self, chat_id, text, **kwargs):
            if self.messages:
                raise RuntimeError("telegram недоступен")
            self.messages.append(text)

    monkeypatch.setattr(alerts_module, "bot", _FailsAfterFirst())

    async def scenario(maker):
        async with maker() as session:
            session.add(_pending_row("https://a.test/first", "Зенит подписал контракт", 600))
            session.add(_pending_row("https://a.test/second", "Зенит объявил о травме", 500))
            await session.commit()
        resent, _ = await alerts_module.AlertService().retry_pending()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return resent, {r.url: r.alert_pending for r in rows}

    resent, debts = run_with_db(scenario)
    assert resent == 1
    assert debts["https://a.test/first"] is False
    assert debts["https://a.test/second"] is True, "чужой долг снимать нельзя"


# ---------- блок «Главное» в дайджесте ----------
#
# Шапка объявляла «Важных новостей: 1» и на этом замолкала: какая именно —
# приходилось искать среди трёх десятков строк, сгруппированных по источнику.
# Оценить её было нечем: кнопки висели только под мгновенным алертом, а он мог
# и не дойти — ровно так 12 сентября и случилось, сеть моргнула.


def _digest_text(run_with_db, monkeypatch, titles, source="Championat"):
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            source, [_item(f"https://a.test/{n}", title) for n, title in enumerate(titles)]
        )
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    return bot


def test_important_news_goes_to_the_top_of_the_digest(run_with_db, monkeypatch):
    """Важное — первым, а не там, куда его положит алфавит источников."""
    bot = _digest_text(
        run_with_db,
        monkeypatch,
        [
            "Зенит провёл открытую тренировку",
            "Зенит официально подписал контракт с нападающим",
            "Болельщики Зенита выбрали лучшего игрока",
        ],
    )
    text = bot.messages[0]
    assert "🔔 <b>Главное</b>" in text
    assert text.index("подписал контракт") < text.index("открытую тренировку"), (
        "важная новость обязана стоять выше рядовых"
    )
    assert text.index("Главное") < text.index("Championat"), "блок идёт до списка по источникам"


def test_the_important_item_is_not_repeated_below(run_with_db, monkeypatch):
    """Иначе одна новость показана дважды в одном сообщении."""
    bot = _digest_text(
        run_with_db,
        monkeypatch,
        [
            "Зенит официально подписал контракт с нападающим",
            "Зенит провёл открытую тренировку",
        ],
    )
    assert bot.messages[0].count("подписал контракт") == 1


def test_the_highlight_names_its_source(run_with_db, monkeypatch):
    """Вынесенная наверх новость теряет подпись источника — возвращаем её в строку."""
    bot = _digest_text(
        run_with_db,
        monkeypatch,
        ["Зенит официально подписал контракт с нападающим"],
        source="Sovsport",
    )
    assert "— Sovsport</i>" in bot.messages[0]


def test_the_digest_carries_rating_buttons_for_the_important(run_with_db, monkeypatch):
    """
    Оценить можно было только то, что пришло алертом. Алерт мог не дойти, и
    новость оставалась без единой кнопки — а разметка нужна для обучения.
    """
    bot = _BotRecorder()
    keyboards = []

    async def send(chat_id, text, **kwargs):
        bot.messages.append(text)
        keyboards.append(kwargs.get("reply_markup"))

    monkeypatch.setattr(digest_module, "bot", type("B", (), {"send_message": staticmethod(send)})())
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                _item("https://a.test/2", "Зенит провёл открытую тренировку"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return {i.title: i.id for i in rows.scalars().all()}

    ids = run_with_db(scenario)
    kb = keyboards[0]
    assert kb is not None, "под дайджестом обязаны быть кнопки оценки"
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    important_id = ids["Зенит официально подписал контракт с нападающим"]
    assert data == [f"fbd:1:{important_id}", f"fbd:0:{important_id}"]
    for d in data:
        assert len(d.encode()) <= 64, "Telegram режет callback_data на 64 байтах"


def test_an_ordinary_digest_has_no_buttons(run_with_db, monkeypatch):
    """Кнопки под каждой строкой — стена; они только у вынесенных наверх."""
    keyboards = []

    async def send(chat_id, text, **kwargs):
        keyboards.append(kwargs.get("reply_markup"))

    monkeypatch.setattr(digest_module, "bot", type("B", (), {"send_message": staticmethod(send)})())
    _force_day(monkeypatch)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/1", "Зенит провёл открытую тренировку")]
        )
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert keyboards[0] is None


def test_highlights_are_capped(run_with_db, monkeypatch):
    """Больше трёх — это уже не «главное», а второй дайджест и стена кнопок."""
    monkeypatch.setattr(digest_module.DigestService, "MAX_HIGHLIGHTS", 2)
    bot = _digest_text(
        run_with_db,
        monkeypatch,
        [
            "Зенит официально подписал контракт с нападающим",
            "Зенит объявил о травме Вендела",
            "Зенит объявил об уходе главного тренера",
        ],
    )
    text = bot.messages[0]
    block = text.split("Главное")[1].split("📊")[0]
    assert block.count("<b>1.</b>") == 1 and block.count("<b>2.</b>") == 1
    assert "<b>3.</b>" not in block


def test_highlights_are_marked_sent(run_with_db, monkeypatch):
    """
    Вынесенное наверх не попадает ни в одну группу источников. Не включить его
    в список отправленного — значит показывать его в каждом выпуске вечно.
    """
    _digest_text(run_with_db, monkeypatch, ["Зенит официально подписал контракт с нападающим"])

    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            return [i.in_digest for i in rows.scalars().all()]

    # Отдельная база у второго вызова, поэтому проверяем внутри первого прогона.
    bot2 = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot2)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def full(maker):
        await _Parser().save_items(
            "Championat",
            [_item("https://a.test/1", "Зенит официально подписал контракт с нападающим")],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = await session.execute(select(NewsItem))
            marked = [i.in_digest for i in rows.scalars().all()]
        await digest_module.DigestService().generate_digest()
        return marked, len(bot2.messages)

    marked, messages = run_with_db(full)
    assert all(marked), "важная новость обязана быть помечена отправленной"
    assert messages == 1, "второй выпуск не должен повторять её"


def test_the_counter_follows_the_alert_threshold(run_with_db, monkeypatch):
    """
    Счётчик считал по захардкоженной двойке. После подъёма ALERT_MIN_LEVEL до
    трёх он обещал «важных: 1» там, где важным по нашему же определению не было
    ничего.
    """
    # Уровень 2: ключевик есть, «Зенит» упомянут, но подлежащее не он.
    second_level = "«Динамо» объявило о новом трансфере, намекнув, что «Зениту» помогают судьи"
    from app.services import importance as importance_module

    assert importance_module.score(second_level)[0] == 2, "образец сменил уровень"

    monkeypatch.setattr(digest_module.settings, "ALERT_MIN_LEVEL", 4)
    bot = _digest_text(run_with_db, monkeypatch, [second_level, "Зенит провёл открытую тренировку"])
    assert "Главное" not in bot.messages[0], (
        "при пороге 4 новость второго уровня важной не считается"
    )


def test_a_lower_threshold_widens_what_counts_as_important(run_with_db, monkeypatch):
    """Обратная половина: при пороге 2 та же новость попадает в «Главное»."""
    second_level = "«Динамо» объявило о новом трансфере, намекнув, что «Зениту» помогают судьи"
    monkeypatch.setattr(digest_module.settings, "ALERT_MIN_LEVEL", 2)
    bot = _digest_text(run_with_db, monkeypatch, [second_level, "Зенит провёл открытую тренировку"])
    assert "Главное" in bot.messages[0]


def test_only_the_first_part_carries_the_buttons(run_with_db, monkeypatch):
    """
    Одна и та же пара кнопок под каждой частью — это две записи об одной
    новости и путаница, какую из них считать.
    """
    keyboards = []

    async def send(chat_id, text, **kwargs):
        keyboards.append(kwargs.get("reply_markup"))

    monkeypatch.setattr(digest_module, "bot", type("B", (), {"send_message": staticmethod(send)})())
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                _item("https://a.test/2", "Зенит провёл открытую тренировку"),
                _item("https://a.test/3", "Болельщики Зенита выбрали лучшего игрока"),
            ],
        )
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert len(keyboards) >= 2, "нужны минимум две части, иначе тест ничего не различает"
    assert keyboards[0] is not None
    assert all(kb is None for kb in keyboards[1:]), "кнопки только под первой частью"


def test_a_digest_part_never_exceeds_the_telegram_limit(run_with_db, monkeypatch):
    """
    Длину собранного сообщения не проверял ни один тест, а защита была: блок
    «Главное» уезжает в первую часть, и место под него резервируется. Без
    резерва реалистичный выпуск давал 4856 символов против лимита 4096 —
    отправка падает, ничего не помечается, следующий запуск собирает тот же
    набор и падает так же, пока новости не выпадут из окна.

    Оба многочастных теста ставят MESSAGE_BUDGET = 1, при котором каждая
    строка и так уезжает отдельным сообщением, — резерв там ни на что не влияет.
    """
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    long_tail = "-".join(["zenit-lokomotiv-rpl-tur-obzor-matcha"] * 3)
    important = [
        _item(
            f"https://www.sport-express.ru/football/rfpl/news/{long_tail}-{n}",
            "Зенит официально объявил о подписании контракта с нападающим "
            "сборной Бразилии на правах аренды до конца сезона " + "и" * 20,
        )
        for n in range(3)
    ]
    ordinary = [
        _item(
            f"https://www.championat.com/football/news-{n}-{long_tail}.html",
            f"«Зенит» — «Локомотив»: подробности матча, эпизод номер {n}, "
            f"разбор и мнения экспертов",
        )
        for n in range(90)
    ]

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/seed", "Зенит провёл тренировку")]
        )
        await _Parser().save_items("SportExpress", important)
        await _Parser().save_items("Championat", ordinary)
        async with maker() as session:
            items = (
                (await session.execute(select(NewsItem).where(NewsItem.in_digest == False)))  # noqa: E712
                .scalars()
                .all()
            )
        service = digest_module.DigestService()
        scored = [(i, *digest_module.importance.score(i.title)) for i in items]
        scored.sort(key=lambda t: -t[1])
        parts, _ = service._build_parts(scored, {})
        return [len(text) for text, _, _ in parts], len(parts)

    lengths, count = run_with_db(scenario)
    limit = digest_module.DigestService.TELEGRAM_LIMIT
    assert all(n <= limit for n in lengths), (
        f"часть длиннее лимита Telegram: {lengths}, предел {limit}"
    )
    # Одной проверки длины мало: аварийная защита выбрасывает переполненную
    # часть целиком, и «все части в пределах лимита» становится верным само
    # собой. Признак беды — пропавшая часть: данных здесь хватает на обе.
    assert count == digest_module.settings.MAX_DIGEST_PARTS, (
        f"собралась {count} часть вместо {digest_module.settings.MAX_DIGEST_PARTS} — "
        f"значит бюджет посчитан неверно и часть выброшена аварийной защитой"
    )


def test_an_oversized_highlight_block_is_trimmed(run_with_db, monkeypatch):
    """
    Число важных ограничено, длина — нет: заголовок режется, а URL, подпись
    источника и пометка о дублях не режутся ничем. Без потолка блок съедал весь
    бюджет и первая часть переваливала за лимит.
    """
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())
    monkeypatch.setattr(digest_module.DigestService, "HIGHLIGHT_BUDGET", 400)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/seed", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item(
                    "https://a.test/" + "x" * 200 + str(n),
                    "Зенит официально подписал контракт с нападающим номер " + str(n),
                )
                for n in range(3)
            ],
        )
        async with maker() as session:
            items = (
                (await session.execute(select(NewsItem).where(NewsItem.in_digest == False)))  # noqa: E712
                .scalars()
                .all()
            )
        service = digest_module.DigestService()
        scored = [(i, *digest_module.importance.score(i.title)) for i in items]
        scored.sort(key=lambda t: -t[1])
        parts, _ = service._build_parts(scored, {})
        return parts

    parts = run_with_db(scenario)
    text, items, keyboard = parts[0]
    # Строки блока пронумерованы — по номерам его размер и считаем.
    numbered = sum(1 for n in range(1, 4) if f"<b>{n}.</b>" in text)
    assert numbered < 3, f"блок обязан ужаться под потолок, а в нём {numbered} строк"
    assert numbered >= 1, "хотя бы одна важная новость должна остаться наверху"
    assert len(text) <= digest_module.DigestService.TELEGRAM_LIMIT
    assert keyboard is not None and len(keyboard.inline_keyboard) == numbered, (
        "кнопок ровно столько, сколько строк осталось в блоке"
    )
    # Выброшенное из блока не теряется: оно возвращается в список по источникам.
    all_items = [item for _, part_items, _ in parts for item in part_items]
    assert len(all_items) == 4, (
        f"ни одна новость не должна пропасть при усечении блока, осталось {len(all_items)}"
    )


def test_the_part_counter_includes_the_highlights(run_with_db, monkeypatch):
    """
    «В этой части: X из N» занижало N на число вынесенных наверх — читатель
    видел бы, что новостей меньше, чем их есть.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/0", "Зенит провёл тренировку")]
        )
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                _item("https://a.test/2", "Зенит провёл открытую тренировку"),
                _item("https://a.test/3", "Болельщики Зенита выбрали лучшего игрока"),
            ],
        )
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert any("из 3 новостей" in m for m in bot.messages), (
        f"в знаменателе должны быть все новости выпуска, включая важные: {bot.messages}"
    )


def test_two_digests_cannot_go_out_at_once(run_with_db, monkeypatch):
    """
    Выпуск собирается из трёх мест: интервальная джоба, утренний крон и кнопка
    админки. max_instances у планировщика защищает джобу только от самой себя,
    а generate_digest читает очередь, отправляет и лишь потом помечает. Два
    одновременных вызова выбирали один набор и слали в канал два одинаковых
    выпуска — самый вероятный сценарий: владелец жмёт кнопку, пока идёт
    плановый выпуск.
    """
    sent = []

    class _SlowBot:
        async def send_message(self, chat_id, text, **kwargs):
            # Пауза расширяет окно гонки: без замка второй вызов успевает
            # прочитать ту же очередь, пока первый ещё отправляет.
            await asyncio.sleep(0.05)
            sent.append(text)

    monkeypatch.setattr(digest_module, "bot", _SlowBot())
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт"),
                _item("https://a.test/2", "Зенит провёл открытую тренировку"),
            ],
        )
        service = digest_module.DigestService()
        return await asyncio.gather(service.generate_digest(), service.generate_digest())

    outcomes = run_with_db(scenario)
    assert len(sent) == 1, f"в канал ушло {len(sent)} выпуска вместо одного"
    assert digest_module.DigestOutcome.NOTHING in outcomes, (
        f"второй вызов должен обнаружить пустую очередь, а вернул {outcomes}"
    )


def test_the_night_boundary_follows_the_morning_hour(monkeypatch):
    """
    Панель и приветствие печатают MORNING_DIGEST_HOUR, а дайджест держал
    восьмёрку в коде: при смене настройки интерфейс обещал одно, бот делал
    другое.
    """
    import pytz

    service = digest_module.DigestService()
    monkeypatch.setattr(digest_module.settings, "MORNING_DIGEST_HOUR", 11)
    monkeypatch.setattr(digest_module.settings, "TZ", "Europe/Moscow")

    class _Clock:
        @staticmethod
        def now(tz=None):
            return datetime(2026, 9, 12, 9, 30, tzinfo=pytz.timezone("Europe/Moscow"))

    monkeypatch.setattr(digest_module, "datetime", _Clock)
    assert service.is_night_mode() is True, "в 09:30 при утреннем часе 11 ночной режим ещё идёт"


def test_a_multiline_headline_is_flattened(run_with_db, monkeypatch):
    """
    selectolax отдаёт текст узла вместе с переносами и отступами чужой вёрстки,
    а strip() снимает только края. Многострочный заголовок доезжал в лог, где
    формат «время - модуль - уровень - сообщение» не экранируется: вторая
    строка становилась неотличима от настоящей записи — ровно тогда, когда лог
    читают при разборе поломки.
    """
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())
    ragged = "Зенит объявил\n    о переходе\t полузащитника"

    async def scenario(maker):
        await _Parser().save_items("Championat", [_item("https://a.test/1", ragged)])
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().all()

    rows = run_with_db(scenario)
    assert rows, "новость должна сохраниться"
    stored = rows[0].title
    assert "\n" not in stored and "\t" not in stored, f"перенос уцелел: {stored!r}"
    assert stored == "Зенит объявил о переходе полузащитника"


class _PartialBot:
    """
    Роняет отправку на заданных попытках, остальные пропускает.

    «Падает начиная с N-го» для проверки обрыва не годится: тогда и с break, и
    с continue в канал уходит одно сообщение, и мутация неотличима. Ронять надо
    ровно одну попытку, оставив следующую рабочей.
    """

    def __init__(self, fail_on=(2,)):
        self.messages, self.attempts, self.fail_on = [], 0, set(fail_on)

    async def send_message(self, chat_id, text, **kwargs):
        self.attempts += 1
        if self.attempts in self.fail_on:
            raise RuntimeError("telegram недоступен")
        self.messages.append(text)


def test_a_failed_part_is_not_marked_sent(run_with_db, monkeypatch):
    """
    Инвариант проекта: ничего не помечать отправленным, пока отправка не
    удалась. В парсерах он закрыт тестами, в дайджесте — не был.

    Оба прежних теста на сбой клали ОДНУ новость: одна часть, отправка падает,
    помечать нечего, выход по «ничего не ушло». Сценарий «первая часть ушла,
    вторая упала» не проверялся ни разу — а новости теряются именно там.
    """
    bot = _PartialBot(fail_on=(2,))
    monkeypatch.setattr(digest_module, "bot", bot)
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит провёл открытую тренировку"),
                _item("https://a.test/2", "Болельщики Зенита выбрали лучшего игрока"),
            ],
        )
        await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
        return {r.url: r.in_digest for r in rows}

    marked = run_with_db(scenario)
    assert len(bot.messages) == 1, "первая часть ушла, вторая — нет"
    assert sum(1 for v in marked.values() if v) == 1, (
        f"помечена должна быть ровно доставленная новость, а помечено: {marked}"
    )


def test_a_failed_part_stops_the_issue(run_with_db, monkeypatch):
    """
    При сбое части выпуск обрывается, а не продолжается следующей. Иначе части
    уедут в канал с дырой посередине: читатель увидит «часть 1 из 3» и «часть 3
    из 3», а пропавшее вернётся следующим выпуском вперемешку.
    """
    bot = _PartialBot(fail_on=(2,))
    monkeypatch.setattr(digest_module, "bot", bot)
    monkeypatch.setattr(digest_module.DigestService, "MESSAGE_BUDGET", 1)
    monkeypatch.setattr(digest_module.settings, "MAX_DIGEST_PARTS", 3)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        await _Parser().save_items(
            "Championat",
            [
                _item(f"https://a.test/{n}", t)
                for n, t in enumerate(
                    [
                        "Зенит провёл открытую тренировку",
                        "Болельщики Зенита выбрали лучшего игрока",
                        "Зенит показал новую форму",
                    ]
                )
            ],
        )
        await digest_module.DigestService().generate_digest()

    run_with_db(scenario)
    assert bot.attempts == 2, "после сбоя второй части третью пробовать не должны"
    assert len(bot.messages) == 1, (
        f"после сбоя части выпуск должен оборваться, а ушло {len(bot.messages)}"
    )


def test_collapsed_duplicates_are_marked_with_their_representative(run_with_db, monkeypatch):
    """
    Схлопнутый дубль уезжает вместе с представителем. Не пометить его значит
    перебирать его в каждом следующем выпуске вечно — он никогда не попадёт в
    сообщение сам и никогда не устареет по окну, пока его не спишет retire_stale.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    async def scenario(maker):
        # Схлопывание включается только при достаточной истории: на десятке
        # заголовков даже «лига чемпионов» выглядит редким словом, поэтому в
        # dedup стоит порог MIN_IDF_DOCS. Набиваем историю уже отправленным.
        async with maker() as session:
            for n in range(dedup.MIN_IDF_DOCS + 5):
                session.add(
                    NewsItem(
                        url=f"https://a.test/history/{n}",
                        source="Championat",
                        title=f"Зенит провёл тренировку номер {n} перед матчем тура",
                        dt_pub_utc=1789000000.0,
                        dt_detect_utc=1789000000.0,
                        in_digest=True,
                    )
                )
            await session.commit()

        await _Parser().save_items(
            "Championat",
            [_item("https://a.test/1", "Семак сообщил, что Вендел не сыграет с «Локомотивом»")],
        )
        await _Parser().save_items(
            "SportExpress",
            [_item("https://a.test/2", "Семак сообщил, что Вендел не сыграет с «Локомотивом»")],
        )
        # force: в паре меньше DIGEST_MIN_ITEMS, а тест про пометку схлопнутого
        # дубля — то есть про поведение ПОСЛЕ решения об отправке.
        await digest_module.DigestService().generate_digest(force=True)
        async with maker() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsItem).where(
                            NewsItem.url.in_(["https://a.test/1", "https://a.test/2"])
                        )
                    )
                )
                .scalars()
                .all()
            )
        return {r.url: r.in_digest for r in rows}, bot.messages

    marked, messages = run_with_db(scenario)
    assert len(messages) == 1
    assert messages[0].count("</a>") == 1, "дубль обязан схлопнуться в одну строку"
    assert all(marked.values()), f"схлопнутый дубль остался непомеченным: {marked}"


def test_a_failed_commit_is_not_reported_as_sent(run_with_db, monkeypatch):
    """
    Сообщение уже в канале, а пометка не записалась — следующий цикл повторит
    выпуск. Исход обязан быть FAILED: на SENT кнопка админки отрапортует
    «отправлено», и причину повтора искать будет негде.
    """
    bot = _BotRecorder()
    monkeypatch.setattr(digest_module, "bot", bot)
    _force_day(monkeypatch)
    monkeypatch.setattr(base_module, "alert_service", _AlertRecorder())

    class _FailsNthCommit:
        """
        Сессия, у которой падает N-й commit.

        Дайджест коммитит дважды в одной сессии: сначала списывает
        нерелевантное, потом помечает отправленное. Ломать надо именно второй —
        первый обязан пройти, иначе выпуск не доедет до отправки и тест будет
        проверять не то.
        """

        def __init__(self, ctx, fail_on=2):
            self._ctx, self._fail_on, self._n = ctx, fail_on, 0

        async def __aenter__(self):
            session = await self._ctx.__aenter__()
            real = session.commit

            async def counting():
                self._n += 1
                if self._n >= self._fail_on:
                    raise RuntimeError("база недоступна")
                return await real()

            session.commit = counting
            return session

        async def __aexit__(self, *exc):
            return await self._ctx.__aexit__(*exc)

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item("https://a.test/1", "Зенит провёл открытую тренировку")]
        )
        monkeypatch.setattr(digest_module, "async_session", lambda: _FailsNthCommit(maker()))
        return await digest_module.DigestService().generate_digest()

    outcome = run_with_db(scenario)
    assert outcome == digest_module.DigestOutcome.FAILED, (
        f"сбой записи пометок обязан вернуть FAILED, а вернул {outcome}"
    )


def test_the_queue_comes_back_in_publication_order(run_with_db, monkeypatch):
    """
    Внутри одной важности порядок строк в выпуске — это порядок публикации.
    Сортировка по важности устойчива, так что потеря order_by перемешала бы
    новости внутри источника произвольно, по порядку вставки в базу.
    """
    import time as _time

    now = _time.time()

    async def scenario(maker):
        async with maker() as session:
            for n, age in enumerate([100, 300, 200]):
                session.add(
                    NewsItem(
                        url=f"https://a.test/{n}",
                        source="Championat",
                        title=f"Зенит провёл тренировку номер {n}",
                        dt_pub_utc=now - age,
                        dt_detect_utc=now,
                        in_digest=False,
                    )
                )
            await session.commit()
        items = await digest_module.DigestService()._pending_items()
        return [i.url for i in items]

    order = run_with_db(scenario)
    assert order == ["https://a.test/1", "https://a.test/2", "https://a.test/0"], (
        f"очередь обязана идти по дате публикации, а пришла {order}"
    )


def test_cleanup_counts_what_was_actually_deleted(run_with_db, monkeypatch):
    """
    Число в ответе оператору считается по факту удаления, а не по длине списка
    к удалению. Между выборкой страницы и запросом на удаление строка могла
    исчезнуть — при двух чистках подряд или при работающем рядом боте. Тогда
    отчёт «удалено N» оказался бы завышенным.
    """

    async def scenario(maker):
        async with maker() as session:
            session.add(
                NewsItem(
                    url="https://a.test/junk",
                    source="X",
                    title="Теннисистка вышла в четвертьфинал",
                    dt_pub_utc=0,
                    dt_detect_utc=0,
                )
            )
            await session.commit()
            real_id = (await session.execute(select(NewsItem.id))).scalars().first()

        # К удалению заявлены две строки, а существует одна: вторую как будто
        # уже унесли между выборкой и удалением.
        monkeypatch.setattr(
            maintenance, "_doomed", staticmethod(lambda rows: [real_id, real_id + 999])
        )
        return await maintenance.cleanup_irrelevant()

    deleted = run_with_db(scenario)
    assert deleted == 1, f"отчёт обязан считать удалённое по факту, а сообщил об {deleted}"


def test_collapse_returns_the_representative_and_its_duplicates(run_with_db):
    """
    Схлопывание отдаёт и оставшихся, и карту дублей: по ней строка получает
    пометку «(также: …)», а сами дубли помечаются отправленными вместе с
    представителем. Потеря карты тихо вернула бы их в каждый следующий выпуск.
    """
    from app.services import importance

    async def scenario(maker):
        async with maker() as session:
            for n in range(dedup.MIN_IDF_DOCS + 5):
                session.add(
                    NewsItem(
                        url=f"https://a.test/history/{n}",
                        source="Championat",
                        title=f"Зенит провёл тренировку номер {n} перед матчем тура",
                        dt_pub_utc=0,
                        dt_detect_utc=0,
                        in_digest=True,
                    )
                )
            same = "Семак сообщил, что Вендел не сыграет с «Локомотивом»"
            for n, source in enumerate(("Championat", "SportExpress")):
                session.add(
                    NewsItem(
                        url=f"https://a.test/dup{n}",
                        source=source,
                        title=same,
                        dt_pub_utc=0,
                        dt_detect_utc=0,
                    )
                )
            session.add(
                NewsItem(
                    url="https://a.test/other",
                    source="Sovsport",
                    title="Зенит объявил об аренде вратаря в «Оренбург»",
                    dt_pub_utc=0,
                    dt_detect_utc=0,
                )
            )
            await session.commit()

            items = (
                (await session.execute(select(NewsItem).where(NewsItem.in_digest == False)))  # noqa: E712
                .scalars()
                .all()
            )
            scored = [(i, *importance.score(i.title)) for i in items]
            scored.sort(key=lambda t: -t[1])
            return await dedup.collapse(scored, session)

    deduped, duplicates = run_with_db(scenario)
    assert len(deduped) == 2, f"два события из трёх новостей, а вышло {len(deduped)}"
    assert len(duplicates) == 1, "карта дублей обязана содержать одну группу"
    ((head_id, others),) = duplicates.items()
    assert len(others) == 1
    assert head_id in {item.id for item, _, _ in deduped}, (
        "ключ карты — представитель, оставшийся в выпуске"
    )


# ---------- порог накопления дайджеста ----------
#
# 29% выпусков за всю историю содержали ровно ОДНУ новость: джоба просыпалась
# раз в полчаса и отправляла всё, что накопилось, без нижнего порога. Выпуск из
# одной новости — это не дайджест, а медленный алерт с лишней шапкой.
#
# Придержать неважное безопасно: важное (уровень >= 3) уходит мгновенным
# алертом отдельно и дайджеста не ждёт.


def _digest_row(n, minutes_ago=5):
    import time as _time

    moment = _time.time() - minutes_ago * 60
    return NewsItem(
        url=f"https://a.test/acc{n}",
        source="Championat",
        title=f"Зенит объявил о продлении контракта с игроком {n}",
        dt_pub_utc=moment,
        dt_detect_utc=moment,
    )


def test_a_thin_queue_waits_instead_of_going_out(run_with_db, monkeypatch):
    """Двух новостей мало для выпуска — они ждут следующего окна, а не уходят."""
    from app.services import digest as digest_module

    sent = []

    class _Bot:
        async def send_message(self, **kw):
            sent.append(kw)
            raise AssertionError("тонкая очередь не должна уходить в канал")

    monkeypatch.setattr(digest_module, "bot", _Bot())
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 3, raising=False)

    async def scenario(maker):
        async with maker() as session:
            for n in range(2):
                session.add(_digest_row(n))
            await session.commit()
        outcome = await digest_module.DigestService().generate_digest()
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
            return outcome, [r.in_digest for r in rows]

    outcome, marks = run_with_db(scenario)
    assert outcome == digest_module.DigestOutcome.WAITING, (
        f"две новости должны копиться, а не уходить: {outcome}"
    )
    assert not any(marks), "придержанное не помечается отправленным"
    assert sent == []


def test_the_threshold_releases_the_whole_queue(run_with_db, monkeypatch):
    """Третья новость выпускает выпуск, и в нём все три, а не одна последняя."""
    from app.services import digest as digest_module

    sent = []

    class _Bot:
        async def send_message(self, **kw):
            sent.append(kw["text"])
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": -100})()})()

    monkeypatch.setattr(digest_module, "bot", _Bot())
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 3, raising=False)

    async def scenario(maker):
        async with maker() as session:
            for n in range(3):
                session.add(_digest_row(n))
            await session.commit()
        return await digest_module.DigestService().generate_digest()

    outcome = run_with_db(scenario)
    assert outcome == digest_module.DigestOutcome.SENT, f"три новости должны уйти: {outcome}"
    body = "\n".join(sent)
    for n in range(3):
        assert f"игроком {n}" in body, f"новость {n} обязана быть в выпуске: {body[:300]}"


def test_a_thin_queue_goes_out_once_it_has_waited_long_enough(run_with_db, monkeypatch):
    """
    Страховка от «две новости висят до утра»: если самая старая ждёт дольше
    порога, выпуск уходит любого размера.
    """
    from app.services import digest as digest_module

    sent = []

    class _Bot:
        async def send_message(self, **kw):
            sent.append(kw["text"])
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": -100})()})()

    monkeypatch.setattr(digest_module, "bot", _Bot())
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 3, raising=False)
    monkeypatch.setattr(settings, "DIGEST_MAX_HOLD_HOURS", 3, raising=False)

    async def scenario(maker):
        async with maker() as session:
            session.add(_digest_row(0, minutes_ago=4 * 60))
            session.add(_digest_row(1, minutes_ago=10))
            await session.commit()
        return await digest_module.DigestService().generate_digest()

    outcome = run_with_db(scenario)
    assert outcome == digest_module.DigestOutcome.SENT, (
        f"провисевшее дольше порога уходит любого размера: {outcome}"
    )
    assert len(sent) == 1


def test_the_admin_button_ignores_the_threshold(run_with_db, monkeypatch):
    """Кнопка админки и утренний крон зовут с force — порог их не касается."""
    from app.services import digest as digest_module

    sent = []

    class _Bot:
        async def send_message(self, **kw):
            sent.append(kw["text"])
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": -100})()})()

    monkeypatch.setattr(digest_module, "bot", _Bot())
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", 3, raising=False)

    async def scenario(maker):
        async with maker() as session:
            session.add(_digest_row(0))
            await session.commit()
        return await digest_module.DigestService().generate_digest(force=True)

    assert run_with_db(scenario) == digest_module.DigestOutcome.SENT
    assert len(sent) == 1


def test_a_single_item_digest_shows_one_time_not_a_zero_span(run_with_db, monkeypatch):
    """
    Шапка печатала минимум и максимум времени публикации. При одной новости они
    совпадали, и выходило «(09:52 — 09:52)» — окно нулевой длины, выглядящее
    как поломка.
    """
    from app.services import digest as digest_module

    sent = []

    class _Bot:
        async def send_message(self, **kw):
            sent.append(kw["text"])
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": -100})()})()

    monkeypatch.setattr(digest_module, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            session.add(_digest_row(0))
            await session.commit()
        return await digest_module.DigestService().generate_digest(force=True)

    run_with_db(scenario)
    head = sent[0].splitlines()[0]
    assert "—" not in head, f"при одной новости диапазон не печатается: {head}"
    import re

    assert re.search(r"\(\d{2}:\d{2}\)", head), f"время выпуска должно остаться: {head}"


def test_the_shipped_threshold_actually_holds_a_thin_queue(run_with_db, monkeypatch):
    """
    Порог берётся из ПОСТАВЛЯЕМОЙ настройки, а не из подмены.

    Остальные тесты порога ставят значение себе сами, а фикстура модуля убирает
    его для всех прочих — значит замена DIGEST_MIN_ITEMS на единицу не покраснела
    бы ни одним тестом. Этот берёт число из самого класса настроек и строит
    сценарий от него: при поставляемой тройке кладутся две новости и обязаны
    ждать, при подменённой единице класть было бы нечего и исход стал бы другим.

    Ровно та дыра, которую разбор мутациями нашёл у MAX_HIGHLIGHTS.
    """
    from app.core.config import Settings
    from app.services import digest as digest_module

    shipped = Settings.model_fields["DIGEST_MIN_ITEMS"].default
    monkeypatch.setattr(settings, "DIGEST_MIN_ITEMS", shipped)
    monkeypatch.setattr(
        settings, "DIGEST_MAX_HOLD_HOURS", Settings.model_fields["DIGEST_MAX_HOLD_HOURS"].default
    )

    class _Bot:
        async def send_message(self, **kw):
            raise AssertionError("очередь ниже поставляемого порога не должна уходить")

    monkeypatch.setattr(digest_module, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            for n in range(shipped - 1):
                session.add(_digest_row(n))
            await session.commit()
        return await digest_module.DigestService().generate_digest()

    assert run_with_db(scenario) == digest_module.DigestOutcome.WAITING, (
        f"{shipped - 1} новостей при поставляемом пороге {shipped} обязаны ждать"
    )


# ---------- уровень важности хранится, а не пересчитывается ----------
#
# Тарифы подписки отличаются уровнем важности («только срочное» / «важное» /
# «всё»). Раньше у новости хранился только булев is_strict, а уровень 0..4
# считался на лету из заголовка и нигде не оставался — фильтровать по нему
# запросом было нечем.


def test_a_saved_item_carries_its_importance_level(run_with_db, monkeypatch):
    """Уровень записывается при сохранении и совпадает с тем, что даёт оценка."""
    from app.services import importance
    from app.services.parser import base as base_module

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)
    title = "«Зенит» объявил о переходе Жерсона"

    async def scenario(maker):
        await _Parser().save_items("Championat", [_item("https://a.test/lvl", title)])
        async with maker() as session:
            row = (
                await session.execute(select(NewsItem).where(NewsItem.url == "https://a.test/lvl"))
            ).scalar_one()
            return row.importance_level

    stored = run_with_db(scenario)
    expected = importance.score(title)[0]
    assert stored == expected, f"сохранён уровень {stored}, а оценка даёт {expected}"
    assert stored > 0, "для этого заголовка уровень обязан быть ненулевым"


def test_the_stored_level_agrees_with_the_alert_decision(run_with_db, monkeypatch):
    """
    Хранимый уровень и решение об алерте не должны разъезжаться.

    Порог живёт в одном месте — importance.alerts_at. Если сохранять уровень
    одним путём, а решать об алерте другим, получим новость с уровнем 4 и
    is_strict=False, и тариф «только срочное» будет врать.
    """
    from app.services import importance
    from app.services.parser import base as base_module

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    monkeypatch.setattr(settings, "ENABLE_INSTANT_ALERTS", False)
    titles = [
        "«Зенит» объявил о переходе Жерсона",
        "Семак рассказал о погоде в Санкт-Петербурге",
        "Кассьерра получил травму в матче с «Динамо»",
    ]

    async def scenario(maker):
        await _Parser().save_items(
            "Championat", [_item(f"https://a.test/agree{n}", t) for n, t in enumerate(titles)]
        )
        async with maker() as session:
            rows = (await session.execute(select(NewsItem))).scalars().all()
            return [(r.title, r.importance_level, r.is_strict) for r in rows]

    for title, level, strict in run_with_db(scenario):
        assert strict == importance.alerts_at(level), (
            f"уровень {level} и is_strict={strict} разъехались на «{title[:50]}»"
        )


def test_the_level_column_is_added_to_an_existing_database(tmp_path):
    """
    Колонка доносится миграцией на живую базу.

    create_all() создаёт недостающие ТАБЛИЦЫ, а существующую не трогает вовсе:
    без записи в _ADDED_COLUMNS новый столбец на боевой базе не появился бы, и
    первый же запрос упал бы посреди работы, а не при старте.
    """
    import asyncio
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE news_items (
        id INTEGER PRIMARY KEY, url TEXT, source TEXT, title TEXT,
        dt_pub_utc REAL, dt_detect_utc REAL, is_strict BOOLEAN,
        alert_pending BOOLEAN, in_digest BOOLEAN)""")
    con.execute("INSERT INTO news_items (url, title) VALUES ('https://a.test/old', 'старая')")
    con.commit()
    con.close()

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.database import _add_missing_columns

    async def migrate():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
        async with engine.begin() as conn:
            await _add_missing_columns(conn)
        await engine.dispose()

    asyncio.run(migrate())

    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(news_items)")}
    stored = con.execute("SELECT importance_level FROM news_items").fetchone()[0]
    con.close()
    assert "importance_level" in cols, f"колонка не доехала: {sorted(cols)}"
    assert stored == 0, (
        "уже лежащие строки получают 0: их уровень неизвестен, а окно доставки "
        "двенадцать часов — до старых новостей тариф всё равно не дотянется"
    )


def test_every_model_column_reaches_an_existing_database(tmp_path):
    """
    Ни одна колонка модели не теряется при миграции живой базы.

    `create_all` доносит недостающие ТАБЛИЦЫ целиком, но в существующую
    таблицу новый столбец не добавляет — для этого есть `_ADDED_COLUMNS`, и
    заполняется он руками. Забыть там запись легко, а последствие тихое:
    на чистой базе всё работает, на боевой первый же запрос падает посреди
    работы, а не при старте.

    Проверка общая и переживёт нас: она создаёт базу по СТАРОЙ схеме (только
    исходные колонки), прогоняет миграцию и сравнивает результат с моделями.
    Любая будущая колонка в любой таблице, не попавшая в `_ADDED_COLUMNS`,
    красит этот тест.
    """
    import asyncio
    import sqlite3

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.database import Base, _add_missing_columns

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    # Схема первого релиза: без alert_pending и importance_level.
    con.execute("""CREATE TABLE news_items (
        id INTEGER PRIMARY KEY, url TEXT, source TEXT, title TEXT,
        dt_pub_utc REAL, dt_detect_utc REAL, is_strict BOOLEAN, in_digest BOOLEAN)""")
    con.execute("""CREATE TABLE digest_history (
        id INTEGER PRIMARY KEY, dt_created REAL, items_count INTEGER)""")
    # Таблицы подписки — в их ПЕРВОЙ редакции, без добавленных потом колонок.
    #
    # Без этих двух строк у проверки слепое пятно: create_all создаёт
    # отсутствующую таблицу сразу полной, поэтому колонка, добавленная в модель
    # новой таблицы, тест проходила. А в бою таблица уже существует с прошлого
    # выката, и новый столбец в неё не доедет. Поймано вживую: expiry_notified
    # уронил тестового бота на «no such column».
    con.execute("""CREATE TABLE subscribers (
        id INTEGER PRIMARY KEY, user_id INTEGER, min_level INTEGER,
        paid_until REAL, created_at REAL, blocked BOOLEAN, source VARCHAR)""")
    con.execute("""CREATE TABLE deliveries (
        id INTEGER PRIMARY KEY, news_id INTEGER, subscriber_id INTEGER,
        state VARCHAR, created_at REAL, sent_at REAL, error VARCHAR)""")
    con.commit()
    con.close()

    async def migrate():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _add_missing_columns(conn)
        await engine.dispose()

    asyncio.run(migrate())

    con = sqlite3.connect(db)
    missing = {}
    for table, meta in Base.metadata.tables.items():
        actual = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        absent = {c.name for c in meta.columns} - actual
        if absent:
            missing[table] = sorted(absent)
    con.close()

    assert not missing, (
        f"колонки не доедут на живую базу: {missing}. "
        f"Добавьте их в _ADDED_COLUMNS в app/core/database.py — "
        f"create_all в существующую таблицу столбцы не доносит"
    )


def test_the_window_predicates_are_exact_complements(run_with_db):
    """
    Каждая ждущая новость попадает РОВНО в одно из двух множеств.

    «Ждёт в окне» и «протухла вне окна» обязаны быть точными дополнениями:
    попади новость в оба — уедет в выпуск и тут же спишется как протухшая;
    не попади ни в одно — зависнет навсегда, не отправившись и не списавшись,
    и ни один счётчик о ней не скажет.

    Сегодня это верно (`> cutoff` и `<= cutoff`), но держалось ни на чём:
    любую границу можно было сдвинуть, и ни один тест не краснел. Проверяем
    само СВОЙСТВО, а не числа, — тогда оно переживёт смену окна.
    """
    import time as _time

    from app.services.digest import WINDOW_HOURS, pending_in_window, stale_outside_window

    now = _time.time()
    edge = now - WINDOW_HOURS * 3600

    async def scenario(maker):
        async with maker() as session:
            # Ровно на срезе, чуть раньше и чуть позже — плюс уже отправленная,
            # которой не место ни в одном множестве.
            for n, moment in enumerate((edge, edge - 1, edge + 1, now - 60)):
                session.add(
                    NewsItem(
                        url=f"https://a.test/edge{n}",
                        source="Championat",
                        title=f"Зенит: новость {n}",
                        dt_pub_utc=moment,
                        dt_detect_utc=moment,
                    )
                )
            # Отправленные — и свежая, и СТАРАЯ. Старая обязательна: без неё
            # «протухшие» можно было перестать фильтровать по in_digest, и
            # списание пошло бы по второму кругу за уже отправленным.
            session.add(
                NewsItem(
                    url="https://a.test/done",
                    source="Championat",
                    title="Зенит: уже отправлена",
                    dt_pub_utc=now - 60,
                    dt_detect_utc=now - 60,
                    in_digest=True,
                )
            )
            session.add(
                NewsItem(
                    url="https://a.test/done-old",
                    source="Championat",
                    title="Зенит: отправлена давно",
                    dt_pub_utc=edge - 3600,
                    dt_detect_utc=edge - 3600,
                    in_digest=True,
                )
            )
            await session.commit()
        async with maker() as session:
            waiting = {
                r.url
                for r in (await session.execute(select(NewsItem).where(*pending_in_window(now))))
                .scalars()
                .all()
            }
            stale = {
                r.url
                for r in (await session.execute(select(NewsItem).where(*stale_outside_window(now))))
                .scalars()
                .all()
            }
            everything = {r.url for r in (await session.execute(select(NewsItem))).scalars().all()}
        return waiting, stale, everything

    waiting, stale, everything = run_with_db(scenario)

    assert not (waiting & stale), (
        f"новость попала в оба множества — уедет и тут же спишется: {waiting & stale}"
    )

    unsent = everything - {"https://a.test/done", "https://a.test/done-old"}
    assert waiting | stale == unsent, (
        f"ждущая новость не попала никуда и зависнет навсегда: {unsent - (waiting | stale)}"
    )
    assert not ({"https://a.test/done", "https://a.test/done-old"} & (waiting | stale)), (
        "уже отправленная новость снова считается ждущей или протухшей"
    )


def test_a_failed_probe_does_not_mark_the_source_as_seeded(run_with_db, monkeypatch):
    """
    Упавшая проба не имеет права выключить защиту холодного старта.

    `_seeded_sources.add(source)` стоял ДО запроса к базе. Любой сбой пробы —
    блокировка, перезапуск базы, что угодно — оставлял источник помеченным как
    засеянный, и на следующем опросе `seeding` становился False на пустой базе.
    Дальше весь листинг уезжал в канал алертами.

    Замер до правки: второй опрос давал 5 алертов.
    """
    from app.services import importance

    assert importance.should_alert("Зенит официально подписал контракт с нападающим"), (
        "заголовок обязан быть алертным, иначе тест не проверяет подавление"
    )

    recorder = _AlertRecorder()
    monkeypatch.setattr(base_module, "alert_service", recorder)

    async def scenario(maker):
        real = base_module.async_session
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return real()

        monkeypatch.setattr(base_module, "async_session", flaky)
        with pytest.raises(RuntimeError):
            await _Parser().save_items(
                "Championat",
                [
                    _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                ],
            )
        assert "Championat" not in base_module._seeded_sources, (
            "источник помечен засеянным, хотя проба упала и база не читалась"
        )

        monkeypatch.setattr(base_module, "async_session", real)
        await _Parser().save_items(
            "Championat",
            [
                _item("https://a.test/1", "Зенит официально подписал контракт с нападающим"),
                _item("https://a.test/2", "Зенит объявил о травме Вендела"),
            ],
        )
        return await _titles(maker)

    titles = run_with_db(scenario)
    assert len(titles) == 2, "новости обязаны сохраниться"
    assert recorder.sent == [], (
        f"после упавшей пробы защита холодного старта не сработала: {recorder.sent}"
    )


def test_the_suite_never_reads_a_model_from_the_owners_disk():
    """
    Модель важности не должна приходить из рабочего каталога.

    `data/models/importance.json` в .gitignore: у владельца он может быть после
    обучения, в CI его нет никогда. Модель участвует в `score()`, и без защиты
    исход набора зависел от содержимого чужого диска — проверено: с
    перекошенными весами падали ровно три теста ЭТОГО файла.

    Защита живёт автофикстурой в conftest. Проверка намеренно стоит ЗДЕСЬ, а не
    в test_importance.py: там своя автофикстура уже подменяет MODEL_PATH, и
    проверка внутри того файла оставалась зелёной даже со снятой защитой в
    conftest — то есть не проверяла ничего. Поймано мутацией.
    """
    from app.services import importance

    assert not importance.MODEL_PATH.endswith("data/models/importance.json"), (
        f"набор смотрит в боевой путь модели: {importance.MODEL_PATH}"
    )
    assert importance._load_model() is None, (
        "модель подхватилась с диска — результат набора зависит от машины"
    )
