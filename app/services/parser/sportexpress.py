import asyncio
import feedparser
import httpx
from datetime import datetime, timezone
from app.services.parser.base import BaseParser


class SportExpressParser(BaseParser):
    """
    Sport-Express parser.

    Scraping the site is not possible any more: every public page answers 403,
    including through curl_cffi with a spoofed TLS fingerprint. The materials
    feed below is served without that protection, needs no browser
    impersonation, and — unlike the scraped listing — carries real publication
    dates.

    The feed is site-wide (football, hockey, tennis, cybersport...), so entries
    are filtered by section in the URL, the same way the old scraper did.
    """
    FEED_URL = "https://www.sport-express.ru/services/materials/news/se/"

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }

    SECTION = "/football/"

    # The feed holds ~470 entries (~260 of them football) and is ordered newest
    # first. Every item costs a DB lookup in save_items, so only the recent head
    # is processed — it still covers several hours per poll.
    MAX_ENTRIES = 60

    async def poll(self):
        items = []
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                response = await client.get(self.FEED_URL, headers=self.HEADERS)
                response.raise_for_status()

            feed = await asyncio.to_thread(feedparser.parse, response.text)
            if not feed.entries:
                self.log.warning(f"No entries in SportExpress feed: {feed.bozo_exception}")
                return []

            for e in feed.entries:
                link = e.get("link")
                title = e.get("title", "").strip()
                if not link or not title:
                    continue
                if self.SECTION not in link:
                    continue

                dtp = e.get("published_parsed") or e.get("updated_parsed")
                dt = datetime(*dtp[:6], tzinfo=timezone.utc) if dtp else datetime.now(timezone.utc)

                items.append((link, title, dt))
                if len(items) >= self.MAX_ENTRIES:
                    break

        except Exception as e:
            self.log.error(f"Error polling SportExpress: {e}")

        return self._dedupe(items)
