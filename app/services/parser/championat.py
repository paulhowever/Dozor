import asyncio
import feedparser
import httpx
from datetime import datetime, timezone
from app.services.parser.base import BaseParser


class ChampionatParser(BaseParser):
    """
    Championat RSS parser.

    The feed is fetched with httpx and only parsed by feedparser: letting
    feedparser do its own HTTP means urllib without a User-Agent and without
    certifi, which fails on hosts behind a TLS-inspecting proxy. Parsing a
    string is pure CPU, so it goes to a thread only to keep the loop free.
    """
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }

    # Football-only feed: the site-wide /rss/news/ mixes in hockey, boxing and
    # even cinema, which only feeds false positives into the relevance filter.
    RSS_URLS = [
        "https://www.championat.com/rss/news/football/",
    ]

    async def poll(self):
        items = []
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for rss_url in self.RSS_URLS:
                try:
                    response = await client.get(rss_url, headers=self.HEADERS)
                    response.raise_for_status()

                    feed = await asyncio.to_thread(feedparser.parse, response.text)
                    if feed.bozo and not feed.entries:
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

        return self._dedupe(items)
