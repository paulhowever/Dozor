"""
Кнопки «важно / не важно» под мгновенным алертом.

Канал закрытый — бот, владелец и администратор, — поэтому клавиатура идёт прямо
в канал. Но проверка прав всё равно обязательна: клавиатура путешествует вместе
с сообщением, и если канал когда-нибудь откроют, доверять ей самой нельзя.

Зачем это нужно — в app/services/feedback.py.
"""
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery
from sqlalchemy import select

from app.bot.handlers.admin import deny_if_not_admin
from app.core.database import async_session, NewsItem
from app.services import feedback

log = logging.getLogger("FeedbackHandler")

router = Router()


@router.callback_query(F.data.startswith("fb:"))
async def cb_feedback(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return

    try:
        _, flag, raw_id = (callback.data or "").split(":", 2)
        important = flag == "1"
        news_id = int(raw_id)
    except (ValueError, AttributeError):
        await callback.answer("Не разобрал кнопку.", show_alert=True)
        return

    try:
        async with async_session() as session:
            item = await session.scalar(select(NewsItem).where(NewsItem.id == news_id))
    except Exception as e:
        log.error(f"Feedback: lookup failed: {type(e).__name__}: {e}")
        await callback.answer("База недоступна, оценка не записана.", show_alert=True)
        return

    if item is None:
        # Новость могли удалить кнопкой «Очистить нерелевантные».
        await callback.answer("Новость уже удалена из базы.", show_alert=True)
        return

    user_id = callback.from_user.id if callback.from_user else 0
    if not feedback.record(item.source, item.url, item.title, important, user_id):
        await callback.answer("Не удалось записать. Подробности в логе.", show_alert=True)
        return

    await callback.answer("Важно ✅" if important else "Не важно ❌")

    # Клавиатура снимается, а выбор остаётся виден в тексте: иначе через день
    # непонятно, оценивал ты эту новость или нет.
    mark = "✅ отмечено важной" if important else "❌ отмечено неважной"
    msg = callback.message
    if msg:
        try:
            await msg.edit_text(
                f"{msg.html_text}\n\n<i>{mark}</i>",
                disable_web_page_preview=True,
            )
        except Exception as e:
            # Текст мог не измениться или сообщение оказаться слишком старым для
            # правки — оценка уже записана, терять её из-за этого незачем.
            log.debug(f"Feedback: could not edit the alert: {type(e).__name__}: {e}")
