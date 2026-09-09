"""
Base Parser - Abstract class for news parsers.
Uses RelevanceService for Zenit filtering.
"""
import logging
import time
from abc import ABC, abstractmethod
from typing import List, Tuple
from datetime import datetime, timezone, timedelta
from sqlalchemy import select
from app.core.database import async_session, NewsItem
from app.core.config import settings
from app.core.utils import normalize_url
from app.services import relevance
from app.services.alerts import alert_service

# Track bot startup time to filter old news
BOT_STARTUP_TIME = time.time()

class BaseParser(ABC):
    MAX_NEWS_AGE_HOURS = 24

    def __init__(self):
        self.log = logging.getLogger(self.__class__.__name__)

    def is_zenit_relevant(self, title: str) -> bool:
        """Delegate to RelevanceService"""
        return relevance.is_zenit_relevant(title)

    def is_news_too_old(self, dt: datetime) -> bool:
        """Check if news is too old (older than MAX_NEWS_AGE_HOURS)"""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.MAX_NEWS_AGE_HOURS)
        return dt < cutoff

    @abstractmethod
    async def poll(self) -> List[Tuple[str, str, datetime]]:
        """Returns list of (link, title, dt_utc)"""
        pass

    async def save_items(self, source: str, items: List[Tuple[str, str, datetime]]):
        if not items:
            return

        saved_count = 0
        skipped_irrelevant = 0
        skipped_duplicate = 0
        skipped_old = 0

        # Alerts are queued and sent only after a successful commit: sending first
        # would spam the channel again on the next poll if the commit failed.
        pending_alerts = []
        # Two raw links in one batch can normalize to the same URL (trailing slash,
        # tracking params). Without this set both would be added and the unique
        # constraint on url would abort the whole commit.
        seen_in_batch = set()

        async with async_session() as session:
            for link, title, dt in items:
                # Normalize URL to prevent duplicates from tracking params
                normalized_link = normalize_url(link)

                # Skip old news
                if self.is_news_too_old(dt):
                    skipped_old += 1
                    continue

                # Check Zenit relevance
                if not self.is_zenit_relevant(title):
                    skipped_irrelevant += 1
                    continue

                # Already queued earlier in this same batch
                if normalized_link in seen_in_batch:
                    skipped_duplicate += 1
                    continue

                # Check if exists in DB (using normalized URL)
                stmt = select(NewsItem).where(NewsItem.url == normalized_link)
                result = await session.execute(stmt)
                if result.scalar_one_or_none():
                    skipped_duplicate += 1
                    continue

                # Check if should alert
                should_alert = relevance.should_alert(title)

                # Create new item (save normalized URL)
                item = NewsItem(
                    url=normalized_link,
                    source=source,
                    title=title,
                    dt_pub_utc=dt.timestamp(),
                    is_strict=should_alert
                )
                session.add(item)
                seen_in_batch.add(normalized_link)
                saved_count += 1
                self.log.info(f"✅ New Zenit news: {title[:60]}...")

                if should_alert and settings.ENABLE_INSTANT_ALERTS:
                    pending_alerts.append((title, normalized_link))

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                self.log.error(f"Parser {source}: failed to save batch, no alerts sent: {e}")
                return

        for title, url in pending_alerts:
            await alert_service.send_alert(source, title, url)

        if saved_count > 0 or skipped_irrelevant > 0 or skipped_old > 0:
            self.log.info(f"Parser {source}: saved={saved_count}, old={skipped_old}, irrelevant={skipped_irrelevant}, duplicates={skipped_duplicate}")
