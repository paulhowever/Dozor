"""
Кнопка «сделать пост» под новостью в личке подписчика.

Права здесь проверяются НЕ так, как в канале, и это главное отличие. В канале
кнопки видит владелец, и защита — `ADMIN_IDS`. Здесь кнопку жмёт подписчик,
который админом не является: проверка по `ADMIN_IDS` ответила бы ему
«недостаточно прав» на кнопку, за которую он заплатил. Это первый баг, который
случился бы в день запуска, и случился бы у КАЖДОГО клиента сразу.

Право здесь одно — оплаченная подписка.
"""

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery
from sqlalchemy import select

from app.core.database import NewsItem, Subscriber, async_session
from app.services import rewrite, subscriptions
from app.services.delivery import POST_PREFIX

log = logging.getLogger("PostButton")
router = Router()


@router.callback_query(F.data.startswith(POST_PREFIX))
async def cb_make_post(callback: CallbackQuery):
    """
    Собрать готовый к вставке пост и прислать его отдельным сообщением.

    Отдельным, а не правкой исходного: подписчику нужно скопировать текст, а
    заменённое сообщение стирает саму новость, к которой он может захотеть
    вернуться.
    """
    try:
        news_id = int(callback.data[len(POST_PREFIX) :])
    except (TypeError, ValueError):
        # Кнопка из старой переписки или подделка. Отвечаем, чтобы она не
        # крутилась вечно, но ничего не делаем.
        await callback.answer("Кнопка устарела")
        return

    async with async_session() as session:
        sub = (
            await session.execute(
                select(Subscriber).where(Subscriber.user_id == callback.from_user.id)
            )
        ).scalar_one_or_none()
        if sub is None or not subscriptions.is_active(sub):
            # Неоплативший и посторонний отвечаются одинаково: кому-то из них
            # знать, что новость существует, незачем.
            await callback.answer("Нужна активная подписка", show_alert=True)
            return

        # Отбор ТОТ ЖЕ, что в рассылке, а не просто «новость с таким id».
        #
        # Раньше проверялась только активность подписки, и любой подписчик мог
        # подставить произвольный номер: получить пост выше своего тарифа, вне
        # окна доставки, старше момента подписки. То есть самый дорогой тариф
        # «только срочное» давал ровно то же, что «всё подряд», если перебирать
        # номера, — а продукт продаётся именно через эту кнопку.
        item = (
            await session.execute(
                select(NewsItem)
                .where(NewsItem.id == news_id)
                .where(*subscriptions.deliverable(sub))
            )
        ).scalar_one_or_none()
        # Поля снимаем ВНУТРИ сессии: после её закрытия обращение к незагруженному
        # атрибуту уходит в ленивый догруз, который в async падает с
        # MissingGreenlet. Сегодня это работает по случайности — коммита здесь
        # нет, — и один добавленный commit() превратил бы кнопку в ошибку.
        fields = None if item is None else (item.title, item.url, item.source, item.author)

    if item is None:
        # Кнопка живёт в переписке вечно, а новости чистятся. Вежливый ответ,
        # а не падение: упавший обработчик оставляет кнопку крутиться.
        await callback.answer("Новость больше недоступна", show_alert=True)
        return

    try:
        post = rewrite.make_post(*fields)
    except Exception as e:
        log.error(
            f"Failed to build post for news={news_id}: {type(e).__name__}: {e}", exc_info=True
        )
        await callback.answer("Не получилось собрать пост", show_alert=True)
        return

    await callback.message.answer(post, parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()
