"""
Подписчики: кто получает ленту, какого уровня и с какого момента.

Доставка подписчикам — отдельная подсистема рядом с конвейером, а не его
переделка. Конвейер по-прежнему шлёт в один канал, и его инварианты
(alert_pending, in_digest, RETRY_GRACE_SECONDS) здесь не участвуют вовсе.
"""

import time

from sqlalchemy import select

from app.core.database import Delivery, NewsItem, Subscriber
from app.services import delivery as delivery_module
from app.services import subscriptions

HOUR = 3600


def _sub(**kw):
    now = time.time()
    defaults = dict(
        user_id=1001,
        min_level=3,
        paid_until=now + 30 * 24 * HOUR,
        created_at=now - HOUR,
        blocked=False,
    )
    defaults.update(kw)
    return Subscriber(**defaults)


# ---------- оплачен или нет ----------


def test_a_subscriber_without_payment_is_not_active():
    assert subscriptions.is_active(_sub(paid_until=0)) is False


def test_an_expired_subscriber_is_not_active():
    now = time.time()
    assert subscriptions.is_active(_sub(paid_until=now - HOUR), now=now) is False


def test_a_paid_subscriber_is_active():
    now = time.time()
    assert subscriptions.is_active(_sub(paid_until=now + HOUR), now=now) is True


def test_the_boundary_belongs_to_the_paid_side():
    """
    Ровно в момент истечения подписка ещё действует.

    Граница должна принадлежать одной стороне явно, иначе джоба, проснувшаяся
    в ту же секунду, отключит оплатившего.
    """
    now = time.time()
    assert subscriptions.is_active(_sub(paid_until=now), now=now) is True


def test_a_blocked_subscriber_is_still_paid():
    """
    403 «bot was blocked by the user» и неоплата — РАЗНЫЕ события.

    Заблокировавший бота подписчик остаётся платящим: слать ему перестаём,
    подписку не снимаем и денег не возвращаем. Смешать эти два — самый обидный
    из возможных багов, потому что бьёт по тому, кто заплатил.
    """
    assert subscriptions.is_active(_sub(blocked=True)) is True
    assert subscriptions.receives_now(_sub(blocked=True)) is False


def test_a_paid_and_unblocked_subscriber_receives():
    assert subscriptions.receives_now(_sub()) is True


# ---------- что именно ему доставляется ----------


def _news(session, level, detected_ago, url):
    now = time.time()
    session.add(
        NewsItem(
            url=url,
            source="Championat",
            title=f"Новость уровня {level}",
            dt_pub_utc=now - detected_ago,
            dt_detect_utc=now - detected_ago,
            importance_level=level,
            is_strict=level >= 3,
        )
    )


def test_the_tier_decides_what_reaches_the_subscriber(run_with_db):
    """Тариф — это минимальный уровень важности, а не отдельный справочник."""

    async def scenario(maker):
        async with maker() as session:
            for lvl in range(5):
                _news(session, lvl, 10 * 60, f"https://a.test/l{lvl}")
            await session.commit()
        out = {}
        async with maker() as session:
            for tier in (0, 3, 4):
                sub = _sub(min_level=tier, created_at=time.time() - HOUR)
                rows = (
                    (await session.execute(select(NewsItem).where(*subscriptions.deliverable(sub))))
                    .scalars()
                    .all()
                )
                out[tier] = sorted(r.importance_level for r in rows)
        return out

    got = run_with_db(scenario)
    assert got[4] == [4], f"тариф «только срочное» получает лишнее: {got[4]}"
    assert got[3] == [3, 4], f"тариф «важное» получает не то: {got[3]}"
    assert got[0] == [0, 1, 2, 3, 4], f"тариф «всё» получает не всё: {got[0]}"


def test_news_from_before_the_subscription_is_not_delivered(run_with_db):
    """
    Подписавшемуся сегодня не вываливается вчерашнее.

    Без границы по дате подписки новый подписчик получил бы либо весь архив
    разом, либо ничего — смотря как обойтись с пометками. Это самый вероятный
    первый баг такой подсистемы.
    """

    async def scenario(maker):
        async with maker() as session:
            _news(session, 4, 10 * HOUR, "https://a.test/old")
            _news(session, 4, 10 * 60, "https://a.test/fresh")
            await session.commit()
        sub = _sub(min_level=0, created_at=time.time() - HOUR)
        async with maker() as session:
            rows = (
                (await session.execute(select(NewsItem).where(*subscriptions.deliverable(sub))))
                .scalars()
                .all()
            )
            return [r.url for r in rows]

    urls = run_with_db(scenario)
    assert urls == ["https://a.test/fresh"], f"доставлено что-то до момента подписки: {urls}"


# ---------- живая база ----------


def test_the_table_appears_on_an_existing_database(tmp_path):
    """
    Таблица подписчиков доезжает на боевую базу.

    create_all создаёт недостающие ТАБЛИЦЫ — в отличие от столбцов, которые она
    в существующую таблицу не доносит. Проверяем вызовом, а не чтением модели:
    забытый импорт модуля с моделью дал бы ровно ту же картину в коде и пустую
    базу в бою.
    """
    import asyncio
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE news_items (id INTEGER PRIMARY KEY, url TEXT)")
    con.commit()
    con.close()

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.database import Base

    async def migrate():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(migrate())

    con = sqlite3.connect(db)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "subscribers" in tables, f"таблица не создана: {sorted(tables)}"


def test_subscriptions_are_off_until_switched_on():
    """
    Рубильник по умолчанию выключен.

    Мерж ветки в main не должен ничего менять в бою: код приезжает, функция
    остаётся выключенной. Тот же приём, что у ENABLE_INSTANT_ALERTS.
    """
    from app.core.config import Settings

    assert Settings.model_fields["ENABLE_SUBSCRIPTIONS"].default is False


