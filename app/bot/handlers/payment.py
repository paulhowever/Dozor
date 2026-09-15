"""
Оплата подписки: звёзды и внешняя ссылка.

Два требования Telegram здесь не рекомендации, а условия работы.

На `pre_checkout_query` надо ответить в течение десяти секунд, иначе платёж
отменяется на стороне Telegram. Выглядеть это будет как поломка бота, а не как
наш отказ: подписчик увидит ошибку оплаты, деньги не спишутся, и он уйдёт.

Бот обязан отвечать на `/paysupport` — прямое требование ToS для платных ботов,
а не вежливость.

Про второй контур сказано в плане и повторено здесь, чтобы не потерялось:
оплата вне Stars за цифровой доступ нарушает ToS §6.2, и санкция — недоступность
бота из сторовых версий Telegram. Решение принято владельцем осознанно. Отсюда
конструкция: приём денег живёт ВНЕ бота, бот только показывает ссылку и
начисляет по подтверждению, а Stars остаются контуром по умолчанию — их нельзя
отключить извне.
"""
import logging
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           LabeledPrice, Message, PreCheckoutQuery)

from app.core.config import settings
from app.core.database import async_session, Subscriber
from app.core.loader import bot
from app.services import payments, subscriptions
from sqlalchemy import select

log = logging.getLogger("Payment")
router = Router()

PAY_PREFIX = "buy:"

NAMES = {4: "Только срочное", 3: "Важное", 0: "Всё подряд"}


def tariffs() -> dict[int, int]:
    """Уровень важности -> цена в звёздах. Разбор настройки «4:150,3:250»."""
    out = {}
    for pair in settings.TARIFF_STARS.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        level, price = pair.split(":", 1)
        try:
            out[int(level)] = int(price)
        except ValueError:
            log.error(f"Broken tariff in TARIFF_STARS: {pair!r}")
    return out


def _parse_payload(payload: str) -> int | None:
    """Уровень тарифа из заказа. None — заказ непонятен, брать деньги нельзя."""
    if not payload or not payload.startswith("tier:"):
        return None
    try:
        level = int(payload[5:])
    except ValueError:
        return None
    return level if level in tariffs() else None


@router.message(Command("subscribe"))
async def cmd_subscribe(message: Message):
    """Показать тарифы."""
    rows = [[InlineKeyboardButton(
        text=f"{NAMES.get(level, level)} — {price} ⭐",
        callback_data=f"{PAY_PREFIX}{level}")] for level, price in sorted(tariffs().items())]
    if settings.EXTERNAL_PAY_URL:
        rows.append([InlineKeyboardButton(text="Оплатить по СБП",
                                          url=settings.EXTERNAL_PAY_URL)])
    await message.answer(
        "Лента новостей о «Зените» в личку, тридцать дней.\n\n"
        "Тариф — это минимальная важность новости, с которой она вам придёт.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith(PAY_PREFIX))
async def cb_buy(callback: CallbackQuery):
    """Выставить счёт в звёздах."""
    try:
        level = int(callback.data[len(PAY_PREFIX):])
    except (TypeError, ValueError):
        await callback.answer("Кнопка устарела")
        return

    price = tariffs().get(level)
    if price is None:
        await callback.answer("Такого тарифа больше нет", show_alert=True)
        return

    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title=f"Подписка: {NAMES.get(level, level)}",
        description="Новости о «Зените» в личку, 30 дней",
        payload=f"tier:{level}",
        currency="XTR",
        prices=[LabeledPrice(label="30 дней", amount=price)],
    )
    await callback.answer()


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    """
    Подтвердить заказ до списания.

    Отвечать обязательно и быстро: без ответа Telegram отменяет платёж через
    десять секунд, и для подписчика это выглядит поломкой бота, а не отказом.

    Непонятный заказ отклоняется ЯВНО, а не пропускается: пропустить значит
    взять деньги, не зная, за какой тариф, и потом разбираться вручную с
    человеком, у которого уже списали.
    """
    if _parse_payload(query.invoice_payload) is None:
        log.error(f"Rejecting payment with unknown payload: {query.invoice_payload!r}")
        await query.answer(ok=False, error_message="Не удалось распознать заказ")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_paid(message: Message):
    """
    Начислить оплаченный период.

    Благодарим ровно один раз: подписчик, получивший два подтверждения на один
    платёж, идёт проверять, не списали ли с него дважды, — и это худшее, чем
    можно встретить нового клиента.
    """
    sp = message.successful_payment
    level = _parse_payload(sp.invoice_payload)

    async with async_session() as session:
        granted = await payments.grant(
            session, message.from_user.id,
            charge_id=sp.telegram_payment_charge_id,
            source="stars", stars=sp.total_amount or 0, min_level=level)
        try:
            await session.commit()
        except Exception as e:
            # Деньги списаны, а доступ не записан. Это худший из возможных
            # исходов, и он обязан быть громким: подписчик заплатил и ничего
            # не получил, а вернуть ему деньги можно только руками.
            await session.rollback()
            log.error(f"PAID BUT NOT GRANTED user={message.from_user.id} "
                      f"charge={sp.telegram_payment_charge_id}: {type(e).__name__}: {e}",
                      exc_info=True)
            await message.answer("Оплата прошла, но доступ выдать не удалось. "
                                 "Напишите /paysupport — разберёмся вручную.")
            return

    if granted:
        await message.answer("Оплата получена, подписка продлена на 30 дней. "
                             "Новости начнут приходить в ближайшие минуты.")


@router.message(Command("status"))
async def cmd_status(message: Message):
    """Что с подпиской."""
    async with async_session() as session:
        sub = (await session.execute(select(Subscriber).where(
            Subscriber.user_id == message.from_user.id))).scalar_one_or_none()

    if sub is None or not subscriptions.is_active(sub):
        await message.answer("Подписки нет. Тарифы — /subscribe")
        return

    days = int((sub.paid_until - time.time()) / 86400)
    await message.answer(
        f"Тариф: {NAMES.get(sub.min_level, sub.min_level)}\n"
        f"Осталось дней: {days}\n"
        + ("\n⚠️ Вы заблокировали бота — новости не доходят. "
           "Разблокируйте, и доставка возобновится." if sub.blocked else ""))


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message):
    """Ответ на /paysupport — прямое требование ToS для платных ботов."""
    await message.answer(
        "Вопросы по оплате.\n\n"
        "Подписка — тридцать дней с момента оплаты, автопродления нет: "
        "чтобы продлить, оплатите ещё раз.\n"
        "Если деньги списались, а доступа нет — напишите сюда, разберёмся вручную.\n\n"
        "Текущее состояние: /status")
