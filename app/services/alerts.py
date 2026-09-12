"""
Alert Service - Sends instant alerts for important Zenit news.
Uses RelevanceService for scoring logic.
"""
import logging
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from app.core.config import settings
from app.core.loader import bot
from app.services import importance

class AlertService:
    """Service for sending instant alerts for important news."""
    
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

    async def send_alert(self, source: str, title: str, url: str, news_id: int = None):
        """Send instant alert to channel"""
        score, _ = importance.score(title)
        
        if score == 4:
            header = "🔥 <b>СРОЧНО!</b>"
        else:
            header = "🔥 <b>Важная новость</b>"

        clean_title = title.replace("<", "&lt;").replace(">", "&gt;")
        if len(clean_title) > 200:
            clean_title = clean_title[:197] + "..."

        text = (
            f"{header}\n\n"
            f"{clean_title}\n\n"
            f"🔗 <a href='{url}'>Читать полностью</a>\n"
            f"📰 Источник: {source}"
        )

        try:
            await bot.send_message(
                chat_id=settings.TELEGRAM_CHANNEL,
                text=text,
                reply_markup=self.feedback_keyboard(news_id) if news_id else None,
                disable_web_page_preview=False
            )
            self.log.info(f"🔥 Alert sent: {title[:50]}...")
        except Exception as e:
            self.log.error(f"Failed to send alert: {type(e).__name__}: {e}")

# Singleton instance
alert_service = AlertService()
