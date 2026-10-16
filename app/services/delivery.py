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
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import Delivery, NewsItem, Subscriber, async_session
from app.core.loader import bot
from app.services import dedup, subscriptions
from app.services.alerts import AlertService

log = logging.getLogger("Delivery")

# Сколько новостей отдавать одному подписчику за прогон. Не для нагрузки —
# 150 сообщений в сутки её не создают, — а чтобы подписчик, вернувшийся после
# долгого отсутствия, не получил стену из полусотни сообщений подряд.
BATCH_PER_SUBSCRIBER = 10

# Префикс кнопки. Отдельный от «fb:» в канале намеренно: там кнопки оценки для
# владельца, здесь — рабочий инструмент подписчика, и путать их права нельзя.
POST_PREFIX = "post:"

# Пауза между отправками. Telegram отдаёт около 30 сообщений в секунду на всего
# бота, и упереться в лимит значит получить 429 с блокировкой ВСЕГО бота, а не
# одного чата: команды других подписчиков в это время тоже не обслужатся.
SEND_PAUSE = 0.05

# Состояние строки доставки для подавленного дубля. Отдельное от "failed":
# провал — это то, что надо повторить, а дубль повторять нечего. Слить их в
# одно значение значило бы либо вечно перепроверять дубли, либо списывать
# сетевые сбои как дубли.
DUPLICATE = "duplicate"


async def deliver_pending() -> int:
    """
    Разослать то, что каждому подписчику полагается и ещё не ушло.

    Два раздельных этапа, и это не стилистика.

    Сначала ЧИТАЮЩАЯ сессия собирает работу и закрывается. Потом каждая
    отправка идёт в своей короткой сессии. Так получается сразу три вещи:

    * сбой у одного адресата не отравляет чужие объекты. Откат обесценивает
      ВСЕ загруженные в сессию строки независимо от expire_on_commit, и
      следующее же обращение к ним уходит в ленивый догруз, который в
      async-контексте падает с MissingGreenlet. Одна заблокированная база
      унесла бы весь прогон;
    * читающая транзакция не держится открытой через `bot.send_message`
      (таймаут aiogram — шестьдесят секунд). В WAL это не блокирует писателей,
      но мешает чекпойнту, и при зависшей отправке журнал растёт;
    * работа снимается срезом. Что успело измениться за время рассылки,
      поедет следующим прогоном через две минуты.

    Возвращает число доставленных сообщений.
    """
    if not settings.ENABLE_SUBSCRIPTIONS:
        return 0

    alerts = AlertService()
    work, duplicates = await _collect(time.time())
    delivered = 0
    sent_now = set()

    for sub_id, user_id, item in work:
        try:
            if await _deliver_one(sub_id, user_id, item, alerts):
                delivered += 1
                sent_now.add(item["id"])
        except Exception as e:
            # Последняя линия: что бы ни случилось с одним адресатом,
            # остальные обязаны получить своё.
            log.error(
                f"Delivery of news={item['id']} to {user_id} raised: {type(e).__name__}: {e}",
                exc_info=True,
            )
        await asyncio.sleep(SEND_PAUSE)

    # Подавление списывается ПОСЛЕ отправки и только за тем близнецом, который
    # у подписчика действительно есть. Раньше оно коммитилось до цикла, и если
    # близнец потом не доходил и списывался по числу попыток, у подписчика не
    # оставалось НИЧЕГО — при том что вполне доставляемая копия из другого
    # источника была. Тот же класс, что инвариант «ничего не помечать
    # отправленным, пока отправка не удалась», только для подавления.
    confirmed = [d for d in duplicates if d[3] or d[2] in sent_now]
    if confirmed:
        await _record_duplicates(confirmed)
    deferred = len(duplicates) - len(confirmed)
    if deferred:
        log.info(
            f"{deferred} duplicate(s) left pending: their twin has not reached the subscriber yet"
        )

    if delivered:
        log.info(f"Delivered {delivered} items to subscribers")
    return delivered


