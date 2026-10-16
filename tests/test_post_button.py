"""
Нажатие кнопки «сделать пост».

Права здесь проверяются НЕ как в канале. Там кнопки видит владелец, и защита —
ADMIN_IDS. Здесь кнопку жмёт подписчик, который админом не является: проверка
по ADMIN_IDS ответила бы ему «недостаточно прав» на кнопку, за которую он
заплатил. Это первый баг, который случился бы в день запуска.
"""

import time

from sqlalchemy import select

from app.bot.handlers import post as post_handler
from app.core.database import NewsItem, Subscriber

HOUR = 3600


class _Callback:
    """Двойник нажатия: помнит, что ответили пользователю и что отправили."""

    def __init__(self, user_id, data):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.answers = []
        self.sent = []
        outer = self

        class _Msg:
            async def answer(self, text, **kw):
                outer.sent.append(text)

        self.message = _Msg()

    async def answer(self, text="", show_alert=False):
        self.answers.append(text)


def _news(session, title="Гурцкая назвал Семака главной проблемой «Зенита»"):
    now = time.time()
    session.add(
        NewsItem(
            url="https://a.test/post-1",
            source="Championat",
            title=title,
            dt_pub_utc=now - 300,
            dt_detect_utc=now - 300,
            importance_level=3,
            is_strict=True,
        )
    )


def _subscriber(session, user_id=1001, paid=True):
    now = time.time()
    session.add(
        Subscriber(
            user_id=user_id,
            min_level=0,
            paid_until=now + 30 * 24 * HOUR if paid else 0,
            created_at=now - HOUR,
        )
    )


def test_a_paying_subscriber_gets_the_post(run_with_db):
    async def scenario(maker):
        async with maker() as session:
            _subscriber(session)
            _news(session)
            await session.commit()
            news_id = (await session.execute(select(NewsItem))).scalars().one().id
        cb = _Callback(1001, f"post:{news_id}")
        await post_handler.cb_make_post(cb)
        return cb

    cb = run_with_db(scenario)
    assert cb.sent, f"подписчику не пришёл готовый пост: ответы {cb.answers}"
    assert "Championat" in cb.sent[0]


def test_a_stranger_is_refused(run_with_db):
    """Не подписчик пост не получает — иначе кнопка раздаёт продукт даром."""

    async def scenario(maker):
        async with maker() as session:
            _news(session)
            await session.commit()
            news_id = (await session.execute(select(NewsItem))).scalars().one().id
        cb = _Callback(9999, f"post:{news_id}")
        await post_handler.cb_make_post(cb)
        return cb

    cb = run_with_db(scenario)
    assert cb.sent == [], "посторонний получил готовый пост"
    assert cb.answers, "посторонний не получил вообще никакого ответа"


def test_an_expired_subscriber_is_refused(run_with_db):
    async def scenario(maker):
        async with maker() as session:
            _subscriber(session, paid=False)
            _news(session)
            await session.commit()
            news_id = (await session.execute(select(NewsItem))).scalars().one().id
        cb = _Callback(1001, f"post:{news_id}")
        await post_handler.cb_make_post(cb)
        return cb

    assert run_with_db(scenario).sent == [], "неоплативший получил готовый пост"


def test_a_deleted_news_item_does_not_crash_the_button(run_with_db):
    """
    Кнопка живёт в переписке вечно, а новость чистится.

    Нажатие на пропавшую новость обязано вежливо ответить, а не уронить
    обработчик: упавший обработчик оставляет кнопку крутиться без ответа.
    """

    async def scenario(maker):
        async with maker() as session:
            _subscriber(session)
            await session.commit()
        cb = _Callback(1001, "post:404404")
        await post_handler.cb_make_post(cb)
        return cb

    cb = run_with_db(scenario)
    assert cb.sent == []
    assert cb.answers, "нажатие на удалённую новость осталось без ответа"
    # Ответ именно про пропавшую новость, а не общее «не получилось»: разницу
    # видит подписчик, и по ней он поймёт, ждать ему или нет.
    assert "недоступна" in cb.answers[0], (
        f"ответ не говорит, что новость пропала: {cb.answers[0]!r}"
    )


