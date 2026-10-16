"""
Слепая разметка в личке с ботом: /label и кнопки под карточкой.

Зачем и почему порядок по хешу — в app/services/survey.py. Здесь только
доставка, и вся она — ответом в ту же личку: модуль не импортирует ни `bot`,
ни `TELEGRAM_CHANNEL`, и в канал отсюда не уходит ничего.

Порядок в обработчике нажатия несущий: сначала запись, потом всё остальное.
Следующая карточка считается ПОСЛЕ записи — иначе придёт та же новость. Сбой
Telegram после записи оценку не отменяет, поэтому каждый вызов Telegram после
неё идёт через `_safe`. Не записалось — карточка не трогается и следующей нет:
повтором служит живая кнопка. На каждое нажатие — ровно один ответ, иначе
Telegram крутит кнопку как зависшую.
"""

import logging
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from app.bot.handlers.admin import deny_if_not_admin, is_admin
from app.services import survey

log = logging.getLogger("LabelHandler")

router = Router()

ONLY_PRIVATE = "Разметка — только в личке с ботом"

# lbl:{буква вердикта}:{id новости}:{8 hex отпечатка ссылки}
_PRESS = re.compile(
    re.escape(survey.PREFIX) + "([" + "".join(survey.CODES) + "])" + r":([0-9]{1,19}):([0-9a-f]{8})"
)


def parse(data: str | None):
    """
    `lbl:go` → ("go",); `lbl:{y|n|x|s}:{id}:{тег}` → ("rate", вердикт, id, тег).

    Всё прочее — None. Разбор свой, а не `_rated_item` кнопок под алертом: там
    любой флаг, кроме «1», записывается как «не важно», а здесь такая буква
    была бы ядом для обучения P-17 — неважной молча становилась бы новость,
    которую владелец не оценивал.
    """
    if data == f"{survey.PREFIX}go":
        return ("go",)
    match = _PRESS.fullmatch(data or "")
    if not match:
        return None
    code, news_id, tag = match.groups()
    return ("rate", survey.CODES[code], int(news_id), tag)


async def _safe(awaitable):
    """
    Дождаться вызова Telegram, проглотив ошибку.

    После простоя ответ на нажатие отвергается с «query is too old», повторная
    правка — с «message is not modified». Оценка к этому моменту уже записана,
    и терять из-за этого следующую карточку незачем. Сообщения без правки
    вовсе (InaccessibleMessage) обходятся через getattr у вызывающего: метода,
    которого нет, нечего и ждать.
    """
    try:
        return await awaitable
    except Exception as e:
        log.debug(f"Label: Telegram call failed: {type(e).__name__}: {e}")
        return None


def _is_private(msg) -> bool:
    return getattr(getattr(msg, "chat", None), "type", None) == "private"


async def _send_next(msg) -> None:
    """Прислать следующую карточку ответом в ту же личку."""
    answer = getattr(msg, "answer", None)
    if answer is None:
        return
    try:
        card = await survey.next_card()
        done = len(survey.answered())
    except Exception as e:
        log.error(f"Label: picking the next card failed: {type(e).__name__}: {e}", exc_info=True)
        await _safe(answer("Журнал или база недоступны — следующую покажу по /label"))
        return
    if card is None:
        await _safe(answer(f"Размечать нечего: оценено всё ({done}). Новые придут с опросами."))
        return
    await _safe(
        answer(
            survey.render_card(card, done + 1),
            reply_markup=survey.card_keyboard(card),
            disable_web_page_preview=True,
            disable_notification=True,
        )
    )


@router.message(Command("label"))
async def cmd_label(message: Message):
    # Постороннему не отвечаем ничего — так же, как /admin.
    if not message.from_user or not is_admin(message.from_user.id):
        return
    if not _is_private(message):
        await _safe(message.answer(ONLY_PRIVATE))
        return
    await _send_next(message)


@router.callback_query(F.data.startswith(survey.PREFIX))
async def cb_label(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return

    parsed = parse(callback.data)
    if parsed is None:
        await callback.answer("Не разобрал кнопку.", show_alert=True)
        return

    msg = callback.message
    if msg is not None and not _is_private(msg):
        await callback.answer(ONLY_PRIVATE, show_alert=True)
        return

    if parsed[0] == "go":
        await _safe(callback.answer())
        await _send_next(msg)
        return

    _, verdict, news_id, tag = parsed
    try:
        card = await survey.lookup(news_id)
    except Exception as e:
        log.error(f"Label: lookup failed: {type(e).__name__}: {e}", exc_info=True)
        await callback.answer("База недоступна, оценка не записана.", show_alert=True)
        return

    # Тег не совпал — под этим id уже другая новость: SQLite отдаёт удалённый
    # максимальный id заново. Писать нельзя ничего, иначе оценка ляжет на
    # чужой заголовок.
    if card is None or survey.tag(card.url) != tag:
        await _safe(callback.answer("Этой новости уже нет в базе — показываю следующую"))
        drop = getattr(msg, "edit_reply_markup", None)
        if drop is not None:
            await _safe(drop(reply_markup=None))
        await _send_next(msg)
        return

    outcome = survey.record_once(card, verdict)
    if outcome == "failed":
        await callback.answer("Не записано, подробности в логе — нажмите ещё раз", show_alert=True)
        return
    if outcome == "duplicate":
        await callback.answer("Уже записано")
        return

    if msg is None:
        await _safe(callback.answer("Записано. Следующая — /label"))
        return
    await _safe(callback.answer("✅ записано"))
    edit = getattr(msg, "edit_text", None)
    if edit is not None:
        await _safe(edit(survey.render_done(card, verdict), disable_web_page_preview=True))
    await _send_next(msg)
