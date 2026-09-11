import logging
"""
Common RSS parser.

Every RSS source differs only in the feed URL, an optional section filter and
how much of the feed is worth reading, so the fetching and parsing live here.

The feed is fetched with httpx and only parsed by feedparser: letting feedparser
do its own HTTP means urllib without a User-Agent and without certifi, which
fails on hosts behind a TLS-inspecting proxy. Parsing a string is pure CPU, so
it goes to a thread only to keep the event loop free.
"""
import asyncio
import feedparser
import httpx
from datetime import datetime, timezone
from app.services.parser.base import BaseParser


class RssParser(BaseParser):
    # One or more feeds to read.
    FEED_URLS: list[str] = []

    # Substring every link must contain, e.g. "/football/". None means the feed
    # is already narrow enough (or the relevance filter is left to sort it out).
    SECTION: str | None = None

    # Feeds can be long; every item costs a DB lookup in save_items, so only the
    # recent head is processed. Feeds are ordered newest first.
    MAX_ENTRIES = 60

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }

    async def poll(self):
        items = []
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for feed_url in self.FEED_URLS:
                try:
                    response = await client.get(feed_url, headers=self.HEADERS)
                    response.raise_for_status()

                    feed = await asyncio.to_thread(feedparser.parse, response.text)
                    if not feed.entries:
                        # bozo alone is not a failure: most real feeds trip it on
                        # minor schema slips while still parsing fine.
                        self.log.warning(f"No entries in {feed_url}: {feed.bozo_exception}")
                        continue

                    items.extend(self._entries_to_items(feed.entries))

                except Exception as e:
                    self.log.error(
                        f"Error polling {self.__class__.__name__} ({feed_url}): "
                        f"{type(e).__name__}: {e}",
                        exc_info=self.log.isEnabledFor(logging.DEBUG))

        return self._dedupe(items)

    def _entries_to_items(self, entries):
        out = []
        for e in entries:
            link = e.get("link")
            title = (e.get("title") or "").strip()
            if not link or not title:
                continue
            if self.SECTION and self.SECTION not in link:
                continue

            dtp = e.get("published_parsed") or e.get("updated_parsed")
            dt = datetime(*dtp[:6], tzinfo=timezone.utc) if dtp else datetime.now(timezone.utc)

            out.append((link, title, dt))
            if len(out) >= self.MAX_ENTRIES:
                break
        return out
