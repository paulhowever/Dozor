"""
Мгновенные алерты — важные новости уходят в канал, не дожидаясь дайджеста.
Логику оценки держит importance, здесь только подача и учёт доставки.
"""

import logging
import time
from datetime import datetime, timezone

import pytz
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select, update

from app.core.config import settings
from app.core.constants import (
    clip_title,
    escape_attr,
    escape_html,
    get_source_emoji,
    importance_emoji,
    importance_label,
)
from app.core.database import NewsItem, async_session
from app.core.loader import bot
from app.services import importance


class AlertService:
    """Service for sending instant alerts for important news."""

    # Столько символов заголовка показываем в алерте. Остальное — по ссылке.
    TITLE_LIMIT = 200

    def __init__(self):
        self.log = logging.getLogger("AlertService")

    @staticmethod
    def feedback_keyboard(news_id: int) -> InlineKeyboardMarkup:
        """
        Кнопки «важно / не важно» под алертом.

        Канал закрытый — в нём бот, владелец и администратор, — поэтому
        клавиатура идёт прямо в канал. Нажатие всё равно проверяется по
        ADMIN_IDS: клавиатура путешествует вместе с сообщением, и доверять ей
        самой нельзя.
        """
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Важно", callback_data=f"fb:1:{news_id}"),
                    InlineKeyboardButton(text="❌ Не важно", callback_data=f"fb:0:{news_id}"),
                ]
            ]
        )

    def render(
        self, source: str, title: str, url: str, published: float | None = None, author: str = ""
    ) -> str:
        """
        Текст алерта. Вынесен из отправки, чтобы его можно было проверить
        тестом, не поднимая бота.

        Ссылкой служит сам заголовок: отдельная строка «Читать полностью» ничего
        не добавляла — кликать всё равно было некуда больше.
        """
        level, _ = importance.score(title)
        label = importance_label(level)
        # Пустая подпись бывает на нулевом уровне. Он недостижим при постановке
        # в очередь, но достижим при досылке: render считает уровень заново, а
        # словари за этот час могли поменяться. «<b></b>» в канале не нужен.
        header = f"{importance_emoji(level)} <b>{label}</b>" if label else importance_emoji(level)

        clean_title = escape_html(clip_title(title, self.TITLE_LIMIT)).strip()
        if not clean_title:
            clean_title = "(без заголовка)"

        footer = f"{get_source_emoji(source)} {source}"
        if author:
            # Указание автора — обязательное условие ст. 1274 ГК при цитировании
            # и лицензии CC BY у Sovsport. Печатаем только когда он есть:
            # «Автор: » без имени — мусор, а не соблюдение условия.
            footer += f" · {escape_html(author)}"
        if published:
            # Время публикации, а не получения: бот живёт на маке, который
            # засыпает, и разрыв между этими двумя моментами доходит до
            # получаса. Читателю важно, когда случилось, а не когда мы узнали.
            local = datetime.fromtimestamp(published, tz=timezone.utc).astimezone(
                pytz.timezone(settings.TZ)
            )
            footer += f" · {local:%H:%M}"

        return f"{header}\n\n<a href='{escape_attr(url)}'>{clean_title}</a>\n\n{footer}"

    async def send_alert(
        self, source: str, title: str, url: str, news_id: int = None, published: float | None = None
    ) -> bool:
        """
        Отправить мгновенный алерт в канал. Возвращает, удалась ли отправка.

        Возвращает, а не бросает: у вызывающего в этот момент уже закоммичена
        пачка новостей, и валить её из-за одного сообщения нельзя. Но и молча
        проглатывать нельзя — до этого сбой писался в лог и на том заканчивался,
        новость оставалась в базе помеченной важной и не отправленной навсегда.
        Ответ нужен, чтобы снять или оставить долг.
        """
        try:
            await bot.send_message(
                chat_id=settings.TELEGRAM_CHANNEL,
                text=self.render(source, title, url, published),
                reply_markup=self.feedback_keyboard(news_id) if news_id else None,
                disable_web_page_preview=False,
            )
            self.log.info(f"Alert sent: {title[:50]}...")
            return True
        except Exception as e:
            self.log.error(f"Failed to send alert: {type(e).__name__}: {e}", exc_info=True)
            return False

    async def clear_debt(self, news_id: int) -> bool:
        """
        Снять долг по алерту. Только после подтверждённой отправки.

        Возвращает исход, а не бросает: исключение отсюда вылетело бы из джобы
        повтора и оборвало бы остаток очереди, а долг всё равно остался бы —
        и следующий заход прислал бы дубль молча, без объяснения.
        """
        try:
            async with async_session() as session:
                await session.execute(
                    update(NewsItem).where(NewsItem.id == news_id).values(alert_pending=False)
                )
                await session.commit()
            return True
        except Exception as e:
            self.log.error(
                f"Alert for news {news_id} was delivered but the debt could not be "
                f"cleared ({type(e).__name__}: {e}); a duplicate is possible on retry"
            )
            return False

    # Страховка от гонки с циклом парсера: он коммитит пачку и лишь потом
    # рассылает, снимая долг после каждой отправки. Между успешным
    # send_message и снятием долга есть короткое окно, и строка, попавшая в
    # него, не должна достаться повтору. Двух минут хватает с запасом: окно
    # измеряется миллисекундами, а интервал опроса источников — 60 секунд.
    #
    # Основная защита — всё-таки поштучное снятие долга в парсере. Отсрочка
    # одна, без него, была бы угадыванием длительности чужого цикла.
    RETRY_GRACE_SECONDS = 120

    # Сколько долгов забирать за один заход. После часового простоя Telegram
    # все накопленные улетели бы залпом и почти наверняка поймали бы 429 на
    # середине. Остаток подождёт пять минут — он всё равно в пределах окна.
    RETRY_BATCH = 10

    async def retry_pending(self) -> tuple[int, int]:
        """
        Дослать сорвавшиеся алерты. Возвращает (отправлено, списано).

        Просроченные не отправляются: новость часовой давности, прилетевшая под
        значком «СРОЧНО», врёт сильнее, чем её отсутствие. Долг по ней
        снимается, но с записью в лог — молчаливая потеря и была исходной
        болезнью.
        """
        now = time.time()
        window = settings.ALERT_RETRY_WINDOW_MINUTES * 60

        if not settings.ENABLE_INSTANT_ALERTS:
            # Рубильник выключен — слать нечего, и копить долг незачем: иначе
            # он либо просрочится с пугающей записью в лог, либо дождётся
            # включения и вывалится в канал залпом.
            async with async_session() as session:
                dropped = await session.execute(
                    update(NewsItem)
                    .where(NewsItem.alert_pending == True)  # noqa: E712
                    .values(alert_pending=False)
                )
                await session.commit()
            if dropped.rowcount:
                self.log.info(f"Instant alerts are off: dropped {dropped.rowcount} pending debt(s)")
            return 0, dropped.rowcount or 0

        async with async_session() as session:
            result = await session.execute(
                select(NewsItem)
                .where(
                    NewsItem.alert_pending == True,  # noqa: E712 — SQL, не Python
                    NewsItem.dt_detect_utc <= now - self.RETRY_GRACE_SECONDS,
                    NewsItem.dt_detect_utc >= now - window,
                )
                .order_by(NewsItem.dt_detect_utc)
                .limit(self.RETRY_BATCH)
            )
            due = list(result.scalars())

            doomed = list(
                (
                    await session.execute(
                        select(NewsItem).where(
                            NewsItem.alert_pending == True,  # noqa: E712
                            NewsItem.dt_detect_utc < now - window,
                        )
                    )
                ).scalars()
            )
            expired = await session.execute(
                update(NewsItem)
                .where(
                    NewsItem.alert_pending == True,  # noqa: E712
                    NewsItem.dt_detect_utc < now - window,
                )
                .values(alert_pending=False)
            )
            await session.commit()
            abandoned = expired.rowcount or 0

        if abandoned:
            # Поимённо: «потеряли три штуки» не даёт ни проверить, ни доложить
            # вручную. Безымянная потеря немногим лучше молчаливой.
            listed = ", ".join(f"#{i.id} {i.url}" for i in doomed[:10])
            more = f" and {len(doomed) - 10} more" if len(doomed) > 10 else ""
            self.log.error(
                f"{abandoned} alert(s) were never delivered and are now past the "
                f"{settings.ALERT_RETRY_WINDOW_MINUTES}-minute retry window; "
                f"giving up on them: {listed}{more}"
            )

        resent = 0
        for item in due:
            if await self.send_alert(
                item.source, item.title, item.url, news_id=item.id, published=item.dt_pub_utc
            ):
                await self.clear_debt(item.id)
                resent += 1
            else:  # noqa: RET508
                # Следующий заход попробует снова — долг не снят.
                break

        if resent:
            self.log.info(f"Re-sent {resent} alert(s) that had failed earlier")
        return resent, abandoned


# Singleton instance
alert_service = AlertService()
