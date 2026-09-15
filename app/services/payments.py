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

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session, Payment, Subscriber
from app.core.loader import bot

log = logging.getLogger("Payments")

# Длина оплачиваемого периода. Тридцать дней, а не «месяц»: у Telegram период
# подписки жёстко 2592000 секунд, других значений он не принимает, и разъезд
# между нашим «месяцем» и его тридцатью днями пришлось бы чинить вручную.
PERIOD_DAYS = 30

DAY = 86400


async def grant(session, user_id: int, charge_id: str, source: str,
                stars: int = 0, min_level: int | None = None,
                days: int = PERIOD_DAYS) -> bool:
    """
    Начислить оплаченный период. True — начислили, False — это повтор.

    Возвращаемое значение различает первое начисление и повтор не для красоты:
    подписчик, получивший два «спасибо за оплату» на один платёж, идёт
    проверять, не списали ли с него дважды.

    Коммит НЕ делается здесь: вызывающий может захотеть записать что-то ещё в
    той же транзакции, а платёж и его следствие обязаны попасть в базу вместе.
    """
    known = (await session.execute(
        select(Payment).where(Payment.charge_id == charge_id))).scalar_one_or_none()
    if known is not None:
        log.info(f"Payment {charge_id} already applied to {user_id}, ignoring repeat")
        return False

    sub = (await session.execute(
        select(Subscriber).where(Subscriber.user_id == user_id))).scalar_one_or_none()
    if sub is None:
        # Заплатить может тот, кого мы ещё не знаем: оплата и есть подписка.
        # Требовать предварительной регистрации значило бы терять деньги на
        # ровном месте — человек заплатил, а доступа нет.
        sub = Subscriber(user_id=user_id, created_at=time.time())
        session.add(sub)

    now = time.time()
    # Отсчёт от КОНЦА действующей подписки, если она ещё действует, и от
    # сегодня, если уже истекла. Второе важно не меньше первого: вернувшийся
    # через полгода иначе получил бы подписку, истёкшую пять месяцев назад.
    start = max(sub.paid_until or 0.0, now)
    sub.paid_until = start + days * DAY

    if min_level is not None:
        sub.min_level = min_level

    # Взводим уведомление заново: одноразовость должна быть одноразовой В
    # ПРЕДЕЛАХ периода. Иначе о следующем истечении мы промолчим — и тем
    # больнее, что подписчик уже привык получать новости.
    sub.expiry_notified = False

    session.add(Payment(user_id=user_id, charge_id=charge_id, source=source,
                        stars=stars, days=days, paid_at=now))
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
        rows = (await session.execute(select(Subscriber).where(
            Subscriber.expiry_notified.is_(False),
            Subscriber.blocked.is_(False),
            Subscriber.paid_until > 0,
            Subscriber.paid_until < now,
        ))).scalars().all()

        for sub in rows:
            try:
                await bot.send_message(
                    chat_id=sub.user_id,
                    text="Подписка закончилась — новости больше не приходят.\n\n"
                         "Продлить: /subscribe\nВопросы по оплате: /paysupport")
            except Exception as e:
                # Не дошло — флаг не ставим, попробуем в следующий раз. Молча
                # пометить значит навсегда лишить человека объяснения.
                log.warning(f"Failed to tell {sub.user_id} about expiry: "
                            f"{type(e).__name__}: {e}")
                continue
            sub.expiry_notified = True
            told += 1

        if told:
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                log.error(f"Told {told} about expiry but failed to record it: "
                          f"{type(e).__name__}: {e}")
    return told
