"""
Мгновенные алерты — важные новости уходят в канал, не дожидаясь дайджеста.
Логику оценки держит importance, здесь только подача.
"""
import logging
from datetime import datetime, timezone

import pytz
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import settings
from app.core.constants import (
    clip_title, get_source_emoji, importance_emoji, importance_label)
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
                         published: float | None = None):
        """Отправить мгновенный алерт в канал."""
        try:
            await bot.send_message(
                chat_id=settings.TELEGRAM_CHANNEL,
                text=self.render(source, title, url, published),
                reply_markup=self.feedback_keyboard(news_id) if news_id else None,
                disable_web_page_preview=False
            )
            self.log.info(f"Alert sent: {title[:50]}...")
        except Exception as e:
            self.log.error(f"Failed to send alert: {type(e).__name__}: {e}")


# Singleton instance
alert_service = AlertService()