# ---------- джоба рассылки ----------
#
# Инварианты подсистемы — свои, конвейерные она не задевает:
#
#   * строка доставки помечается отправленной ТОЛЬКО после успеха;
#   * попытка отмечается ДО отправки, иначе решение о повторе принимается по
#     отсутствию записи об успехе — ровно та авария, что дала сорок две
#     карточки дня;
#   * отказ одного адресата не останавливает рассылку остальным: в конвейере
#     break на первой неудаче верен (адресат один, неудача означает сеть),
#     здесь первая неудача — это, скорее всего, один заблокировавший бота.


class _Recorder:
    """Двойник бота: помнит, кому что ушло, и умеет падать на заданных."""

    def __init__(self, fail_for=(), exc=None):
        self.sent = []
        self._fail_for = set(fail_for)
        self._exc = exc or RuntimeError("сеть недоступна")

    async def send_message(self, chat_id, **kw):
        if chat_id in self._fail_for:
            raise self._exc
        self.sent.append((chat_id, kw.get("text", "")))
        return type(
            "M", (), {"message_id": len(self.sent), "chat": type("C", (), {"id": chat_id})()}
        )()


def _add_sub(session, user_id, **kw):
    session.add(_sub(user_id=user_id, **kw))


def _fresh_news(session, level, url, ago=5 * 60):
    now = time.time()
    session.add(
        NewsItem(
            url=url,
            source="Championat",
            title=f"Зенит: новость уровня {level}",
            dt_pub_utc=now - ago,
            dt_detect_utc=now - ago,
            importance_level=level,
            is_strict=level >= 3,
        )
    )


def test_the_job_does_nothing_while_the_switch_is_off(run_with_db, monkeypatch):
    """Рубильник выключен — мерж в main не должен ничего рассылать."""
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", False)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 4, "https://a.test/1")
            await session.commit()
        return await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert bot.sent == [], "с выключенным рубильником рассылки быть не должно"


def test_each_subscriber_gets_what_his_tier_allows(run_with_db, monkeypatch):
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=4)
            _add_sub(session, 1002, min_level=0)
            _fresh_news(session, 1, "https://a.test/low")
            _fresh_news(session, 4, "https://a.test/high")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    got = {}
    for chat_id, text in bot.sent:
        got.setdefault(chat_id, []).append(text)
    assert len(got.get(1001, [])) == 1, f"тариф 4 получил лишнее: {got.get(1001)}"
    assert len(got.get(1002, [])) == 2, f"тариф «всё» получил не всё: {got.get(1002)}"


def test_delivered_news_is_not_delivered_again(run_with_db, monkeypatch):
    """Второй прогон джобы не повторяет уже доставленное."""
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/once")
            await session.commit()
        await delivery_module.deliver_pending()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 1, f"новость ушла {len(bot.sent)} раз(а) вместо одного"


def test_a_failed_send_is_not_marked_delivered(run_with_db, monkeypatch):
    """
    Упавшая отправка не помечается доставленной — иначе новость пропадёт
    для подписчика навсегда и никто об этом не узнает.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(fail_for=[1001])
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/fail")
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return [r.state for r in rows]

    states = run_with_db(scenario)
    assert states == ["failed"], (
        f"провал отправки помечен неверно: {states}. Застрявшая в sending строка "
        f"не лучше: по ней не понять, пробовали ли вообще"
    )


def test_one_blocked_subscriber_does_not_stop_the_rest(run_with_db, monkeypatch):
    """
    В конвейере break на первой неудаче верен: адресат один, неудача означает
    сеть. Здесь первая неудача — это, скорее всего, ОДИН заблокировавший бота,
    и остановка рассылки наказала бы всех остальных.
    """
    from aiogram.exceptions import TelegramForbiddenError

    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(
        fail_for=[1001],
        exc=TelegramForbiddenError(method=None, message="bot was blocked by the user"),
    )
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            for uid in (1001, 1002, 1003):
                _add_sub(session, uid, min_level=0)
            _fresh_news(session, 3, "https://a.test/x")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    reached = {chat_id for chat_id, _ in bot.sent}
    assert reached == {1002, 1003}, (
        f"заблокировавший остановил рассылку остальным: дошло до {reached}"
    )


def test_a_block_marks_the_subscriber_but_keeps_him_paid(run_with_db, monkeypatch):
    """403 — это «не доставляемо», а не «не оплачено». Деньги не трогаем."""
    from aiogram.exceptions import TelegramForbiddenError

    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(
        fail_for=[1001],
        exc=TelegramForbiddenError(method=None, message="bot was blocked by the user"),
    )
    monkeypatch.setattr(delivery_module, "bot", bot)
    paid = time.time() + 30 * 24 * HOUR

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0, paid_until=paid)
            _fresh_news(session, 3, "https://a.test/y")
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
            rows = (await session.execute(select(Delivery))).scalars().all()
            return sub, [r.state for r in rows]

    sub, states = run_with_db(scenario)
    assert sub.blocked is True, "403 обязан пометить подписчика недоставляемым"
    assert sub.paid_until == paid, "403 не должен трогать оплату"
    # Строка доставки не смеет утверждать, что сообщение дошло: после
    # разблокировки эта новость уже не досылалась бы, а отчёты показывали бы
    # доставленным то, чего подписчик не видел.
    assert states == ["failed"], f"доставка по 403 помечена неверно: {states}"


def test_an_unpaid_subscriber_receives_nothing(run_with_db, monkeypatch):
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0, paid_until=time.time() - HOUR)
            _fresh_news(session, 4, "https://a.test/z")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert bot.sent == [], "неоплаченный получил ленту"


def test_the_attempt_is_recorded_before_the_send(run_with_db, monkeypatch):
    """
    Строка доставки создаётся ДО отправки.

    Иначе решение о повторе принимается по отсутствию записи об успехе: падение
    процесса между «ушло» и «записали» даёт повтор при каждом следующем
    прогоне. Ровно та авария, что дала сорок две карточки дня.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    seen = {}

    class _Watching(_Recorder):
        async def send_message(self, chat_id, **kw):
            # На момент отправки строка обязана уже существовать.
            async with delivery_module.async_session() as s:
                seen["rows"] = len((await s.execute(select(Delivery))).scalars().all())
            return await super().send_message(chat_id, **kw)

    monkeypatch.setattr(delivery_module, "bot", _Watching())

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/claim")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert seen.get("rows") == 1, (
        f"на момент отправки строк доставки было {seen.get('rows')}, а надо 1: "
        f"попытка обязана отмечаться до отправки"
    )