def test_a_broken_callback_does_not_crash(run_with_db):
    """Битая кнопка из старой переписки не должна ронять обработчик."""

    async def scenario(maker):
        async with maker() as session:
            _subscriber(session)
            await session.commit()
        cb = _Callback(1001, "post:не-число")
        await post_handler.cb_make_post(cb)
        return cb

    assert run_with_db(scenario).sent == []


def test_the_button_handler_is_actually_registered():
    """
    Обработчик подключён к боту.

    Написанный, но не зарегистрированный обработчик — это кнопка, которая
    молча крутится и ничего не делает. Снаружи неотличимо от поломки модели, а
    в логе при этом пусто: Telegram просто не находит, кому отдать нажатие.
    """
    from app.core.config import settings as cfg

    cfg_before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = True
    registered = []

    class _Dispatcher:
        def include_router(self, router):
            registered.append(router)

        def __getattr__(self, name):
            return lambda *a, **kw: None

    import app.main as main_module

    dp = _Dispatcher()
    try:
        main_module.register_handlers(dp)
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = cfg_before
    assert post_handler.router in registered, (
        "роутер кнопки «сделать пост» не подключён — нажатие уйдёт в никуда"
    )


def test_a_subscriber_cannot_fetch_a_post_above_his_tariff(run_with_db):
    """
    Кнопка не выдаёт пост по новости, которая подписчику не полагалась.

    Проверялась только активность подписки, но не то, что ЭТА новость ему
    причиталась. Любой активный подписчик мог подставить произвольный id и
    получить готовый пост: выше своего тарифа, вне окна доставки, старше
    момента подписки.

    То есть самый дорогой тариф «только срочное» давал ровно то же содержимое,
    что и «всё подряд», если перебирать номера. Тарифная сетка держалась только
    в рассылке — а продукт продаётся именно через кнопку.
    """

    async def scenario(maker):
        async with maker() as session:
            # Тариф «только срочное»: уровень 4 и выше.
            session.add(
                Subscriber(
                    user_id=1001,
                    min_level=4,
                    paid_until=time.time() + 30 * HOUR * 24,
                    created_at=time.time() - HOUR,
                )
            )
            now = time.time()
            session.add(
                NewsItem(
                    url="https://a.test/cheap",
                    source="Championat",
                    title="Орлов оценил игру защитника «Зенита»",
                    dt_pub_utc=now - 300,
                    dt_detect_utc=now - 300,
                    importance_level=1,
                )
            )
            await session.commit()
            news_id = (await session.execute(select(NewsItem))).scalars().one().id
        cb = _Callback(1001, f"post:{news_id}")
        await post_handler.cb_make_post(cb)
        return cb

    cb = run_with_db(scenario)
    assert cb.sent == [], (
        "тариф «только срочное» получил пост по новости первого уровня — "
        "кнопка обходит тарифную сетку"
    )
    assert cb.answers, "отказ без ответа оставит кнопку крутиться"


def test_a_post_carries_the_author(run_with_db):
    """
    В готовом посте указан автор.

    В канал он попал сегодняшней правкой как обязательное условие ст. 1274 ГК
    и лицензии CC BY у Sovsport. А в пост, который подписчик копирует в ЧУЖОЙ
    паблик, не попал — то есть отсутствовал ровно там, где нужен юридически.
    """

    async def scenario(maker):
        async with maker() as session:
            _subscriber(session)
            now = time.time()
            session.add(
                NewsItem(
                    url="https://a.test/authored",
                    source="Championat",
                    title="Зенит объявил о продлении контракта",
                    dt_pub_utc=now - 300,
                    dt_detect_utc=now - 300,
                    importance_level=3,
                    is_strict=True,
                    author="Иван Петров",
                )
            )
            await session.commit()
            news_id = (await session.execute(select(NewsItem))).scalars().one().id
        cb = _Callback(1001, f"post:{news_id}")
        await post_handler.cb_make_post(cb)
        return cb

    cb = run_with_db(scenario)
    assert cb.sent, "пост не пришёл"
    assert "Иван Петров" in cb.sent[0], f"в готовом посте нет автора: {cb.sent[0][:140]}"
