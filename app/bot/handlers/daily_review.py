"""
Ответы на вечерний вопрос: балл кнопкой и свободный комментарий ответом.

Про доверие. Балл приходит callback-запросом, у него всегда есть from_user, и
права проверяются как везде. Комментарий приходит постом в канале, а у поста в
канале автора нет вовсе — Telegram подписывает его каналом, не человеком.
Поэтому единственная граница здесь — право писать в сам канал: он закрытый, в
нём бот, владелец и администратор. Это та же посылка, на которой держатся
кнопки под алертами, и она записана явно, чтобы при открытии канала о ней
вспомнили.

Зачем всё это — в app/services/daily_review.py.
"""

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from app.bot.handlers.admin import deny_if_not_admin
from app.core.config import settings
from app.services import daily_review

log = logging.getLogger("DailyReviewHandler")


def card_counters(date: str) -> dict:
    """Счётчики дня из журнала — чтобы перерисовать карточку, не потеряв их."""
    card = daily_review.find_by_date(date)
    return (card or {}).get("counters", {})


router = Router()

# Длиннее этого комментарий почти наверняка не комментарий, а пересланная
# простыня. Режем, чтобы журнал оставался читаемым.
COMMENT_LIMIT = 1000


@router.callback_query(F.data.startswith("day:"))
async def cb_daily_score(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return

    try:
        _, date, raw_score = (callback.data or "").split(":", 2)
        score = int(raw_score)
    except (ValueError, AttributeError):
        await callback.answer("Не разобрал кнопку.", show_alert=True)
        return

    if not 1 <= score <= 10:
        await callback.answer("Балл вне шкалы.", show_alert=True)
        return

    user_id = callback.from_user.id if callback.from_user else 0
    if not daily_review.record_score(date, score, user_id):
        await callback.answer("Не удалось записать. Подробности в логе.", show_alert=True)
        return

    await callback.answer(f"Записал: {score}")

    msg = callback.message
    if msg:
        try:
            # Клавиатура снимается, балл остаётся в тексте: иначе через неделю
            # непонятно, оценивал ты этот день или пролистал.
            # Клавиатура остаётся: record_score разрешает переоценку, и снимать
            # кнопки значило бы обещать в докстринге то, чего нельзя сделать.
            await msg.edit_text(
                f"{daily_review.render(date, card_counters(date))}\n\n"
                f"<b>Оценка: {score}/10</b>\n"
                f"<i>Передумаешь — жми снова. Дописать словами — ответь на это сообщение.</i>",
                reply_markup=daily_review.keyboard(date),
                disable_web_page_preview=True,
            )
        except Exception as e:
            # Балл уже записан; неудачная правка сообщения его не отменяет.
            log.debug(f"Daily review: could not edit the card: {type(e).__name__}: {e}")


def _is_our_channel(message: Message) -> bool:
    """
    Пришло ли сообщение из нашего канала. Про карточку здесь не проверяется
    ничего — это делает вызывающий, сверяя message_id по журналу.

    Регистр не важен: Telegram отдаёт канонический @username, а в .env его
    могли записать иначе. При точном сравнении настоящий канал не проходил бы
    проверку, и комментарии перестали бы записываться совсем — молча.
    """
    channel = str(settings.TELEGRAM_CHANNEL).casefold()
    username = message.chat.username
    if username and f"@{username}".casefold() == channel:
        return True
    return str(message.chat.id) == channel


@router.channel_post(F.reply_to_message)
async def on_comment(message: Message):
    if not (message.text or message.caption) or not _is_our_channel(message):
        return

    card = daily_review.find_by_message(message.reply_to_message.message_id)
    if card is None:
        # Ответили на обычный пост канала — нас это не касается.
        return

    # Сверяем и чат: message_id уникален только внутри чата, и одного его мало,
    # если бот когда-нибудь окажется в другом канале с тем же @username.
    known_chat = card.get("chat_id")
    if known_chat is not None and known_chat != message.chat.id:
        log.warning(
            f"Daily review {card['date']}: reply came from chat {message.chat.id}, "
            f"card belongs to {known_chat}; ignoring"
        )
        return

    text = (message.text or message.caption or "").strip()[:COMMENT_LIMIT]
    if not text:
        return

    if daily_review.record_comment(card["date"], text):
        log.info(f"Daily review {card['date']}: comment recorded ({len(text)} chars)")
    else:
        log.error(f"Daily review {card['date']}: comment lost, card not found in the journal")