# ---------- джоба в расписании ----------


def _registered_jobs():
    """Джобы с id, которые ставит setup_scheduler."""
    from app.services import scheduler

    out = {}

    class _Collector:
        def add_job(self, func, *args, **kwargs):
            if kwargs.get("id"):
                out[kwargs["id"]] = (func, args[0] if args else None, kwargs)

        def start(self):
            pass

    original, scheduler.scheduler = scheduler.scheduler, _Collector()
    try:
        scheduler.setup_scheduler()
    finally:
        scheduler.scheduler = original
    return out


def test_delivery_is_not_scheduled_while_the_switch_is_off(monkeypatch):
    """
    С выключенным рубильником джобы нет в расписании вовсе.

    Не «есть, но ничего не делает»: мерж ветки в main не должен добавлять на
    работающий бот даже холостых пробуждений, а джоба, которую видно в
    расписании, читается как работающая функция.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", False)
    assert "subscription_delivery" not in _registered_jobs()


def test_delivery_is_scheduled_when_switched_on(monkeypatch):
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    jobs = _registered_jobs()
    assert "subscription_delivery" in jobs, f"джоба рассылки не зарегистрирована: {sorted(jobs)}"


def test_the_delivery_job_waits_for_shutdown(monkeypatch):
    """
    Джоба обёрнута в tracked, иначе остановка её не дождётся.

    Рассылка отправляет и лишь потом помечает отправленное. Отмена между этими
    шагами оставляет строку в состоянии sending навсегда: следующий прогон её
    не тронет, и новость для подписчика пропадёт молча.
    """
    import asyncio

    from app.core.config import settings as cfg
    from app.services import scheduler as scheduler_module

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    func, _trigger, _kw = _registered_jobs()["subscription_delivery"]

    # Проверяем ВЫЗОВОМ, а не по имени функции. Прежняя версия утверждала
    # `func.__name__ == "run"` — то есть знала внутреннее имя замыкания в
    # tracked: переименование там покрасило бы тест, ничего не сломав, а любая
    # чужая обёртка с функцией по имени run прошла бы насквозь. Это близкий
    # родственник теста, ищущего подстроку в исходнике, — такие здесь не пишут.
    seen = {}

    async def _probe():
        seen["tracked"] = bool(scheduler_module._running_jobs)

    monkeypatch.setattr(delivery_module, "deliver_pending", _probe)
    func2, _t, _k = _registered_jobs()["subscription_delivery"]
    asyncio.run(func2())

    assert seen.get("tracked") is True, (
        "во время работы джобы её нет в _running_jobs — значит остановка бота "
        "её не дождётся, и строка доставки застрянет в sending навсегда"
    )


def test_the_delivery_job_runs_on_an_interval(monkeypatch):
    """
    Интервал, а не крон. Рассылка — это «разгрести накопившееся», у неё нет
    момента, в который надо попасть; крон на перезапуске просто пропустил бы
    окно и молча ничего не разослал.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    from app.core.config import Settings

    _func, trigger, kwargs = _registered_jobs()["subscription_delivery"]
    assert trigger == "interval", f"тип расписания {trigger!r}, а ожидался interval"
    # Поставляемое значение, а не текущее: прежняя версия сравнивала настройку
    # с ней же через код, который её и читает, и раздутие двух минут до двух
    # часов не красило ничего.
    shipped = Settings.model_fields["SUBSCRIPTION_DELIVERY_MINUTES"].default
    assert kwargs.get("minutes") == shipped
    assert shipped <= 5, (
        f"интервал рассылки {shipped} мин: подписчик платит за то, чтобы "
        f"узнавать быстро, а не раз в час"
    )


# ---------- повтор и списание ----------
#
# Отбор исключал новость по ЛЮБОЙ строке доставки, в том числе failed. Один
# моргнувший сетевой запрос — и новость для платящего подписчика переставала
# существовать: ничто её больше не пересматривало, и в логе оставалась одна
# строка, которую никто не читает.


def test_a_failed_delivery_is_retried_on_the_next_run(run_with_db, monkeypatch):
    """Упавшая отправка досылается, а не теряется навсегда."""
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(fail_for=[1001])
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/retry")
            await session.commit()
        await delivery_module.deliver_pending()
        assert bot.sent == [], "первый прогон обязан упасть"
        # Сеть починилась.
        bot._fail_for = set()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return [(r.state, r.attempts) for r in rows]

    states = run_with_db(scenario)
    assert len(bot.sent) == 1, f"упавшая доставка не досылается: отправок {len(bot.sent)}"
    assert states == [("sent", 2)], f"строка доставки после досылки: {states}"


