"""
Начисление подписки после подтверждённого платежа.

Деньги отличаются от новостей тем, что ошибку видно обеим сторонам и она
обидна. Отсюда три правила, каждое закрыто тестом:

* доступ не выдаётся, пока платёж не подтверждён — то же, что «не помечать
  отправленным до успеха», только цена ошибки выше;
* одно подтверждение продлевает подписку РОВНО ОДИН РАЗ, сколько бы раз оно ни
  пришло. Telegram вправе повторить доставку апдейта, и на нашей стороне это
  штатный случай, а не исключение;
* оплата поверх действующей подписки ПРИБАВЛЯЕТ дни к её концу. Сдвигать конец
  от сегодня значит отобрать у заплатившего заранее всё оплаченное — и заметит
  он это не сразу, а через месяц.
"""

import logging
import time

from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.database import Payment, Subscriber, async_session
from app.core.loader import bot

log = logging.getLogger("Payments")

# Длина оплачиваемого периода. Тридцать дней, а не «месяц»: у Telegram период
# подписки жёстко 2592000 секунд, других значений он не принимает, и разъезд
# между нашим «месяцем» и его тридцатью днями пришлось бы чинить вручную.
PERIOD_DAYS = 30

# Самый узкий доступ — безопасное умолчание, когда тариф не разобран.
# «Ноль» в min_level значит «всё подряд», то есть максимум; выдавать его по
# умолчанию значит раздавать самый дорогой тариф за любую сумму.
NARROWEST_LEVEL = 4

DAY = 86400


async def grant(
    session,
    user_id: int,
    charge_id: str,
    source: str,
    stars: int = 0,
    min_level: int | None = None,
    days: int = PERIOD_DAYS,
) -> bool:
    """
    Начислить оплаченный период. True — начислили, False — это повтор.

    Возвращаемое значение различает первое начисление и повтор не для красоты:
    подписчик, получивший два «спасибо за оплату» на один платёж, идёт
    проверять, не списали ли с него дважды.

    Коммит НЕ делается здесь: вызывающий может захотеть записать что-то ещё в
    той же транзакции, а платёж и его следствие обязаны попасть в базу вместе.
    """
    known = (
        await session.execute(select(Payment).where(Payment.charge_id == charge_id))
    ).scalar_one_or_none()
    if known is not None:
        log.info(f"Payment {charge_id} already applied to {user_id}, ignoring repeat")
        return False

    sub = (
        await session.execute(select(Subscriber).where(Subscriber.user_id == user_id))
    ).scalar_one_or_none()
    if sub is None:
        # Заплатить может тот, кого мы ещё не знаем: оплата и есть подписка.
        # Требовать предварительной регистрации значило бы терять деньги на
        # ровном месте — человек заплатил, а доступа нет.
        sub = Subscriber(user_id=user_id, created_at=time.time())
        session.add(sub)

    now = time.time()

    # Продление АТОМАРНОЕ, а не чтение-изменение-запись.
    #
    # Два платежа внахлёст иначе теряют месяц: второй обработчик читает
    # paid_until ДО чужого коммита и затирает его своим. Воспроизведено — вместо
    # шестидесяти дней начислялось тридцать при двух строках в журнале. SQLite
    # конфликта здесь не видит: строка подписчика уже существует.
    #
    # Отсчёт от КОНЦА действующей подписки, если она ещё действует, и от
    # сегодня, если уже истекла. Второе важно не меньше первого: вернувшийся
    # через полгода иначе получил бы подписку, истёкшую пять месяцев назад.
    if sub.id is None:
        # Новый подписчик: строки в базе ещё нет, UPDATE её не найдёт.
        sub.paid_until = max(sub.paid_until or 0.0, now) + days * DAY
    else:
        await session.execute(
            update(Subscriber)
            .where(Subscriber.id == sub.id)
            .values(paid_until=func.max(Subscriber.paid_until, now) + days * DAY)
        )
        await session.refresh(sub)

    if min_level is None:
        # Тариф не разобран — выдаём САМЫЙ УЗКИЙ доступ, а не оставляем
        # умолчание модели. Ноль в min_level означает «всё подряд», то есть
        # максимум, и молчаливое умолчание работало бы против нас: заплативший
        # одну звезду с испорченным payload получал самый дорогой тариф.
        #
        # Такое возможно не только от злого умысла: тариф мог исчезнуть из
        # настроек между выставлением счёта и оплатой.
        if sub.min_level is None or not sub.source:
            sub.min_level = NARROWEST_LEVEL
        log.error(
            f"Payment {charge_id} from {user_id} carried no recognisable tariff; "
            f"granting the narrowest access"
        )
    else:
        sub.min_level = min_level

    # Чем платил — записываем. Колонка существовала, комментарий обещал «нужно
    # для разбора платежей», а заполнял её никто.
    sub.source = source

    # Взводим уведомление заново: одноразовость должна быть одноразовой В
    # ПРЕДЕЛАХ периода. Иначе о следующем истечении мы промолчим — и тем
    # больнее, что подписчик уже привык получать новости.
    sub.expiry_notified = False

    session.add(
        Payment(
            user_id=user_id, charge_id=charge_id, source=source, stars=stars, days=days, paid_at=now
        )
    )
    log.info(f"Granted {days} days to {user_id} via {source} (charge {charge_id})")
    return True