async def _collect(now: float):
    """
    Собрать работу и подавленные дубли.

    Возвращает (work, duplicates): work — список (id подписчика, его chat_id,
    данные новости), duplicates — список (id подписчика, id новости, id той
    новости, дублем которой она признана).

    Новости отдаются простыми словарями, а не ORM-объектами: после закрытия
    сессии у объекта нельзя трогать ничего, что не было загружено, и словарь
    делает это ограничение явным вместо того, чтобы полагаться на удачу.

    Сессия здесь по-прежнему ТОЛЬКО читающая. Подавленные дубли не пишутся на
    месте, а возвращаются наружу: запись из этой сессии означала бы держать
    пишущую транзакцию весь обход подписчиков, а писатель у SQLite один, и
    коммит парсера ждал бы её.
    """
    work, duplicates = [], []
    async with async_session() as session:
        # Веса IDF считаются один раз на прогон и общие для всех подписчиков:
        # «редко ли встречается это слово» — свойство потока новостей, а не
        # адресата.
        idf = dedup.build_idf(await dedup.recent_titles(session))
        cutoff = dedup.rare_cutoff(idf)
        # Ровно тот же порог истории, что у канала. Пока документов мало,
        # редким выглядит каждое слово, и похожими окажутся любые две новости —
        # первый день подписки схлопнулся бы почти целиком.
        collapsing = idf.documents >= dedup.MIN_IDF_DOCS

        subs = (await session.execute(select(Subscriber))).scalars().all()
        for sub in subs:
            if not subscriptions.receives_now(sub, now):
                continue

            # Исключаем доставленное, списанное по числу попыток и подавленные
            # дубли. Раньше здесь стояло «есть любая строка доставки», и упавшая
            # отправка исключала новость навсегда: один моргнувший запрос —
            # и для платящего подписчика её больше не существовало, а в логе
            # оставалась одна строка, которую никто не читает.
            done = select(Delivery.news_id).where(
                Delivery.subscriber_id == sub.id,
                or_(
                    Delivery.state == "sent",
                    Delivery.state == DUPLICATE,
                    Delivery.attempts >= settings.DELIVERY_MAX_ATTEMPTS,
                ),
            )
            stmt = (
                select(NewsItem)
                .where(*subscriptions.deliverable(sub, now))
                .where(NewsItem.id.notin_(done))
                .order_by(NewsItem.dt_detect_utc)
                .limit(BATCH_PER_SUBSCRIBER)
            )
            candidates = (await session.execute(stmt)).scalars().all()

            seen = await _already_seen(session, sub.id, now) if collapsing else []
            for item in candidates:
                if collapsing:
                    bag = dedup.tokens(item.title)
                    twin = next(
                        (
                            t
                            for t in seen
                            if dedup.similarity(bag, t[0], idf, cutoff) >= dedup.DEFAULT_THRESHOLD
                        ),
                        None,
                    )
                    if twin is not None:
                        # Поимённо, как просроченный долг по алерту: это
                        # единственный след того, почему подписчик новости не
                        # увидел, и на его вопрос отвечать придётся по нему.
                        log.info(
                            f"Duplicate for {sub.user_id}: news={item.id} repeats news={twin[1]}"
                        )
                        duplicates.append((sub.id, item.id, twin[1], twin[2]))
                        continue
                    # Сравниваем и внутри пачки тоже: шесть копий события могут
                    # приехать одним прогоном. Близнец из пачки помечается как
                    # ЕЩЁ НЕ отправленный: списывать копию за него рано.
                    seen.append((bag, item.id, False))
                work.append(
                    (
                        sub.id,
                        sub.user_id,
                        {
                            "id": item.id,
                            "source": item.source,
                            "title": item.title,
                            "url": item.url,
                            "dt_pub_utc": item.dt_pub_utc,
                        },
                    )
                )
    return work, duplicates


async def _already_seen(session, sub_id: int, now: float):
    """
    Что подписчик уже ВИДЕЛ: (мешок лемм, id новости) за окно доставки.

    Только состояние "sent", и это осознанно. Сравнивать с подавленными
    дублями значило бы позволить цепочке расползаться: B похоже на A, C похоже
    на B, но не на A — и C пропало бы, хотя событие другое. Опорой служит
    только то, что человек действительно получил.

    Окно то же, что у права на доставку: позже него новость всё равно не
    отправят, и держать её здесь незачем.
    """
    stmt = (
        select(NewsItem.id, NewsItem.title)
        .join(Delivery, Delivery.news_id == NewsItem.id)
        .where(
            Delivery.subscriber_id == sub_id,
            Delivery.state == "sent",
            NewsItem.dt_detect_utc > now - settings.DELIVERY_WINDOW_HOURS * 3600,
        )
    )
    rows = (await session.execute(stmt)).all()
    # True — «подписчик это уже видел»: за таким близнецом копию можно
    # списывать сразу, доказательство доставки уже в базе.
    return [(dedup.tokens(title), news_id, True) for news_id, title in rows]