def test_a_delivery_is_written_off_after_enough_attempts(run_with_db, monkeypatch):
    """
    Вечно падающая доставка списывается поимённо, а не повторяется бесконечно.

    Тот же приём, что у долга по алерту: просроченное списывается с записью в
    лог, а не досылается вечно.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(cfg, "DELIVERY_MAX_ATTEMPTS", 2)
    bot = _Recorder(fail_for=[1001])
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/doomed")
            await session.commit()
        for _ in range(5):
            await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return [(r.state, r.attempts) for r in rows]

    states = run_with_db(scenario)
    assert states == [("failed", 2)], (
        f"доставка должна списаться после двух попыток, а не долбить вечно: {states}"
    )


def test_old_news_is_not_delivered_to_a_returning_subscriber(run_with_db, monkeypatch):
    """
    Вернувшийся после долгого отсутствия не получает архив под значком «срочно».

    Тот же класс, что ALERT_RETRY_WINDOW_MINUTES у долга по алерту: позже
    некоторого срока новость уже не новость, и досылать её — шуметь задним
    числом. В конвейере этот класс закрыт, здесь был открыт.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    # Окно НЕ подменяем: проверяется поставляемое поведение. Строить сценарий
    # от самой настройки бесполезно — он оказался бы верен при любом её
    # значении, включая месяц; это выяснилось мутацией.
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            # Подписан давно, новости лежат с тех пор.
            _add_sub(session, 1001, min_level=0, created_at=time.time() - 30 * 24 * HOUR)
            # Свойство продукта, а не арифметика от настройки: вчерашняя
            # новость под значком «срочно» — это шум, каким бы ни было окно.
            _fresh_news(session, 4, "https://a.test/ancient", ago=25 * HOUR)
            _fresh_news(session, 4, "https://a.test/recent", ago=2 * HOUR)
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    texts = "\n".join(t for _, t in bot.sent)
    assert "recent" in texts, "свежая новость обязана дойти"
    assert "ancient" not in texts, "новость двадцатичасовой давности не должна уезжать как срочная"


def test_a_duplicate_pair_cannot_reach_the_database(run_with_db):
    """
    Уникальность пары — последняя защита от дубля, и она обязана работать.

    Комментарий к модели обещает: «даже если джоба ошибётся в отборе, база не
    даст отправить дважды». Обещание в комментарии — такое же обязательство,
    как код, и проверять его надо вызовом.
    """
    from sqlalchemy.exc import IntegrityError

    async def scenario(maker):
        async with maker() as session:
            session.add(Delivery(news_id=1, subscriber_id=1, state="sent"))
            await session.commit()
        async with maker() as session:
            session.add(Delivery(news_id=1, subscriber_id=1, state="sent"))
            try:
                await session.commit()
            except IntegrityError:
                return "отклонено"
            return "ПРОШЛО"

    assert run_with_db(scenario) == "отклонено", "база приняла дубль пары «новость × подписчик»"


def test_a_broken_database_does_not_kill_the_whole_run(run_with_db, monkeypatch):
    """
    Сбой записи по одному подписчику не роняет прогон целиком.

    Голый `await session.commit()` на путях ошибки — это второй способ
    нарушить собственный инвариант подсистемы «отказ одного адресата не
    останавливает рассылку остальным»: исключение из него улетает мимо обоих
    циклов, и все заявленные строки остаются в состоянии sending.

    Запускается это не экзотикой, а `database is locked` после истечения
    busy_timeout — рядом шесть парсеров с минутным интервалом.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(fail_for=[1001])
    monkeypatch.setattr(delivery_module, "bot", bot)

    real_deliver = delivery_module._deliver_one
    calls = {"n": 0}

    async def _exploding(sub_id, user_id, item, alerts):
        calls["n"] += 1
        if user_id == 1001:
            # Изображаем провал коммита на пути ошибки: именно так ведёт себя
            # незащищённый commit при заблокированной базе.
            raise RuntimeError("database is locked")
        return await real_deliver(sub_id, user_id, item, alerts)

    monkeypatch.setattr(delivery_module, "_deliver_one", _exploding)

    async def scenario(maker):
        async with maker() as session:
            for uid in (1001, 1002, 1003):
                _add_sub(session, uid, min_level=0)
            _fresh_news(session, 3, "https://a.test/boom")
            await session.commit()
        return await delivery_module.deliver_pending()

    run_with_db(scenario)
    reached = {chat_id for chat_id, _ in bot.sent}
    assert reached == {1002, 1003}, f"сбой у одного подписчика оборвал прогон: дошло до {reached}"


def test_nothing_is_sent_when_the_attempt_could_not_be_recorded(run_with_db, monkeypatch):
    """
    Не записалась заявка — не отправляем.

    Иначе сообщение уходит подписчику, а следа в базе нет: следующий прогон
    не отличит это от «не отправляли» и вышлет дубль. Отметка попытки затем и
    нужна, чтобы такого выбора не возникало.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def _refuse(session, what):
        return False

    monkeypatch.setattr(delivery_module, "_commit_quietly", _refuse)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/noclaim")
            await session.commit()
        return await delivery_module.deliver_pending()

    assert run_with_db(scenario) == 0
    assert bot.sent == [], (
        "сообщение ушло, хотя заявку записать не удалось — следующий прогон вышлет его повторно"
    )


# ---------- находки мутационного аудита ----------


def test_the_row_says_sending_while_the_message_is_in_flight(run_with_db, monkeypatch):
    """
    В момент отправки строка помечена «пробуем», а не «доставлено».

    Пометить успех заранее — это инвариант проекта наизнанку: падение сети
    оставит в базе утверждение, что подписчик новость видел, и отбор её больше
    не возьмёт. Проверялось только ЧИСЛО строк на момент отправки, но не их
    состояние.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    seen = {}

    class _Watching(_Recorder):
        async def send_message(self, chat_id, **kw):
            async with delivery_module.async_session() as s:
                rows = (await s.execute(select(Delivery))).scalars().all()
                seen["states"] = [r.state for r in rows]
            return await super().send_message(chat_id, **kw)

    monkeypatch.setattr(delivery_module, "bot", _Watching())

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/inflight")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert seen.get("states") == ["sending"], (
        f"на момент отправки строка в состоянии {seen.get('states')}, а должна быть sending"
    )


def test_a_failed_send_leaves_a_readable_trace(run_with_db, monkeypatch):
    """
    Провал отправки помечается именно failed и оставляет причину.

    Прежнее утверждение «состояние не sent» проходило и для строки, навсегда
    застрявшей в sending, — а это хуже: разбор аварии ведётся по пустой
    колонке, и непонятно, пробовали ли вообще.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(
        delivery_module, "bot", _Recorder(fail_for=[1001], exc=RuntimeError("сеть недоступна"))
    )

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/trace")
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return [(r.state, r.error) for r in rows]

    rows = run_with_db(scenario)
    assert [r[0] for r in rows] == ["failed"], f"состояние после провала: {rows}"
    assert "RuntimeError" in rows[0][1], (
        f"причина отказа не записана, разбирать аварию будет нечем: {rows[0][1]!r}"
    )


