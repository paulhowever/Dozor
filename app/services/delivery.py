"""
Рассылка персональной ленты подписчикам.

Подсистема РЯДОМ с конвейером, а не его переделка. Алерты и дайджест по-прежнему
уходят в один канал — адресат там один, цикл рассылки короткий, и инварианты
`alert_pending`, `in_digest`, `RETRY_GRACE_SECONDS` живут как жили. Сделать
существующий путь алертов многоадресным значило бы сломать все три: цикл
растянулся бы на минуты, джоба повтора начала бы досылать уже отправленное, а
снятие долга поштучно упёрлось бы в единственного писателя SQLite.

Здесь свои инварианты, и они свои по существу, а не по названию:

* строка доставки помечается отправленной ТОЛЬКО после успеха;
* попытка отмечается ДО отправки — иначе решение о повторе принимается по
  отсутствию записи об успехе;
* отказ одного адресата не останавливает рассылку остальным.
"""
import asyncio
import logging
import time

from aiogram.exceptions import TelegramForbiddenError
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session, Delivery, NewsItem, Subscriber
from app.core.loader import bot
from app.services import subscriptions
from app.services.alerts import AlertService

log = logging.getLogger("Delivery")

# Сколько новостей отдавать одному подписчику за прогон. Не для нагрузки —
# 150 сообщений в сутки её не создают, — а чтобы подписчик, вернувшийся после
# долгого отсутствия, не получил стену из полусотни сообщений подряд.
BATCH_PER_SUBSCRIBER = 10

# Пауза между отправками. Telegram отдаёт около 30 сообщений в секунду на всего
# бота, и упереться в лимит значит получить 429 с блокировкой ВСЕГО бота, а не
# одного чата: команды других подписчиков в это время тоже не обслужатся.
SEND_PAUSE = 0.05


async def deliver_pending() -> int:
    """
    Разослать то, что каждому подписчику полагается и ещё не ушло.

    Возвращает число доставленных сообщений.
    """
    if not settings.ENABLE_SUBSCRIPTIONS:
        return 0

    alerts = AlertService()
    delivered = 0

    async with async_session() as session:
        subs = (await session.execute(select(Subscriber))).scalars().all()
        now = time.time()

        for sub in subs:
            if not subscriptions.receives_now(sub, now):
                continue

            # Новости по тарифу, которых этому подписчику ещё не отправляли.
            # Пара «новость × подписчик» живёт в deliveries: у новости флага
            # «отправлено» быть не может, адресатов много.
            already = select(Delivery.news_id).where(Delivery.subscriber_id == sub.id)
            stmt = (select(NewsItem)
                    .where(*subscriptions.deliverable(sub, now))
                    .where(NewsItem.id.notin_(already))
                    .order_by(NewsItem.dt_detect_utc)
                    .limit(BATCH_PER_SUBSCRIBER))
            items = (await session.execute(stmt)).scalars().all()

            for item in items:
                if await _deliver_one(session, sub, item, alerts):
                    delivered += 1
                await asyncio.sleep(SEND_PAUSE)

    if delivered:
        log.info(f"Delivered {delivered} items to subscribers")
    return delivered


async def _deliver_one(session, sub, item, alerts) -> bool:
    """
    Отправить одну новость одному подписчику. Возвращает, дошло ли.

    Порядок шагов — и есть содержание функции: сначала отметить попытку, потом
    отправить, потом пометить успех. Любая другая перестановка уже приводила к
    аварии в этом проекте.
    """
    row = Delivery(news_id=item.id, subscriber_id=sub.id, state="sending")
    session.add(row)
    try:
        # Коммит до отправки: попытка обязана пережить падение процесса,
        # иначе следующий прогон не отличит «не отправляли» от «отправили и
        # не записали».
        await session.commit()
    except Exception as e:
        await session.rollback()
        log.error(f"Failed to claim delivery news={item.id} sub={sub.user_id}: "
                  f"{type(e).__name__}: {e}")
        return False

    try:
        await bot.send_message(
            chat_id=sub.user_id,
            text=alerts.render(item.source, item.title, item.url, item.dt_pub_utc),
            disable_web_page_preview=False,
        )
    except TelegramForbiddenError:
        # Заблокировал бота. Это НЕ неоплата: подписку не снимаем и денег не
        # возвращаем — перестаём слать и идём к следующему. Остановиться здесь
        # значило бы наказать всех остальных за одного ушедшего.
        sub.blocked = True
        row.state, row.error = "failed", "blocked"
        await session.commit()
        log.warning(f"Subscriber {sub.user_id} blocked the bot; marked undeliverable")
        return False
    except Exception as e:
        row.state, row.error = "failed", f"{type(e).__name__}: {e}"[:200]
        await session.commit()
        log.error(f"Failed to deliver news={item.id} to {sub.user_id}: "
                  f"{type(e).__name__}: {e}")
        return False

    row.state, row.sent_at = "sent", time.time()
    try:
        await session.commit()
    except Exception as e:
        # Сообщение уже у подписчика, а пометка не записалась. Признаём вслух:
        # следующий прогон увидит строку в состоянии sending и не тронет её,
        # так что дубля не будет — но и подтверждения успеха в базе нет.
        await session.rollback()
        log.error(f"Delivered news={item.id} to {sub.user_id} but failed to record it: "
                  f"{type(e).__name__}: {e}")
        return False
    return True