async def notify_expired() -> int:
    """
    Сказать тем, у кого подписка кончилась. Один раз на период.

    Без этого оплаченный продукт просто перестаёт работать в тишине, и
    подписчик решает, что бот сломался, — та же болезнь, что и везде в этом
    проекте. Но повторять каждые два часа нельзя: это уже не забота, а
    навязчивость, от которой блокируют.

    Заблокировавшим не пишем вовсе: сообщение всё равно не дойдёт, а попытка
    съест лимит отправки у тех, кому дойдёт.
    """
    if not settings.ENABLE_SUBSCRIPTIONS:
        return 0

    now = time.time()
    told = 0
    async with async_session() as session:
        rows = (
            (
                await session.execute(
                    select(Subscriber).where(
                        Subscriber.expiry_notified.is_(False),
                        Subscriber.blocked.is_(False),
                        Subscriber.paid_until > 0,
                        Subscriber.paid_until < now,
                    )
                )
            )
            .scalars()
            .all()
        )

        for sub in rows:
            try:
                await bot.send_message(
                    chat_id=sub.user_id,
                    text="Подписка закончилась — новости больше не приходят.\n\n"
                    "Продлить: /subscribe\nВопросы по оплате: /paysupport",
                )
            except Exception as e:
                # Не дошло — флаг не ставим, попробуем в следующий раз. Молча
                # пометить значит навсегда лишить человека объяснения.
                log.warning(f"Failed to tell {sub.user_id} about expiry: {type(e).__name__}: {e}")
                continue
            sub.expiry_notified = True
            told += 1

        if told:
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                log.error(
                    f"Told {told} about expiry but failed to record it: {type(e).__name__}: {e}"
                )
    return told


async def revoke(session, user_id: int, charge_id: str) -> bool:
    """
    Отобрать дни, начисленные платежом, который вернули. True — отобрали.

    Без этого возврат превращается в бесплатную подписку, повторяемую сколько
    угодно раз: заплатил, получил месяц, попросил деньги назад через поддержку
    Telegram — доступ остался. Наше согласие на возврат при этом не требуется,
    так что защищаться надо на своей стороне.

    Отбираем РОВНО столько, сколько дал этот платёж, и не трогаем оплаченное
    другими: подписчик мог платить дважды, и возврат второго — не повод
    аннулировать первый.

    Идемпотентно: повтор события о возврате ничего не отберёт второй раз.
    Коммит, как и в grant, остаётся за вызывающим.
    """
    row = (
        await session.execute(
            select(Payment).where(Payment.charge_id == charge_id, Payment.user_id == user_id)
        )
    ).scalar_one_or_none()
    if row is None:
        # Платежа не знаем — отбирать нечего. Иначе подделанное или запоздавшее
        # событие могло бы срезать чужое оплаченное.
        log.warning(f"Refund for unknown charge {charge_id} from {user_id}, ignoring")
        return False
    if row.refunded_at:
        log.info(f"Refund {charge_id} already applied, ignoring repeat")
        return False

    sub = (
        await session.execute(select(Subscriber).where(Subscriber.user_id == user_id))
    ).scalar_one_or_none()
    if sub is not None:
        # Не опускаемся ниже «сейчас»: отрицательный остаток бессмыслен, а
        # возврат старого платежа не должен уводить подписку в минус.
        await session.execute(
            update(Subscriber)
            .where(Subscriber.id == sub.id)
            .values(paid_until=func.max(Subscriber.paid_until - row.days * DAY, time.time() - 1))
        )
        await session.refresh(sub)

    row.refunded_at = time.time()
    log.warning(f"Refunded {row.days} days from {user_id} (charge {charge_id})")
    return True