def test_a_skipped_subscriber_does_not_stop_the_rest(run_with_db, monkeypatch):
    """
    Неоплаченный подписчик в начале списка не отменяет рассылку остальным.

    Инвариант «отказ одного не останавливает остальных» был проверен только
    для пути ОТПРАВКИ (403). На пути ОТБОРА он не проверялся, а стоит там
    `break` вместо `continue` — и в бою это выглядит как «бот перестал слать»
    у части платящих, без единой ошибки в логе.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0, paid_until=time.time() - HOUR)
            _add_sub(session, 1002, min_level=0)
            _add_sub(session, 1003, min_level=0)
            _fresh_news(session, 3, "https://a.test/skip")
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert {c for c, _ in bot.sent} == {1002, 1003}, (
        f"неоплаченный в начале списка оборвал рассылку: дошло до {[c for c, _ in bot.sent]}"
    )


def test_the_job_reports_how_many_actually_reached_someone(run_with_db, monkeypatch):
    """
    Возвращаемое число — это УСПЕШНЫЕ доставки, а не попытки.

    Единственный числовой выход джобы, и он же попадает в лог. Если считать
    попытки, лог будет бодро рапортовать о доставке в тот самый день, когда
    ничего не доходит.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(delivery_module, "bot", _Recorder(fail_for=[1001]))

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _add_sub(session, 1002, min_level=0)
            _fresh_news(session, 3, "https://a.test/count")
            await session.commit()
        return await delivery_module.deliver_pending()

    assert run_with_db(scenario) == 1, "счётчик обязан считать дошедшее, а не попытки"


def test_the_message_carries_the_news_itself(run_with_db, monkeypatch):
    """
    В личку уходит заголовок и ссылка, а не что придётся.

    Текст сообщения — собственно товар: подписчик платит за него. Ни один тест
    в него не заглядывал, поэтому подмена на константу или перестановка
    заголовка со ссылкой прошли бы незамеченными.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            now = time.time()
            session.add(
                NewsItem(
                    url="https://a.test/unique-url-42",
                    source="Championat",
                    title="Зенит объявил о переходе Жерсона",
                    dt_pub_utc=now - 300,
                    dt_detect_utc=now - 300,
                    importance_level=4,
                    is_strict=True,
                )
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 1
    text = bot.sent[0][1]
    assert "Жерсона" in text, f"в сообщении нет заголовка новости: {text[:120]}"
    assert "unique-url-42" in text, f"в сообщении нет ссылки на оригинал: {text[:120]}"


def test_a_bare_subscriber_is_safe_by_default(run_with_db):
    """
    Подписчик, заведённый без единого поля, безопасен во всех смыслах.

    Все умолчания модели существовали только в виде комментариев: тесты
    задавали поля руками и на значения по умолчанию не смотрели ни разу.
    А умолчания здесь несут смысл: «не платил» (иначе доступ раздаётся даром),
    «подписан сейчас» (иначе уедет весь архив), «не заблокирован».
    """

    async def scenario(maker):
        async with maker() as session:
            session.add(Subscriber(user_id=7777))
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    assert subscriptions.is_active(sub) is False, (
        "подписчик без оплаты считается активным — доступ раздаётся даром"
    )
    assert sub.blocked is False, "свежий подписчик помечен заблокированным"
    assert sub.min_level == 0, f"тариф по умолчанию {sub.min_level}, а должен быть «всё»"
    assert time.time() - sub.created_at < 60, (
        f"момент подписки не проставлен: {sub.created_at}. "
        f"Нулевая дата означает, что новому подписчику уедет весь архив"
    )


def test_a_bare_delivery_starts_as_an_attempt(run_with_db):
    """Строка доставки по умолчанию — «пробуем», а не «доставлено»."""

    async def scenario(maker):
        async with maker() as session:
            session.add(Delivery(news_id=1, subscriber_id=1))
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Delivery))).scalars().one()

    row = run_with_db(scenario)
    assert row.state == "sending", f"умолчание состояния: {row.state!r}"
    assert row.attempts == 0, f"счётчик попыток стартует с {row.attempts}"


def test_news_saved_outside_the_parser_is_not_urgent_by_default(run_with_db):
    """
    Новость, записанная мимо парсера, не получает высший уровень.

    Иначе тариф «только срочное» вывалит подписчику всё, что попало в базу
    в обход `save_items` — например, при восстановлении из копии.
    """

    async def scenario(maker):
        async with maker() as session:
            now = time.time()
            session.add(
                NewsItem(
                    url="https://a.test/bare",
                    source="X",
                    title="без уровня",
                    dt_pub_utc=now,
                    dt_detect_utc=now,
                )
            )
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().one()

    assert run_with_db(scenario).importance_level == 0


def test_the_batch_limit_holds_at_its_shipped_size(run_with_db, monkeypatch):
    """
    За прогон подписчик получает не больше поставляемого батча.

    Значение берётся из модуля, а сценарий строится ОТ него с запасом: снижение
    предела ловилось и раньше, а вот повышение до десяти тысяч — нет. Батч
    нужен затем, чтобы вернувшийся после паузы не получил стену сообщений
    подряд.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)
    batch = delivery_module.BATCH_PER_SUBSCRIBER
    assert batch < 100, f"батч {batch} слишком велик, чтобы быть защитой"

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            for n in range(batch + 5):
                _fresh_news(session, 1, f"https://a.test/b{n}", ago=(n + 1) * 60)
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == batch, f"за прогон ушло {len(bot.sent)} сообщений при пределе {batch}"