async def _record_duplicates(duplicates):
    """
    Записать подавленные дубли отдельной короткой сессией.

    Отдельной — потому что _collect читает, а смешивать в одной сессии обход
    всех подписчиков с записью значит держать единственного писателя SQLite
    занятым дольше, чем нужно.
    """
    async with async_session() as session:
        for sub_id, news_id, twin_id, _ in duplicates:
            # Строка по паре может УЖЕ существовать: сорвавшаяся отправка
            # оставляет "failed", и такая новость остаётся кандидатом — так и
            # задумано, её надо повторить. Но пара уникальна в базе, и вставка
            # второй строки упиралась в это ограничение. Коммит здесь один на
            # весь список, поэтому одна отравленная пара откатывала и здоровые:
            # запись дублей выключалась разом для ВСЕХ подписчиков, и каждый
            # прогон писал ошибку в лог.
            row = (
                await session.execute(
                    select(Delivery).where(
                        Delivery.news_id == news_id, Delivery.subscriber_id == sub_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = Delivery(news_id=news_id, subscriber_id=sub_id, attempts=0)
                session.add(row)
            row.state = DUPLICATE
            row.error = f"duplicate of news={twin_id}"
        await _commit_quietly(session, f"{len(duplicates)} duplicate(s)")


def post_keyboard(news_id: int) -> InlineKeyboardMarkup:
    """
    Кнопка «сделать пост» под новостью в личке.

    Это и есть продукт: админ платит не за то, чтобы читать новости, а за то,
    чтобы их публиковать. Лента без кнопки экономит ему чтение источников, но
    не работу — то есть ровно то, что бесплатные RSS-мосты дают даром.

    В callback_data только id: у Telegram на неё 64 байта, и заголовок туда не
    влезет даже обрезанный. Всё остальное берётся из базы при нажатии.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📝 Сделать пост", callback_data=f"{POST_PREFIX}{news_id}"
                ),
            ]
        ]
    )


async def _commit_quietly(session, what: str) -> bool:
    """
    Записать пометку, не роняя прогон.

    Пометки на путях ошибки («не дошло», «заблокировал») сами могут не
    записаться — чаще всего по той же причине, что и провалилась отправка.
    Голый commit здесь бросал бы исключение мимо обоих циклов, и подписчики
    после сбойного оставались бы без рассылки.

    Откат после разделения сессий — страховка, а не несущая часть: сессия у
    каждой отправки своя и всё равно закрывается по выходу из `async with`.
    Оставлен потому, что отравленная сессия — это то, на чём подсистема уже
    один раз сломалась: откат в общей сессии обесценивал ВСЕ загруженные
    объекты, и следующее обращение к ним уходило в ленивый догруз с
    MissingGreenlet.
    """
    try:
        await session.commit()
        return True
    except Exception as e:
        await session.rollback()
        log.error(f"Failed to record {what}: {type(e).__name__}: {e}")
        return False


async def _deliver_one(sub_id: int, user_id: int, item: dict, alerts) -> bool:
    """
    Отправить одну новость одному подписчику. Возвращает, дошло ли.

    Своя сессия на каждую отправку: откат при сбое не должен задевать соседей.

    Порядок шагов — и есть содержание функции: отметить попытку, отправить,
    пометить успех. Любая другая перестановка уже приводила к аварии в этом
    проекте.
    """
    async with async_session() as session:
        # Строка может уже существовать — это повторная попытка после неудачи.
        # Создавать вторую нельзя: пара уникальна в базе, и вставка упала бы.
        row = (
            await session.execute(
                select(Delivery).where(
                    Delivery.news_id == item["id"], Delivery.subscriber_id == sub_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = Delivery(news_id=item["id"], subscriber_id=sub_id)
            session.add(row)
        row.state = "sending"
        # default=0 у колонки срабатывает при ВСТАВКЕ, а не при создании
        # объекта: до флаша здесь None, и += упал бы на TypeError.
        row.attempts = (row.attempts or 0) + 1
        attempts = row.attempts

        # Коммит до отправки: попытка обязана пережить падение процесса, иначе
        # следующий прогон не отличит «не отправляли» от «отправили и не
        # записали».
        if not await _commit_quietly(session, f"claim news={item['id']} sub={user_id}"):
            return False

        try:
            await bot.send_message(
                chat_id=user_id,
                text=alerts.render(item["source"], item["title"], item["url"], item["dt_pub_utc"]),
                reply_markup=post_keyboard(item["id"]),
                disable_web_page_preview=False,
            )
        except TelegramForbiddenError:
            # Заблокировал бота. Это НЕ неоплата: подписку не снимаем и денег
            # не возвращаем — перестаём слать и идём к следующему.
            sub = await session.get(Subscriber, sub_id)
            if sub is not None:
                sub.blocked = True
            row.state, row.error = "failed", "blocked"
            await _commit_quietly(session, f"blocked news={item['id']} sub={user_id}")
            log.warning(f"Subscriber {user_id} blocked the bot; marked undeliverable")
            return False
        except Exception as e:
            row.state, row.error = "failed", f"{type(e).__name__}: {e}"[:200]
            await _commit_quietly(session, f"failure news={item['id']} sub={user_id}")
            if attempts >= settings.DELIVERY_MAX_ATTEMPTS:
                # Списываем поимённо, а не молча: то же решение, что у
                # просроченного долга по алерту. Строка в логе — единственный
                # след того, что подписчик этой новости не увидит.
                log.error(
                    f"Giving up on news={item['id']} for {user_id} after "
                    f"{attempts} attempts: {type(e).__name__}: {e}"
                )
            else:
                log.warning(
                    f"Failed to deliver news={item['id']} to {user_id} "
                    f"(attempt {attempts}): {type(e).__name__}: {e}"
                )
            return False

        row.state, row.sent_at = "sent", time.time()
        if not await _commit_quietly(session, f"success news={item['id']} sub={user_id}"):
            # Сообщение уже у подписчика, а пометка не записалась. Строка
            # осталась в sending с увеличенным счётчиком: следующий прогон
            # попробует ещё раз, и подписчик может увидеть дубль. Это осознанный
            # размен — дубль заметен и терпим, тихая потеря нет.
            log.error(f"Delivered news={item['id']} to {user_id} but failed to record it")
            return False
        return True
