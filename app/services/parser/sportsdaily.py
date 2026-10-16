import logging
import re
from datetime import datetime, timezone

import httpx
from selectolax.parser import HTMLParser

from app.core.config import settings
from app.services.parser import dates
from app.services.parser.base import BaseParser


class SportsdailyParser(BaseParser):
    """
    Sportsdaily.ru HTML parser.

    Each article is an <a class="articleCard_articleCard__*"> holding the title
    and the publication time in separate nodes. Reading them separately matters:
    taking the anchor's whole text glues title, time and section together
    ("...что известно\n17:30 · 07.09.2026Футбол"), and that glued string used to
    be stored as the news title and matched against the keyword lists.
    """

    BASE_URL = "https://www.sportsdaily.ru"

    # Раздел /football/ убран 16 сентября 2026: адрес начал отдавать 404 при
    # любом User-Agent (проверено трижды и нашим именем, и браузерным — значит
    # страница у них сломана, а не нас блокируют), а /football без слеша
    # редиректит на него же, то есть в ту же 404.
    #
    # Футбольные статьи никуда не делись, они приходят через /news/: в текущей
    # выдаче там 24 ссылки вида /football/<статья>. Держать мёртвый адрес в
    # списке значило бы писать ERROR в лог каждую минуту и приучать себя
    # пролистывать ошибки — ровно то, от чего чистили логи в P-11.
    #
    # Если раздел вернётся, строку можно вернуть: опрос нескольких адресов
    # переживает отказ любого из них (проверено тестом
    # test_one_dead_listing_does_not_take_the_other_down).
    URLS = [
        "https://www.sportsdaily.ru/news/",
    ]

    # Тревога о тишине. Худшая дневная пауза без нового адреса — 2.74 ч по
    # моменту обнаружения (пт–сб 09.10 23:00 → 10.10 08:45), 2.95 ч по
    # published со сдвигом +3 ч; запас 1.8× и 1.7×. Подогнано на 12.3 суток
    # корпуса, пересчитать ~11.11 по журналу пауз, docs/BASELINE.md.
    SILENCE_HOURS = 5

    # Карточка статьи и узел с её временем. Вынесены в константы, потому что
    # используются и при обходе листинга, и при проверке «одна ли карточка в
    # контейнере» — расхождение между этими местами дало бы чужие даты.
    CARD_SELECTOR = "a[class*='articleCard_articleCard']"
    INFO_SELECTOR = "div[class*='articleCardInfoBottom'], div[class*='articleCardTextInfo']"

    # Сколько карточек без даты было в прошлый раз — чтобы не повторять
    # одно и то же сообщение каждую минуту. Общий для всех экземпляров.
    _last_undated = None

    # "17:30 · 07.09.2026" — local Moscow time, no timezone in the markup.
    DATE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[·•]\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")

    # The listing mixes two card layouts: a large one with a cover image, whose
    # title sits in .articleCardTitle and which also shows the publication time,
    # and a compact text-only one with the title in .articleCardTextTitle and no
    # date at all.
    TITLE_SELECTORS = (
        "div[class*='articleCardTextTitle']",
        "div[class*='articleCardTitle']",
    )

    def _extract_title(self, card) -> str:
        for selector in self.TITLE_SELECTORS:
            node = card.css_first(selector)
            if node:
                title = (node.text() or "").strip()
                if title:
                    return title

        # The cover image repeats the title as its alt text.
        img = card.css_first("img[alt]")
        if img:
            title = (img.attributes.get("alt") or "").strip()
            if title:
                return title

        # Last resort: the anchor's own text, with the trailing
        # "17:30 · 07.09.2026Футбол" tail cut off.
        return self.DATE_RE.split((card.text() or "").strip())[0].strip()

    def _parse_published(self, card):
        """
        Момент публикации в UTC или None.

        У крупной карточки время лежит внутри неё, у компактной — в родительском
        контейнере, рядом с заголовком. Раньше смотрели только внутрь, и 69
        карточек за цикл оставались без даты.
        """
        info = card.css_first(self.INFO_SELECTOR)
        moment = dates.parse_russian_datetime(info.text() if info else "", settings.TZ)
        if moment:
            return moment

        # Подъём к родителю нужен компактным карточкам: у них время лежит
        # снаружи ссылки. Но css_first вернёт ПЕРВЫЙ подходящий узел поддерева,
        # и если в контейнере лежит не одна карточка, соседи молча получат
        # чужое время.
        #
        # Считаем именно карточки, а не ссылки: в реальной вёрстке родитель
        # содержит одну карточку и несколько посторонних ссылок — на рубрику и
        # автора. Замер по живой странице: 42 карточки из 47 берут дату из
        # родителя с несколькими ссылками, поэтому проверка «ровно одна ссылка»
        # (она стоит у Sovsport, где вёрстка другая) обнулила бы им даты.
        parent = card.parent
        if parent is None or len(parent.css(self.CARD_SELECTOR)) > 1:
            return None
        info = parent.css_first(self.INFO_SELECTOR)
        return dates.parse_russian_datetime(info.text() if info else "", settings.TZ)

    async def poll(self):
        items = []
        undated_links = set()
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for url in self.URLS:
                try:
                    r = await client.get(url, headers=self.HTML_HEADERS)
                    r.raise_for_status()

                    html = HTMLParser(r.text)

                    # Article cards only — this also drops the navigation links
                    # that the old length-based heuristic had to guess away.
                    for card in html.css(self.CARD_SELECTOR):
                        href = card.attributes.get("href", "")
                        if not href:
                            continue

                        title = self._extract_title(card)
                        if len(title) < 15:
                            continue

                        dt = self._parse_published(card)
                        undated = dt is None
                        if undated:
                            dt = datetime.now(timezone.utc)

                        href = self._norm(href)
                        if "sportsdaily.ru" not in href:
                            continue

                        if undated:
                            undated_links.add(href)
                        items.append((href, title, dt))

                except Exception as e:
                    self.log.error(
                        f"Error polling Sportsdaily ({url}): {type(e).__name__}: {e}",
                        exc_info=self.log.isEnabledFor(logging.DEBUG),
                    )

        # Компактные карточки даты не несут никогда, поэтому жаловаться каждый
        # цикл бессмысленно — сообщаем один раз за запуск, если картина
        # изменилась. Пункт 4.1 техдолга.
        # Писать в type(self), а не в self: парсер создаётся заново каждый
        # цикл, и запись в экземпляр не пережила бы даже одну минуту.
        # Считаем ПОСЛЕ схлопывания дублей: на листинге одна статья может
        # встречаться несколькими карточками, и сырой счётчик завышал число.
        unique = self._dedupe(items)
        undated = sum(1 for link, _, _ in unique if link in undated_links)
        if undated and undated != type(self)._last_undated:
            type(self)._last_undated = undated
            self.log.info(
                f"Sportsdaily: {undated} of {len(unique)} items without a parsable date, "
                f"fell back to now()"
            )

        return unique