def test_the_oldest_news_goes_out_first(run_with_db, monkeypatch):
    """
    Из очереди больше батча первыми уходят САМЫЕ СТАРЫЕ.

    С обратным порядком старые новости голодают вечно, пока поток не иссякнет,
    — и это тем заметнее, чем активнее день.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)
    batch = delivery_module.BATCH_PER_SUBSCRIBER

    async def scenario(maker):
        async with maker() as session:
            # Подписан давно, и все новости — внутри окна доставки: иначе
            # граница по дате подписки отсечёт старые раньше, чем до них
            # дойдёт очередь, и тест будет мерить не порядок, а границу.
            _add_sub(session, 1001, min_level=0, created_at=time.time() - 11 * HOUR)
            now = time.time()
            for n in range(batch + 3):
                moment = now - (n + 1) * 120
                session.add(
                    NewsItem(
                        url=f"https://a.test/age{n}",
                        source="Championat",
                        title=f"Зенит: новость номер {n}",
                        dt_pub_utc=moment,
                        dt_detect_utc=moment,
                        importance_level=1,
                    )
                )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    body = "\n".join(t for _, t in bot.sent)
    # Самая старая — с наибольшим номером.
    oldest = f"номер {batch + 2}"
    newest = "номер 0"
    assert oldest in body, f"самая старая новость не ушла первой партией: нет «{oldest}»"
    assert newest not in body, "самая свежая уехала вперёд старых — старые будут голодать"


# ---------- кнопка «сделать пост» ----------


def test_the_delivered_news_carries_a_post_button(run_with_db, monkeypatch):
    """
    Под новостью в личке стоит кнопка, делающая готовый пост.

    Это и есть продукт: админ платит не за то, чтобы читать новости, а за то,
    чтобы их публиковать. Лента без кнопки экономит ему чтение источников, но
    не работу — то есть ровно то, что бесплатные RSS-мосты дают даром.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)

    captured = []

    class _Keyboarded(_Recorder):
        async def send_message(self, chat_id, **kw):
            captured.append(kw.get("reply_markup"))
            return await super().send_message(chat_id, **kw)

    monkeypatch.setattr(delivery_module, "bot", _Keyboarded())

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _fresh_news(session, 3, "https://a.test/btn")
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            return (await session.execute(select(NewsItem))).scalars().one().id

    news_id = run_with_db(scenario)
    assert captured and captured[0] is not None, "под новостью в личке нет кнопки"
    data = captured[0].inline_keyboard[0][0].callback_data
    assert str(news_id) in data, f"кнопка не несёт id новости: {data!r}"
    assert len(data.encode()) <= 64, (
        f"callback_data длиннее 64 байт — Telegram такую кнопку не примет: {data!r}"
    )


# ---------- дубли между источниками ----------


def _titled_news(session, title, url, source="Championat", level=4, ago=5 * 60):
    """Новость с заданным заголовком: дедупликация решает именно по нему."""
    now = time.time()
    session.add(
        NewsItem(
            url=url,
            source=source,
            title=title,
            dt_pub_utc=now - ago,
            dt_detect_utc=now - ago,
            importance_level=level,
            is_strict=level >= 3,
        )
    )


def _history(session, count=140):
    """
    Фон истории, чтобы веса IDF вообще считались.

    Не декорация: dedup молчит, пока документов меньше MIN_IDF_DOCS, — на
    короткой истории любое слово выглядит редким, и схлопнулось бы всё подряд.
    Здесь этот фон нужен, чтобы проверять рабочий режим, а не вырожденный.
    """
    now = time.time()
    for n in range(count):
        # Заведомо ЗА окном доставки: этот фон нужен только весам IDF и не
        # должен сам занимать места в пачке подписчика, иначе проверка мерила
        # бы предел пачки вместо того, ради чего написана.
        session.add(
            NewsItem(
                url=f"https://hist.test/{n}",
                source="Championat",
                title=f"Обзор тура номер {n}: разбор эпизодов и таблица",
                dt_pub_utc=now - 30 * HOUR,
                dt_detect_utc=now - 30 * HOUR,
                importance_level=0,
            )
        )


