"""
Оплата подписки: звёзды и внешняя ссылка.

Два требования Telegram здесь не рекомендации, а условия работы.

На `pre_checkout_query` надо ответить в течение десяти секунд, иначе платёж
отменяется на стороне Telegram. Выглядеть это будет как поломка бота, а не как
наш отказ: подписчик увидит ошибку оплаты, деньги не спишутся, и он уйдёт.

Бот обязан отвечать на `/paysupport` — прямое требование ToS для платных ботов,
а не вежливость.

Про второй контур. Оплата вне Stars за цифровой доступ нарушает ToS §6.2, и
санкция — недоступность бота из сторовых версий Telegram; решение о нём принято
владельцем осознанно. Но сегодня контура НЕТ в коде вовсе, и это важнее правил:
начисление вызывается только из обработчика звёзд, так что кнопка внешней оплаты
была бы способом взять деньги и не дать ничего. Она убрана до тех пор, пока не
появится подтверждение с подписью, привязка к аккаунту и сверка суммы.
"""

import logging
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy import select

from app.bot.handlers.admin import is_admin
from app.core import profile
from app.core.config import settings
from app.core.constants import IMPORTANCE_SCALE
from app.core.database import Subscriber, async_session
from app.core.loader import bot
from app.services import payments, subscriptions

log = logging.getLogger("Payment")
router = Router()

PAY_PREFIX = "buy:"

NAMES = {4: "Только срочное", 3: "Важное", 0: "Всё подряд"}


def _read_tariffs() -> tuple[dict[int, int], list[str]]:
    """
    Разбор настройки «4:150,3:250» — и список всего, что в ней не так.

    Один проход на оба ответа намеренно: две функции, читающие строку по
    отдельности, разошлись бы молча, и жалоба при старте перестала бы
    соответствовать тому, что реально продаётся.

    Испорченная пара ВЫБРАСЫВАЕТСЯ, а не чинится догадкой. Продать тариф,
    который мы не поняли, — это взять деньги за то, о чём не договорились.
    """
    prices, problems = {}, []
    for pair in settings.TARIFF_STARS.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if ":" not in pair:
            problems.append(f"{pair!r}: нет двоеточия между уровнем и ценой")
            continue
        level, price = pair.split(":", 1)
        try:
            level, price = int(level), int(price)
        except ValueError:
            problems.append(f"{pair!r}: уровень и цена должны быть целыми числами")
            continue

        # Уровень сверяется СО ШКАЛОЙ, а не с диапазоном по месту: шкала
        # важности живёт в одном месте, и второе определение «какие уровни
        # бывают» разъехалось бы с ней при первом же её расширении.
        #
        # Эта ветка — единственная, где опечатка берёт деньги и не даёт ничего:
        # `9:150` вместо `4:150` выглядит рабочей кнопкой, подписка становится
        # активной, а новостей выше четвёртого уровня не существует.
        if level not in IMPORTANCE_SCALE:
            problems.append(
                f"{pair!r}: уровня {level} нет на шкале важности "
                f"{min(IMPORTANCE_SCALE)}..{max(IMPORTANCE_SCALE)} — "
                f"подписчик не получил бы ни одной новости"
            )
            continue
        if price < 1:
            problems.append(f"{pair!r}: цена {price} — Telegram не примет такой счёт")
            continue
        prices[level] = price
    return prices, problems


def tariffs() -> dict[int, int]:
    """Уровень важности -> цена в звёздах. Только то, что можно продавать."""
    return _read_tariffs()[0]


