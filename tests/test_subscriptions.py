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