def test_one_event_from_two_sources_reaches_the_subscriber_once(run_with_db, monkeypatch):
    """
    Одно событие, о котором написали двое, — одно сообщение в личку.

    В канале это схлопывается с самого начала, в рассылке было открыто: шесть
    лент пишут об одном трансфере, и платящий клиент получал шесть сообщений
    подряд. Для него это не «много новостей», а сломанный инструмент — он и
    платит за то, чтобы не разбирать поток руками.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 1, (
        f"одно событие ушло {len(bot.sent)} раз(а): {[t[:50] for _, t in bot.sent]}"
    )


def test_two_different_events_both_reach_the_subscriber(run_with_db, monkeypatch):
    """
    Обратная сторона: схлопывать надо дубли, а не новости.

    Без этой проверки «починка» дублей неотличима от молчаливой потери: чем
    агрессивнее порог, тем меньше сообщений, и тем лучше выглядит результат.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "«Зенит» объявил о подписании защитника из «Краснодара»",
                "https://a.test/transfer",
            )
            _titled_news(
                session,
                "Семак прокомментировал травму Кассьерры перед матчем Кубка",
                "https://a.test/injury",
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 2, (
        f"разные события схлопнулись в {len(bot.sent)}: {[t[:50] for _, t in bot.sent]}"
    )


def test_a_suppressed_duplicate_says_what_it_duplicates(run_with_db, monkeypatch):
    """
    Подавленное записано поимённо, а не выброшено молча.

    Тот же приём, что у просроченного долга по алерту. На вопрос платящего
    клиента «почему мне не пришла вот эта новость» ответ обязан находиться в
    базе, а не в предположениях.
    """
    from app.core.config import settings as cfg
    from app.core.database import Delivery

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(delivery_module, "bot", _Recorder())

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return [(r.state, r.error) for r in rows]

    rows = run_with_db(scenario)
    dups = [r for r in rows if r[0] == "duplicate"]
    assert len(dups) == 1, f"строки о подавленном дубле нет: {rows}"
    assert dups[0][1] and "news=" in dups[0][1], (
        f"не сказано, дублем чего она признана: {dups[0][1]!r}"
    )


def test_a_suppressed_duplicate_is_not_reconsidered(run_with_db, monkeypatch, caplog):
    """
    Следующий прогон не пересматривает подавленное.

    Проверяется не только «не уехало»: похожесть поймала бы дубль и второй раз.
    Проверяется, что его не пытаются ЗАПИСАТЬ снова — пара «новость ×
    подписчик» уникальна в базе, и повторная вставка уронила бы запись всех
    дублей этого прогона, а в логе осталась бы ошибка вместо работы.
    """
    import logging

    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return sorted(r.state for r in rows)

    with caplog.at_level(logging.ERROR):
        states = run_with_db(scenario)
    assert len(bot.sent) == 1, f"подавленное уехало вторым прогоном: {len(bot.sent)}"
    assert states == ["duplicate", "sent"], f"строки доставки не те: {states}"
    assert "Failed to record" not in caplog.text, (
        "повторная запись дубля упёрлась в уникальность пары — "
        f"подавленные этого прогона не записались: {caplog.text[:300]}"
    )


def test_a_thin_history_collapses_nothing(run_with_db, monkeypatch):
    """
    Пока истории мало, схлопывать нельзя.

    Веса IDF считаются по накопленным заголовкам: на десятке документов редким
    выглядит каждое слово, и похожими окажутся любые две новости. Первый день
    работы подписки — ровно этот случай, и ошибиться в нём значит не доставить
    ничего.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 2, (
        "на короткой истории дедупликация обязана молчать, иначе первый день "
        f"подписки съест почти всё: дошло {len(bot.sent)}"
    )


def test_a_duplicate_arriving_a_run_later_is_still_suppressed(run_with_db, monkeypatch):
    """
    Второй источник написал через несколько минут — всё равно одно сообщение.

    Это главный случай, а не краевой. Джоба просыпается раз в две минуты, и
    шесть лент пишут об одном событии вразнобой: копии почти никогда не лежат
    в одной пачке. Проверка «схлопывает ли внутри пачки» этого не видит — она
    остаётся зелёной, даже если сравнение с уже отправленным убрать совсем.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            await session.commit()
        await delivery_module.deliver_pending()

        # Прошло несколько минут, о том же событии написало второе издание.
        async with maker() as session:
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 1, (
        f"копия, приехавшая следующим прогоном, не схлопнулась: {[t[:60] for _, t in bot.sent]}"
    )


def test_a_previously_failed_pair_can_still_be_marked_duplicate(run_with_db, monkeypatch, caplog):
    """
    Сорвавшаяся отправка не должна мешать признать новость дублем.

    Пара «новость × подписчик» уникальна в базе. Строка со state="failed"
    кандидатом остаётся — так и задумано, её надо повторить. Но если к
    следующему прогону новость оказалась дублем, вставка ВТОРОЙ строки по той
    же паре упирается в уникальность.

    Коммит у подавленных один на весь список, поэтому отравленная пара
    откатывала и здоровые: одна такая пара выключала запись дублей для ВСЕХ
    подписчиков, и каждый прогон писал ошибку в лог.
    """
    import logging

    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)

    bot = _Recorder()

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            # Сначала приходит ТОЛЬКО B — близнеца ещё нет, подавлять нечем.
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
                ago=4 * 60,
            )
            await session.commit()
        delivery_module.bot = _Recorder(fail_for={1001})
        await delivery_module.deliver_pending()  # B срывается: строка failed

        # Позже появляется A — то же событие другими словами, и он старше,
        # значит в отборе идёт первым и станет представителем.
        async with maker() as session:
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
                ago=9 * 60,
            )
            await session.commit()
        delivery_module.bot = bot
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return sorted((r.news_id, r.state) for r in rows)

    with caplog.at_level(logging.ERROR):
        rows = run_with_db(scenario)
    assert "Failed to record" not in caplog.text, (
        f"запись дубля упёрлась в уникальность пары: {caplog.text[:300]}"
    )
    states = [st for _, st in rows]
    assert states.count("duplicate") == 1, f"дубль не помечен: {rows}"


def test_a_duplicate_is_not_written_off_while_its_twin_is_undelivered(run_with_db, monkeypatch):
    """
    Нельзя списывать копию раньше, чем доставлен оригинал.

    Подавление коммитилось ДО цикла отправки. Если близнец, ради которого
    копию подавили, потом не доходил и списывался по числу попыток, у
    подписчика не оставалось НИЧЕГО — при том что вполне доставляемая копия из
    другого источника была.

    Тот же класс, что инвариант «ничего не помечать отправленным, пока
    отправка не удалась», только для подавления.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(delivery_module, "bot", _Recorder(fail_for={1001}))

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/two",
                source="Sportsdaily",
            )
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return sorted((r.news_id, r.state) for r in rows)

    rows = run_with_db(scenario)
    marked = [st for _, st in rows if st == "duplicate"]
    assert not marked, f"копия списана как дубль, хотя оригинал не доставлен: {rows}"


def test_one_subscriber_does_not_suppress_news_for_another(run_with_db, monkeypatch):
    """
    История сверки принадлежит подписчику, а не боту.

    Мутация: убрать `Delivery.subscriber_id == sub_id` из `_already_seen` —
    весь набор оставался зелёным. В бою дедупликация личной ленты начала бы
    опираться на ЧУЖИЕ доставки: второй подписчик не получает новость, потому
    что её получил первый. Для платящего это выглядит как «бот молчит», а в
    базе лежит строка duplicate с чужим twin-id. Отказ тихий и растёт с числом
    подписчиков — то есть тем заметнее, чем больше клиентов.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/one",
                source="SportsRu",
            )
            await session.commit()
        await delivery_module.deliver_pending()  # получил только первый

        async with maker() as session:
            _add_sub(session, 2002, min_level=0, created_at=time.time() - 2 * HOUR)
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    got = {chat for chat, _ in bot.sent}
    assert 2002 in got, f"второму подписчику не досталось того, что уже получил первый: {bot.sent}"


