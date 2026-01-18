"""
Digest Service - Generates and sends periodic news digests.
Uses RelevanceService for relevance checks and scoring.
"""
import logging
import time
from datetime import datetime
from sqlalchemy import select
from app.core.database import async_session, NewsItem, DigestHistory
from app.core.config import settings
from app.core.loader import bot
from app.services import relevance

class DigestService:
    def __init__(self):
        self.log = logging.getLogger("DigestService")

    def is_zenit_relevant(self, title: str) -> bool:
        """Delegate to RelevanceService"""
        return relevance.is_zenit_relevant(title)

    def calculate_importance(self, title: str) -> tuple[int, str]:
        """Delegate to RelevanceService"""
        return relevance.calculate_importance(title)

    async def cleanup_irrelevant_news(self):
        """Remove all non-Zenit news from database"""
        async with async_session() as session:
            result = await session.execute(select(NewsItem))
            all_items = result.scalars().all()
            
            deleted = 0
            for item in all_items:
                if not self.is_zenit_relevant(item.title):
                    await session.delete(item)
                    deleted += 1
            
            await session.commit()
            self.log.info(f"Cleanup complete: deleted {deleted} irrelevant items")
            return deleted

    def is_night_mode(self) -> bool:
        """Check if current time is in night mode (01:00-08:00 MSK)"""
        import pytz
        tz = pytz.timezone(settings.TZ)
        now = datetime.now(tz)
        return 1 <= now.hour < 8

    async def generate_digest(self, force: bool = False):
        """Generate and send digest."""
        if self.is_night_mode() and not force:
            self.log.info("Night mode (01:00-08:00) - skipping digest.")
            return

        self.log.info("Generating digest...")
        async with async_session() as session:
            cutoff = time.time() - (60 * 60 * 12)  # 12 hours
            
            stmt = select(NewsItem).where(
                NewsItem.in_digest == False,
                NewsItem.dt_detect_utc > cutoff
            ).order_by(NewsItem.dt_pub_utc)
            
            result = await session.execute(stmt)
            all_items = result.scalars().all()

            # Filter only Zenit-relevant news
            items = [item for item in all_items if self.is_zenit_relevant(item.title)]
            
            # Mark non-relevant as already in digest
            for item in all_items:
                if not self.is_zenit_relevant(item.title):
                    item.in_digest = True
            await session.commit()

            if not items:
                self.log.info("No Zenit-relevant items for digest.")
                return

            # Sort by importance
            scored_items = []
            for item in items:
                score, prefix = self.calculate_importance(item.title)
                scored_items.append((item, score, prefix))
            
            scored_items.sort(key=lambda x: -x[1])
            
            # Apply limit - if too many items, mark excess as sent
            max_items = settings.MAX_DIGEST_ITEMS
            if len(scored_items) > max_items:
                self.log.warning(f"Too many items ({len(scored_items)}), limiting to {max_items}")
                excess_items = scored_items[max_items:]
                scored_items = scored_items[:max_items]
                
                # Mark excess items as already in digest
                for item, _, _ in excess_items:
                    item.in_digest = True
                await session.commit()
                self.log.info(f"Marked {len(excess_items)} excess items as sent")

            # Group by source
            groups = {}
            for item, score, prefix in scored_items:
                groups.setdefault(item.source, []).append((item, score, prefix))

            # Format message
            lines = []
            start_time = datetime.fromtimestamp(items[0].dt_pub_utc).strftime("%H:%M")
            end_time = datetime.fromtimestamp(items[-1].dt_pub_utc).strftime("%H:%M")
            
            lines.append(f"📰 <b>Дайджест новостей о Зените</b> ({start_time} — {end_time})")
            lines.append("")

            important_count = sum(1 for _, score, _ in scored_items if score >= 2)
            if important_count > 0:
                lines.append(f"🔔 <i>Важных новостей: {important_count}</i>")
                lines.append("")

            emoji_map = {"X": "🐦", "Championat": "🏆", "SportExpress": "📰", "Sportsdaily": "📋", "Sovsport": "⚽"}

            for source in sorted(groups.keys()):
                source_items = groups[source]
                emoji = emoji_map.get(source, "🔹")
                lines.append(f"{emoji} <b>{source}</b>")
                
                for item, score, prefix in source_items:
                    clean_title = item.title.replace("<", "&lt;").replace(">", "&gt;")
                    if len(clean_title) > 100:
                        clean_title = clean_title[:97] + "..."
                    
                    lines.append(f"{prefix} <a href='{item.url}'>{clean_title}</a>")
                
                lines.append("")

            lines.append(f"📊 Всего: {len(items)} новостей")
            lines.append(f"#Digest #Zenit")

            text = "\n".join(lines)

            try:
                await bot.send_message(
                    chat_id=settings.TELEGRAM_CHANNEL, 
                    text=text, 
                    disable_web_page_preview=True
                )
                
                for item in items:
                    item.in_digest = True
                
                history = DigestHistory(items_count=len(items))
                session.add(history)
                await session.commit()
                
                self.log.info(f"Digest sent with {len(items)} Zenit items.")
            except Exception as e:
                self.log.error(f"Failed to send digest: {e}")
