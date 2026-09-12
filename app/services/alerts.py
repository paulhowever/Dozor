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
    clip_title, get_source_emoji, importance_emoji, importance_label)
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
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Важно", callback_data=f"fb:1:{news_id}"),
            InlineKeyboardButton(text="❌ Не важно", callback_data=f"fb:0:{news_id}"),
        ]])

    def render(self, source: str, title: str, url: str, published: float | None = None) -> str:
        """
        Текст алерта. Вынесен из отправки, чтобы его можно было проверить
        тестом, не поднимая бота.

        Ссылкой служит сам заголовок: отдельная строка «Читать полностью» ничего
        не добавляла — кликать всё равно было некуда больше.
        """
        level, _ = importance.score(title)
        header = f"{importance_emoji(level)} <b>{importance_label(level)}</b>"

        clean_title = clip_title(title, self.TITLE_LIMIT)
        clean_title = clean_title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        footer = f"{get_source_emoji(source)} {source}"
        if published:
            # Время публикации, а не получения: бот живёт на маке, который
            # засыпает, и разрыв между этими двумя моментами доходит до
            # получаса. Читателю важно, когда случилось, а не когда мы узнали.
            local = datetime.fromtimestamp(published, tz=timezone.utc).astimezone(
                pytz.timezone(settings.TZ))
            footer += f" · {local:%H:%M}"

        return f"{header}\n\n<a href='{url}'>{clean_title}</a>\n\n{footer}"

    async def send_alert(self, source: str, title: str, url: str, news_id: int = None,
                         published: float | None = None) -> bool:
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
                disable_web_page_preview=False
            )
            self.log.info(f"Alert sent: {title[:50]}...")
            return True
        except Exception as e:
            self.log.error(f"Failed to send alert: {type(e).__name__}: {e}")
            return False

    async def clear_debt(self, news_id: int):
        """Снять долг по алерту. Только после подтверждённой отправки."""
        async with async_session() as session:
            await session.execute(
                update(NewsItem).where(NewsItem.id == news_id).values(alert_pending=False))
            await session.commit()

    # Новость, обнаруженную только что, мог прямо сейчас отправлять цикл
    # парсера: он коммитит пачку и лишь потом рассылает. Без этой отсрочки
    # повтор успел бы схватить ту же строку и выслать алерт дважды.
    RETRY_GRACE_SECONDS = 120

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

        async with async_session() as session:
            result = await session.execute(
                select(NewsItem).where(
                    NewsItem.alert_pending == True,  # noqa: E712 — SQL, не Python
                    NewsItem.dt_detect_utc <= now - self.RETRY_GRACE_SECONDS,
                    NewsItem.dt_detect_utc >= now - window,
                ).order_by(NewsItem.dt_detect_utc)
            )
            due = list(result.scalars())

            expired = await session.execute(
                update(NewsItem)
                .where(NewsItem.alert_pending == True,  # noqa: E712
                       NewsItem.dt_detect_utc < now - window)
                .values(alert_pending=False)
            )
            await session.commit()
            abandoned = expired.rowcount or 0

        if abandoned:
            self.log.error(
                f"{abandoned} alert(s) were never delivered and are now past the "
                f"{settings.ALERT_RETRY_WINDOW_MINUTES}-minute retry window; giving up on them")

        resent = 0
        for item in due:
            if await self.send_alert(item.source, item.title, item.url,
                                     news_id=item.id, published=item.dt_pub_utc):
                await self.clear_debt(item.id)
                resent += 1
            else:
                # Следующий заход попробует снова — долг не снят.
                break

        if resent:
            self.log.info(f"Re-sent {resent} alert(s) that had failed earlier")
        return resent, abandoned


# Singleton instance
alert_service = AlertService()
