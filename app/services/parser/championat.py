import asyncio
import feedparser
from datetime import datetime, timezone
from app.services.parser.base import BaseParser


class ChampionatParser(BaseParser):
    """
    Championat RSS parser.
    Uses multiple RSS feeds for better coverage.
    feedparser.parse() is sync and does HTTP inside — run in thread to avoid blocking event loop.
    """
    RSS_URLS = [
        "https://www.championat.com/rss/football",
    ]

    async def poll(self):
        items = []
        for rss_url in self.RSS_URLS:
            try:
                feed = await asyncio.to_thread(feedparser.parse, rss_url)
                if feed.bozo:
                    self.log.warning(f"Feed parse error for {rss_url}: {feed.bozo_exception}")
                    continue

                for e in feed.entries[:30]:
                    link = e.get("link")
                    title = e.get("title", "").strip()
                    if not link or not title:
                        continue

                    dtp = e.get("published_parsed") or e.get("updated_parsed")
                    if dtp:
                        dt = datetime(*dtp[:6], tzinfo=timezone.utc)
                    else:
                        dt = datetime.now(timezone.utc)

                    items.append((link, title, dt))

            except Exception as e:
                self.log.error(f"Error polling Championat ({rss_url}): {e}")

        # Deduplicate by URL
        seen = set()
        unique_items = []
        for item in items:
            if item[0] not in seen:
                seen.add(item[0])
                unique_items.append(item)

        return unique_items