def test_two_different_events_are_not_collapsed_by_a_loose_threshold(run_with_db, monkeypatch):
    """
    Схлопывать надо дубли, а не всё подряд.

    Мутация: порог схожести 0.55 -> 0.2 — зелено. Набор проверял «дубли
    схлопываются», но не «разное НЕ схлопывается», а занижение порога тихо
    съедает у платящего подписчика разные новости об одном клубе. Съеденное не
    возвращается: строка duplicate исключает новость из отбора навсегда.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            # Пара подобрана ЗАМЕРОМ, а не на глаз: сходство 0.43 — ниже
            # рабочего порога 0.55, но выше заниженного. События заведомо
            # разные (травма и дубль), общего у них только редкое имя.
            _titled_news(
                session,
                "Кассьерра получил травму на тренировке «Зенита»",
                "https://a.test/injury",
                ago=9 * 60,
            )
            _titled_news(
                session,
                "Кассьерра оформил дубль в матче «Зенита» с «Ростовом»",
                "https://a.test/brace",
                ago=8 * 60,
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert len(bot.sent) == 2, (
        f"разные события схлопнулись: дошло {len(bot.sent)} из двух — "
        f"{[t[:46] for _, t in bot.sent]}"
    )


def test_the_chain_of_duplicates_does_not_creep(run_with_db, monkeypatch):
    """
    Опорой служит только то, что подписчик ВИДЕЛ.

    Проверяет, что третья, другая по событию новость доходит.

    Честная оговорка о границах проверки. Мутационный аудит нашёл, что
    расширение сверки с "sent" до ("sent", duplicate) не краснеет, и ЭТОТ тест
    её тоже не ловит. Подобрать тройку A–B–C, где B служит мостиком (похоже на
    A и на C, а A и C непохожи), на реальных заголовках не удалось: сходство
    считается по редким токенам, и такой транзитивный разрыв метрика почти не
    даёт — пятнадцать замеренных пар подходящей тройки не образовали.

    Писать ради красной мутации искусственный заголовок значило бы закрепить
    выдумку вместо свойства. Правило «только sent» остаётся обоснованным
    докстрингом `_already_seen` и незакрытой дырой в наборе — записано здесь,
    чтобы это не выглядело проверенным.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/a",
                source="SportsRu",
                ago=9 * 60,
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/b",
                source="Sportsdaily",
                ago=8 * 60,
            )
            await session.commit()
        await delivery_module.deliver_pending()

        async with maker() as session:
            _titled_news(
                session,
                "«Зенит» объявил о подписании защитника «Краснодара» Петрова",
                "https://a.test/c",
                source="Championat",
                ago=5 * 60,
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    texts = "\n".join(t for _, t in bot.sent)
    assert "a.test/c" in texts, (
        f"третья, другая по событию новость подавлена цепочкой: {[t[:46] for _, t in bot.sent]}"
    )


def test_every_suppressed_duplicate_is_written_down(run_with_db, monkeypatch):
    """
    Поимённо — значит каждый, а не первый из пачки.

    Мутация: записывать только `duplicates[:1]` — зелено, потому что все тесты
    дубля работали с одной подавленной новостью. Незаписанные остаются
    кандидатами и каждый прогон занимают места в пачке, вытесняя настоящие
    новости, а следа, объясняющего подписчику пропажу, нет.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    monkeypatch.setattr(delivery_module, "bot", _Recorder())

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0)
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/a",
                source="SportsRu",
                ago=9 * 60,
            )
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/b",
                source="Sportsdaily",
                ago=8 * 60,
            )
            _titled_news(
                session,
                "Семак: Головин пригодился бы в любой команде РПЛ, но мы понимаем",
                "https://a.test/c",
                source="Championat",
                ago=7 * 60,
            )
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            rows = (await session.execute(select(Delivery))).scalars().all()
            return sorted((r.state, r.error or "") for r in rows)

    rows = run_with_db(scenario)
    dups = [r for r in rows if r[0] == "duplicate"]
    assert len(dups) == 2, f"записан не каждый подавленный дубль: {rows}"
    assert all("news=" in err for _, err in dups), f"след без twin-id: {dups}"


def test_an_old_delivery_does_not_suppress_a_fresh_event(run_with_db, monkeypatch):
    """
    Сверяемся только с окном доставки, а не со всей историей.

    Мутация: снять `dt_detect_utc > now - DELIVERY_WINDOW_HOURS` из
    `_already_seen` — зелено. В бою повторяющееся событие («Зенит объявил о
    переходе» месяцем позже) подавлялось бы как дубль давно прочитанного, а
    сам запрос линейно рос бы со временем.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        async with maker() as session:
            _history(session)
            _add_sub(session, 1001, min_level=0, created_at=time.time() - 40 * 24 * HOUR)
            # Доставлено давно — за пределами окна.
            _titled_news(
                session,
                "Семак о Головине: «Пригодился бы в любой команде РПЛ»",
                "https://a.test/ancient",
                source="SportsRu",
                ago=30 * 24 * HOUR,
            )
            await session.commit()
        async with maker() as session:
            old = (
                await session.execute(
                    select(NewsItem).where(NewsItem.url == "https://a.test/ancient")
                )
            ).scalar_one()
            session.add(
                Delivery(
                    news_id=old.id,
                    subscriber_id=1,
                    state="sent",
                    attempts=1,
                    sent_at=time.time() - 30 * 24 * HOUR,
                )
            )
            await session.commit()

        async with maker() as session:
            _titled_news(
                session,
                "Главный тренер «Зенита» Семак: Головин пригодился бы в любой команде РПЛ",
                "https://a.test/fresh",
                source="Sportsdaily",
                ago=5 * 60,
            )
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    texts = "\n".join(t for _, t in bot.sent)
    assert "a.test/fresh" in texts, (
        f"свежее событие подавлено доставкой месячной давности: {[t[:46] for _, t in bot.sent]}"
    )
