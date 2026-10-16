"""
Кнопки «важно / не важно» под мгновенным алертом.

Канал закрытый — бот, владелец и администратор, — поэтому клавиатура идёт прямо
в канал. Но проверка прав всё равно обязательна: клавиатура путешествует вместе
с сообщением, и если канал когда-нибудь откроют, доверять ей самой нельзя.

Зачем это нужно — в app/services/feedback.py.
"""

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup
from sqlalchemy import select

from app.bot.handlers.admin import deny_if_not_admin
from app.core.constants import escape_attr
from app.core.database import NewsItem, async_session
from app.services import feedback

log = logging.getLogger("FeedbackHandler")

router = Router()


async def _rated_item(callback: CallbackQuery, log_prefix: str, origin: str):
    """
    Общий пролог обеих кнопок: права, разбор, поиск, запись оценки.

    Возвращает (новость, важна) или None, если дальше идти нельзя — на все
    отказы ответ пользователю уже дан.

    Вынесено потому, что этот класс ошибки в ЭТОМ ЖЕ файле уже дал дефект:
    защиту `getattr(msg, 'html_text', None)` починили в одном обработчике из
    двух, а во втором падение молча глоталось. Правило «починил класс — проверь
    все экземпляры» нарушалось самой формой кода: экземпляров было два, и они
    были невидимы друг для друга.

    Различается у обработчиков ровно одно — что они делают с сообщением ПОСЛЕ
    записи: под алертом дописывается пометка, под дайджестом снимается пара
    кнопок. Это и остаётся в них. Плюс `origin`: под чем стояла кнопка, чтобы
    кнопочную оценку можно было отличить от слепой и склеить с ней по url.
    """
    if await deny_if_not_admin(callback):
        return None

    try:
        _, flag, raw_id = (callback.data or "").split(":", 2)
        important = flag == "1"
        news_id = int(raw_id)
    except (ValueError, AttributeError):
        await callback.answer("Не разобрал кнопку.", show_alert=True)
        return None

    try:
        async with async_session() as session:
            item = await session.scalar(select(NewsItem).where(NewsItem.id == news_id))
    except Exception as e:
        log.error(f"{log_prefix}: lookup failed: {type(e).__name__}: {e}", exc_info=True)
        await callback.answer("База недоступна, оценка не записана.", show_alert=True)
        return None

    if item is None:
        # Новость могли удалить кнопкой «Очистить нерелевантные».
        await callback.answer("Новость уже удалена из базы.", show_alert=True)
        return None

    user_id = callback.from_user.id if callback.from_user else 0
    if not feedback.record(
        item.source,
        item.url,
        item.title,
        important,
        user_id,
        origin=origin,
        level=item.importance_level,
    ):
        await callback.answer("Не удалось записать. Подробности в логе.", show_alert=True)
        return None

    return item, important


@router.callback_query(F.data.startswith("fb:"))
async def cb_feedback(callback: CallbackQuery):
    rated = await _rated_item(callback, "Feedback", "alert")
    if rated is None:
        return
    item, important = rated

    await callback.answer("Важно ✅" if important else "Не важно ❌")

    # Клавиатура снимается, а выбор остаётся виден в тексте: иначе через день
    # непонятно, оценивал ты эту новость или нет.
    mark = "✅ отмечено важной" if important else "❌ отмечено неважной"
    msg = callback.message
    if msg:
        try:
            # html_text есть не у всякого сообщения — у подписи к медиа его
            # нет. Защита стояла только во втором обработчике, а здесь падение
            # молча глоталось except'ом ниже: класс ошибки был закрыт наполовину.
            await msg.edit_text(
                f"{getattr(msg, 'html_text', None) or ''}\n\n<i>{mark}</i>",
                disable_web_page_preview=True,
            )
        except Exception as e:
            # Текст мог не измениться или сообщение оказаться слишком старым для
            # правки — оценка уже записана, терять её из-за этого незачем.
            log.debug(f"Feedback: could not edit the alert: {type(e).__name__}: {e}")


@router.callback_query(F.data.startswith("fbd:"))
async def cb_digest_feedback(callback: CallbackQuery):
    """
    Оценка новости, вынесенной наверх дайджеста.

    Отличается от кнопки под алертом одним: правится не текст, а клавиатура.
    Дайджест общий на десяток новостей, и дописывать в его конец «отмечено
    важной» бессмысленно — непонятно, что именно отмечено. Вместо этого
    исчезает пара кнопок той строки, которую оценили.
    """
    rated = await _rated_item(callback, "Digest feedback", "digest")
    if rated is None:
        return
    item, important = rated

    await callback.answer(f"{'Важно ✅' if important else 'Не важно ❌'}: {item.title[:40]}")

    # Сообщение старше двух суток приходит как InaccessibleMessage: у него нет
    # ни reply_markup, ни html_text. Прямое чтение падало здесь с
    # AttributeError уже после записи оценки — тот же класс, что с html_text.
    msg = callback.message
    markup = getattr(msg, "reply_markup", None)
    if not msg or not markup:
        return

    rows = [
        row
        for row in markup.inline_keyboard
        if not any((b.callback_data or "").endswith(f":{item.id}") for b in row)
    ]
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    # html_text есть не у всякого сообщения (например, у подписи к медиа), а
    # ронять отмену клавиатуры из-за этого незачем.
    text = mark_line(getattr(msg, "html_text", None) or "", item.url, important)
    try:
        await msg.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except Exception as e:
        # Оценка записана; неудачная правка сообщения её не отменяет.
        log.debug(f"Digest feedback: could not edit the digest: {type(e).__name__}: {e}")


MARKS = {True: "\u2705", False: "\u274c"}


def mark_line(text: str, url: str, important: bool) -> str:
    """
    Дописать пометку в конец строки с этой новостью.

    Под алертом нажатие дописывает «отмечено важной» в текст, и через день
    видно, оценивал ты новость или пролистал. В дайджесте этого не было: кнопки
    исчезали, а следа не оставалось. Правим ровно одну строку — ту, где стоит
    ссылка на оценённую новость; остальные не трогаем, они чужие.

    Строка ищется по ссылке, а не по идентификатору: id в тексте нет, зато href
    там ровно один на новость.
    """
    mark = MARKS[important]
    other = MARKS[not important]
    # В сообщении ссылка уже экранирована той же функцией, что и при сборке
    # дайджеста. Искать сырой url значило не найти строку с «&» в пути: она
    # лежит в тексте как «&amp;», пометка молча не проставлялась бы.
    needle = escape_attr(url) if url else ""
    out = []
    for line in text.split("\n"):
        if needle and needle in line:
            # Повторное нажатие не должно наращивать хвост из значков.
            line = line.removesuffix(f" {mark}").removesuffix(f" {other}")
            line = f"{line} {mark}"
        out.append(line)
    return "\n".join(out)
