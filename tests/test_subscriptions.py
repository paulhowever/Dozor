"""
Подписчики: кто получает ленту, какого уровня и с какого момента.

Доставка подписчикам — отдельная подсистема рядом с конвейером, а не его
переделка. Конвейер по-прежнему шлёт в один канал, и его инварианты
(alert_pending, in_digest, RETRY_GRACE_SECONDS) здесь не участвуют вовсе.
"""
import time

from sqlalchemy import select

from app.core.database import NewsItem, Subscriber
from app.services import subscriptions

HOUR = 3600

def _sub(**kw):
    now = time.time()
    defaults = dict(user_id=1001, min_level=3, paid_until=now + 30 * 24 * HOUR,
                    created_at=now - HOUR, blocked=False)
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
    session.add(NewsItem(url=url, source="Championat", title=f"Новость уровня {level}",
                         dt_pub_utc=now - detected_ago, dt_detect_utc=now - detected_ago,
                         importance_level=level, is_strict=level >= 3))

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
                rows = (await session.execute(
                    select(NewsItem).where(*subscriptions.deliverable(sub)))).scalars().all()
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
            rows = (await session.execute(
                select(NewsItem).where(*subscriptions.deliverable(sub)))).scalars().all()
            return [r.url for r in rows]

    urls = run_with_db(scenario)
    assert urls == ["https://a.test/fresh"], (
        f"доставлено что-то до момента подписки: {urls}")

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

from app.core.database import Delivery
from app.services import delivery as delivery_module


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
        return type("M", (), {"message_id": len(self.sent), "chat": type("C", (), {"id": chat_id})()})()


def _add_sub(session, user_id, **kw):
    session.add(_sub(user_id=user_id, **kw))


def _fresh_news(session, level, url, ago=5 * 60):
    now = time.time()
    session.add(NewsItem(url=url, source="Championat", title=f"Зенит: новость уровня {level}",
                         dt_pub_utc=now - ago, dt_detect_utc=now - ago,
                         importance_level=level, is_strict=level >= 3))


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
    assert states and all(s != "sent" for s in states), (
        f"провал отправки помечен как успех: {states}")


def test_one_blocked_subscriber_does_not_stop_the_rest(run_with_db, monkeypatch):
    """
    В конвейере break на первой неудаче верен: адресат один, неудача означает
    сеть. Здесь первая неудача — это, скорее всего, ОДИН заблокировавший бота,
    и остановка рассылки наказала бы всех остальных.
    """
    from aiogram.exceptions import TelegramForbiddenError
    from app.core.config import settings as cfg
    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(fail_for=[1001],
                    exc=TelegramForbiddenError(method=None, message="bot was blocked by the user"))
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
        f"заблокировавший остановил рассылку остальным: дошло до {reached}")


def test_a_block_marks_the_subscriber_but_keeps_him_paid(run_with_db, monkeypatch):
    """403 — это «не доставляемо», а не «не оплачено». Деньги не трогаем."""
    from aiogram.exceptions import TelegramForbiddenError
    from app.core.config import settings as cfg
    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    bot = _Recorder(fail_for=[1001],
                    exc=TelegramForbiddenError(method=None, message="bot was blocked by the user"))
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
        f"попытка обязана отмечаться до отправки")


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
    assert "subscription_delivery" in jobs, (
        f"джоба рассылки не зарегистрирована: {sorted(jobs)}")


def test_the_delivery_job_waits_for_shutdown(monkeypatch):
    """
    Джоба обёрнута в tracked, иначе остановка её не дождётся.

    Рассылка отправляет и лишь потом помечает отправленное. Отмена между этими
    шагами оставляет строку в состоянии sending навсегда: следующий прогон её
    не тронет, и новость для подписчика пропадёт молча.
    """
    from app.core.config import settings as cfg
    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    func, _trigger, _kw = _registered_jobs()["subscription_delivery"]
    assert getattr(func, "__name__", "") == "run", (
        f"джоба рассылки зарегистрирована без tracked: "
        f"{getattr(func, '__name__', func)!r}")


def test_the_delivery_job_runs_on_an_interval(monkeypatch):
    """
    Интервал, а не крон. Рассылка — это «разгрести накопившееся», у неё нет
    момента, в который надо попасть; крон на перезапуске просто пропустил бы
    окно и молча ничего не разослал.
    """
    from app.core.config import settings as cfg
    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    _func, trigger, kwargs = _registered_jobs()["subscription_delivery"]
    assert trigger == "interval", f"тип расписания {trigger!r}, а ожидался interval"
    assert kwargs.get("minutes") == cfg.SUBSCRIPTION_DELIVERY_MINUTES
