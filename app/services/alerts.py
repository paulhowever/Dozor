"""
Alert Service - Sends instant alerts for important Zenit news.
Uses RelevanceService for scoring logic.
"""
import logging
from app.core.config import settings
from app.core.loader import bot
from app.services import relevance

class AlertService:
    """Service for sending instant alerts for important news."""
    
    def __init__(self):
        self.log = logging.getLogger("AlertService")

    def calculate_importance(self, title: str) -> tuple[int, str]:
        """Delegate to RelevanceService"""
        return relevance.calculate_importance(title)

    def should_alert(self, title: str) -> bool:
        """Delegate to RelevanceService"""
        return relevance.should_alert(title)

    async def send_alert(self, source: str, title: str, url: str):
        """Send instant alert to channel"""
        score, emoji = self.calculate_importance(title)
        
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
                disable_web_page_preview=False
            )
            self.log.info(f"🔥 Alert sent: {title[:50]}...")
        except Exception as e:
            self.log.error(f"Failed to send alert: {e}")

# Singleton instance
alert_service = AlertService()