def tariff_problems() -> list[str]:
    """Что не так с настройкой тарифов. Пустой список — всё в порядке."""
    return _read_tariffs()[1]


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
    async with async_session() as session:
        sub = (
            await session.execute(
                select(Subscriber).where(Subscriber.user_id == message.from_user.id)
            )
        ).scalar_one_or_none()
        await _unblock(session, sub)

    rows = [
        [
            InlineKeyboardButton(
                text=f"{NAMES.get(level, level)} — {price} ⭐", callback_data=f"{PAY_PREFIX}{level}"
            )
        ]
        for level, price in sorted(tariffs().items())
    ]
    # Кнопки внешней оплаты здесь НЕТ, и это не забывчивость.
    #
    # `grant` вызывается ровно из одного места — обработчика звёзд ниже. Ссылка
    # на внешнюю оплату вела бы к списанию, после которого в коде физически нет
    # ничего, что выдало бы доступ: ни вебхука, ни админской команды. Это не
    # дыра в защите, а способ взять деньги и не дать ничего, с восстановлением
    # только правкой базы руками.
    #
    # Второй контур вернётся, когда у него появится: подтверждение с подписью
    # провайдера, привязка платежа к Telegram-аккаунту (ссылка сейчас одна на
    # всех и не говорит, кому начислять), сверка суммы с тарифом и защита от
    # воспроизведения. До тех пор EXTERNAL_PAY_URL не используется.
    await message.answer(
        f"Лента новостей {profile.text('about')} в личку, тридцать дней.\n\n"
        "Тариф — это минимальная важность новости, с которой она вам придёт.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith(PAY_PREFIX))
async def cb_buy(callback: CallbackQuery):
    """Выставить счёт в звёздах."""
    try:
        level = int(callback.data[len(PAY_PREFIX) :])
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
        description=f"Новости {profile.text('about')} в личку, 30 дней",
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
        try:
            granted = await payments.grant(
                session,
                message.from_user.id,
                charge_id=sp.telegram_payment_charge_id,
                source="stars",
                stars=sp.total_amount or 0,
                min_level=level,
            )
            await session.commit()
        except Exception as e:
            # Ловим начисление ВМЕСТЕ с коммитом, а не только коммит. Упасть
            # может и сам grant — на чтении журнала платежей, на нарушении
            # уникальности при перекрывающемся повторе. Раньше такое исключение
            # улетало мимо обработчика: деньги списаны, подписчик не получил ни
            # объяснения, ни строки в логе, а мы — ни следа.
            # Деньги списаны, а доступ не записан. Это худший из возможных
            # исходов, и он обязан быть громким: подписчик заплатил и ничего
            # не получил, а вернуть ему деньги можно только руками.
            await session.rollback()
            log.error(
                f"PAID BUT NOT GRANTED user={message.from_user.id} "
                f"charge={sp.telegram_payment_charge_id}: {type(e).__name__}: {e}",
                exc_info=True,
            )
            await message.answer(
                "Оплата прошла, но доступ выдать не удалось. "
                "Напишите /paysupport — разберёмся вручную."
            )
            return

    if granted:
        await message.answer(
            "Оплата получена, подписка продлена на 30 дней. "
            "Новости начнут приходить в ближайшие минуты."
        )


async def _unblock(session, sub) -> None:
    """
    Снять пометку «заблокировал бота»: раз он написал, значит не блокирует.

    Флаг ставился при 403 и не снимался нигде, а /status обещал «разблокируйте,
    и доставка возобновится». Обещание было ложным: платящий подписчик,
    заблокировавший бота на час, оставался без ленты навсегда — и без
    уведомления об истечении тоже, оно фильтрует blocked.

    Сообщение от подписчика — самый надёжный признак разблокировки, какой у нас
    есть: отдельного события Telegram об этом не присылает.
    """
    if sub is not None and sub.blocked:
        sub.blocked = False
        try:
            await session.commit()
            log.info(f"Subscriber {sub.user_id} is reachable again")
        except Exception as e:
            await session.rollback()
            log.error(f"Failed to unblock {sub.user_id}: {type(e).__name__}: {e}")


@router.message(F.refunded_payment)
async def on_refunded(message: Message):
    """
    Платёж вернули — отбираем начисленное.

    Событие приходит от Telegram: возврат инициирует поддержка по обращению
    подписчика, нашего согласия не требуется. Без этого обработчика возврат
    был бы бесплатной подпиской, повторяемой сколько угодно раз.

    Подписчику говорим прямо: это не наказание и не ошибка, а следствие его же
    обращения, и молчание здесь читалось бы как поломка.
    """
    rp = message.refunded_payment
    charge = getattr(rp, "telegram_payment_charge_id", "")

    async with async_session() as session:
        revoked = await payments.revoke(session, message.from_user.id, charge_id=charge)
        try:
            await session.commit()
        except Exception as e:
            await session.rollback()
            # Деньги у подписчика, доступ у него же. Громко, потому что дальше
            # это чинится только руками.
            log.error(
                f"REFUNDED BUT NOT REVOKED user={message.from_user.id} "
                f"charge={charge}: {type(e).__name__}: {e}",
                exc_info=True,
            )
            return

    if revoked:
        await message.answer(
            "Оплата возвращена, доступ к ленте снят.\n\nПодписаться снова: /subscribe"
        )


@router.message(Command("status"))
async def cmd_status(message: Message):
    """Что с подпиской."""
    async with async_session() as session:
        sub = (
            await session.execute(
                select(Subscriber).where(Subscriber.user_id == message.from_user.id)
            )
        ).scalar_one_or_none()
        await _unblock(session, sub)

    if sub is None or not subscriptions.is_active(sub):
        await message.answer("Подписки нет. Тарифы — /subscribe")
        return

    days = int((sub.paid_until - time.time()) / 86400)
    await message.answer(
        f"Тариф: {NAMES.get(sub.min_level, sub.min_level)}\nОсталось дней: {days}\n"
    )


@router.message(Command("refund"))
async def cmd_refund(message: Message):
    """
    Вернуть деньги подписчику: /refund <user_id> <charge_id>.

    ToS обязывает отвечать на /paysupport, и самый частый повод обращения —
    «списалось, а доступа нет». Без этой команды урегулирование выглядело так:
    найти charge_id в логах контейнера, вызвать метод из питоновской консоли
    внутри docker, потом руками поправить paid_until. Для спора о деньгах
    цепочка слишком длинная, чтобы пройти её без ошибки.

    Порядок шагов: сначала возврат у Telegram, потом снятие доступа. Обратный
    оставил бы подписчика без ленты и без денег, если возврат не прошёл, — а
    это худший из двух возможных исходов.
    """
    if not is_admin(message.from_user.id if message.from_user else 0):
        await message.answer("Эта команда не для вас.")
        return

    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit():
        await message.answer("Нужно: /refund <user_id> <charge_id>")
        return
    user_id, charge_id = int(parts[1]), parts[2]

    try:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
    except Exception as e:
        log.error(
            f"Refund of {charge_id} for {user_id} failed: {type(e).__name__}: {e}", exc_info=True
        )
        await message.answer(f"Telegram отказал: {type(e).__name__}. Доступ не тронут.")
        return

    async with async_session() as session:
        revoked = await payments.revoke(session, user_id, charge_id=charge_id)
        try:
            await session.commit()
        except Exception as e:
            await session.rollback()
            # Деньги уже вернули, а доступ остался. Громко: дальше только руками.
            log.error(
                f"REFUNDED BUT NOT REVOKED user={user_id} charge={charge_id}: "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )
            await message.answer("Деньги вернули, но доступ снять не удалось. Подробности в логе.")
            return

    await message.answer(
        f"Возврат {charge_id} выполнен."
        + ("" if revoked else " Платёж нам неизвестен — доступ не менялся.")
    )


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message):
    """Ответ на /paysupport — прямое требование ToS для платных ботов."""
    await message.answer(
        "Вопросы по оплате.\n\n"
        "Подписка — тридцать дней с момента оплаты, автопродления нет: "
        "чтобы продлить, оплатите ещё раз.\n"
        "Если деньги списались, а доступа нет — напишите сюда, разберёмся вручную.\n\n"
        "Текущее состояние: /status"
    )
