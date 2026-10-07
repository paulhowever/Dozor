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
import re

from app.services.parser.base import BaseParser

# «editor@example.com (Анна Смирнова)» — почта редакции и имя в скобках.
_EMAIL_WRAPPED = re.compile(r"^\S+@\S+\s*\((.+)\)\s*$")
_BARE_EMAIL = re.compile(r"^\S+@\S+$")


def clean_author(raw) -> str:
    """
    Имя автора из того, что отдала лента. Пустая строка, если автора нет.

    Указание автора — обязательное условие и ст. 1274 ГК при цитировании, и
    лицензии CC BY у Sovsport. Ссылку бот ставил и раньше; не хватало ровно
    этого поля.

    Пустая строка, а не None: колонка в базе не пустая по умолчанию, а шаблон
    с None однажды напечатал бы «Автор: None».

    Почта без имени — не автор. Публиковать чужой служебный адрес вместо
    имени значит выглядеть так, будто мы не разобрались, что вставляем.
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    wrapped = _EMAIL_WRAPPED.match(raw)
    if wrapped:
        return wrapped.group(1).strip()
    if _BARE_EMAIL.match(raw):
        return ""
    return raw


class RssParser(BaseParser):
    # One or more feeds to read.
    FEED_URLS: list[str] = []

    # Substring every link must contain, e.g. "/football/". None means the feed
    # is already narrow enough (or the relevance filter is left to sort it out).
    SECTION: str | None = None

    # Feeds can be long; every item costs a DB lookup in save_items, so only the
    # recent head is processed. Feeds are ordered newest first.
    MAX_ENTRIES = 60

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
                        #
                        # getattr, а не обращение напрямую: feedparser ставит
                        # bozo_exception ТОЛЬКО когда разбор споткнулся. Лента,
                        # корректно отдавшая ноль записей, этого атрибута не
                        # имеет, и обращение к нему роняло сам обработчик —
                        # 3 октября 2026 опрос Sport24 унесла строка, написанная
                        # для сообщения о проблеме.
                        why = getattr(feed, "bozo_exception", None) or "лента пуста, разбор прошёл без ошибок"
                        self.log.warning(f"No entries in {feed_url}: {why}")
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

            # Автор берётся из ленты, если он там есть: у Championat это
            # «Иван Петров», у Sport24 — «editor@example.com (Анна)», и
            # чистка приводит оба к имени. Половина лент автора не отдаёт
            # вовсе, и это нормально — «если он указан».
            author = clean_author(
                e.get("author") or (e.get("author_detail") or {}).get("name"))
            out.append((link, title, dt, author))
            if len(out) >= self.MAX_ENTRIES:
                break
        return out
