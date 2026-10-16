import json
import logging
from datetime import datetime
from urllib.parse import urlparse

import httpx
from selectolax.parser import HTMLParser

from app.core.config import settings
from app.services.parser import dates
from app.services.parser.base import BaseParser

# Типы schema.org, у которых datePublished относится к самой статье.
ARTICLE_TYPES = frozenset({"NewsArticle", "Article", "BlogPosting",
                           "ReportageNewsArticle", "WebPage"})


class SovsportParser(BaseParser):
    """
    Sovsport.ru (Советский Спорт) HTML parser.
    Parses football and RPL news.
    """
    BASE_URL = "https://www.sovsport.ru"

    URLS = [
        "https://www.sovsport.ru/football",
        "https://www.sovsport.ru/football/10015-rpl",  # RPL section
    ]

    # Тревога о тишине. Худшая дневная пауза без нового адреса — 4.05 ч по
    # моменту обнаружения (вт 06.10 13:34 → 17:37), 4.08 ч по published со
    # сдвигом +3 ч; запас 1.47× — самый тонкий из пяти. Сигнал общий на оба
    # листинга: смерть одного из двух при живом втором он не видит. Подогнано
    # на 12.3 суток корпуса, пересчитать ~11.11 по журналу пауз,
    # docs/BASELINE.md.
    SILENCE_HOURS = 6

    # На сколько уровней подниматься в поисках даты. Она лежит в контейнере
    # карточки, на два уровня выше ссылки. Выше не идём: там уже соседние
    # карточки со своими датами, и мы взяли бы чужую.
    DATE_LOOKUP_DEPTH = 2

    # Сколько карточек без даты было в прошлый раз — чтобы не повторять одно и
    # то же сообщение каждую минуту. В классе, а не в экземпляре: парсер
    # создаётся заново каждый цикл.
    _last_undated = None

    # Сколько карточек с узлом заголовка видели в прошлый раз. Нужен, чтобы
    # заметить исчезновение узла: селектор завязан на имя CSS-модуля, и при
    # пересборке сайта он может перестать находиться. Тогда мы молча вернёмся
    # к тексту всей ссылки — то есть к склейке заголовка с лидом, — и узнаем об
    # этом не из логов, а из разбора корпуса через несколько дней.
    _last_titled = None

    # Крупная карточка держит заголовок и лид в РАЗНЫХ узлах, и текст всей
    # ссылки склеивает их без пробела: «…о женском футболеРазговор со старшим
    # тренером сборных России». Лид уезжал в дайджест как часть заголовка и
    # добавлял шум в матчинг ключевиков.
    TITLE_SELECTOR = "div[class*='truncate_three']"

    @staticmethod
    def parse_published(html: str):
        """
        Дата публикации из JSON-LD страницы статьи. None — не нашлось.

        Только JSON-LD, и это осознанно: он проверен на живых страницах —
        карточки, у которых в листинге даты нет, отдают здесь datePublished
        с часовым поясом. Разбор по регулярке рядом означал бы поверить в
        непроверенное и однажды взять чужое поле из соседнего скрипта.

        Берётся дата ИМЕННО статьи, а не первого попавшегося блока: на странице
        рядом лежат WebSite, BreadcrumbList и прочие, и у них бывает своя
        datePublished — у хлебных крошек она может быть из позапрошлого года.
        Сначала ищем блок с подходящим @type, и только если такого нет вовсе,
        соглашаемся на любой — лучше приблизительная дата, чем фолбэк на now().

        Обёртка @graph разворачивается: это самая частая форма schema.org, и
        переход источника на неё выключил бы обогащение МОЛЧА — вернулся бы
        None, сработал бы фолбэк, и ни строки в логе.

        Испорченный JSON проглатывается молча: разметку правит не тот, кто её
        читает, и у неё нет причин оставаться валидной.
        """
        preferred, any_found = None, None
        for node in HTMLParser(html).css('script[type="application/ld+json"]'):
            try:
                data = json.loads(node.text())
            except Exception:
                continue
            for obj in SovsportParser._walk(data):
                raw = obj.get("datePublished")
                if not raw:
                    continue
                try:
                    moment = datetime.fromisoformat(raw)
                except (TypeError, ValueError):
                    continue
                kind = obj.get("@type")
                kinds = kind if isinstance(kind, list) else [kind]
                if any(k in ARTICLE_TYPES for k in kinds):
                    return moment
                if any_found is None:
                    any_found = moment
        return preferred or any_found

    @staticmethod
    def _walk(data):
        """Все словари JSON-LD, включая вложенные в @graph и в списки."""
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                graph = node.get("@graph")
                if graph is not None:
                    stack.append(graph)

    async def fetch_publication_date(self, url: str):
        """Открыть страницу статьи ради даты, которой не было в листинге."""
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            r = await client.get(url, headers=self.HTML_HEADERS)
            r.raise_for_status()
            return self.parse_published(r.text)

    @staticmethod
    def is_news_section(href: str) -> bool:
        """
        Футбольная ли это новость — по РАЗДЕЛУ адреса, а не по подстроке.

        Проверка стояла как «/football/ есть в ссылке», и прогнозы на ставки
        проходили её целиком: их адрес выглядит как /predictions/football/rpl/…,
        подстрока в нём есть. Замер на корпусе: 22 строки из раздела ставок,
        две прошли и фильтр релевантности («РПЛ: Зенит – Локомотив»), то есть
        уехали бы в канал как новость. Прогноз на ставку — другой жанр, и в
        ленте новостей он подрывает доверие ко всей ленте.

        Сравнивается начало пути, потому что раздел — это именно начало пути.
        Тот же класс ошибки, что уже чинили в регулярках дат: заякорили начало
        строки и забыли, что подстрока может стоять в середине.
        """
        path = urlparse(href).path
        return path.startswith("/football/")

    def _extract_title(self, anchor) -> str:
        """
        Заголовок карточки без лида.

        У компактных карточек отдельного узла нет — там текст ссылки и есть
        заголовок. Замер 12 сентября: из 91 карточки узел был у 25, и склейка
        встречалась только у них.
        """
        node = anchor.css_first(self.TITLE_SELECTOR)
        if node:
            text = (node.text() or "").strip()
            if text:
                return text
        return (anchor.text() or "").strip()

    def _find_published(self, anchor):
        """
        Момент публикации из контейнера карточки. UTC или None.

        Контейнеру доверяем, только если в нём ровно одна ссылка на материал.
        Иначе мы поднялись до общего грида и возьмём дату СОСЕДНЕЙ карточки —
        это была бы тихая порча данных: новость получила бы правдоподобную,
        но чужую дату.
        """
        node = anchor
        for _ in range(self.DATE_LOOKUP_DEPTH):
            node = node.parent
            if node is None:
                return None
            if len(node.css("a[href]")) > 1:
                return None
            moment = dates.parse_russian_datetime(node.text() or "", settings.TZ)
            if moment:
                return moment
        return None

    async def poll(self):
        items = []
        undated_links = set()
        titled = 0          # карточек, у которых нашёлся отдельный узел заголовка
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for url in self.URLS:
                try:
                    r = await client.get(url, headers=self.HTML_HEADERS)
                    r.raise_for_status()
                    
                    html = HTMLParser(r.text)
                    
                    # Find article links - sovsport uses various structures
                    for a in html.css("a[href*='/football/'], a[href*='/news/']"):
                        href = a.attributes.get("href", "")
                        # Текст ссылки у части карточек склеен с датой и
                        # рубрикой: «20:10, 06 сентябряФутболКарседо…».
                        title = dates.strip_date_prefix(self._extract_title(a))
                        if a.css_first(self.TITLE_SELECTOR):
                            titled += 1
                        
                        if not href or not title:
                            continue
                        if len(title) < 15:
                            continue
                        # Skip category/section links
                        if title.lower() in ["футбол", "рпл", "новости", "все новости"]:
                            continue
                        
                        href = self._norm(href)
                        if "sovsport.ru" not in href:
                            continue
                        
                        if not self.is_news_section(href):
                            continue
                        
                        published = self._find_published(a)
                        if published is None:
                            undated_links.add(href)
                        # None доезжает до save_items как «дата неизвестна».
                        # Фолбэк на now() стоял здесь, и отличить неизвестность
                        # от «опубликовано только что» было уже нечем.
                        items.append((href, title, published))
                        
                except Exception as e:
                    self.log.error(f"Error polling Sovsport ({url}): {type(e).__name__}: {e}",
                                   exc_info=self.log.isEnabledFor(logging.DEBUG))

        # Компактные карточки даты не несут, поэтому жаловаться каждый цикл
        # бессмысленно — сообщаем при изменении картины. Счётчик в классе:
        # парсер создаётся заново каждый цикл.
        #
        # Считаем ПОСЛЕ схлопывания дублей: на странице каждая статья лежит
        # дважды, и сырой счётчик показывал 24 там, где статей было 6.
        unique = self._dedupe(items)
        undated = sum(1 for link, _, _ in unique if link in undated_links)
        if undated and undated != type(self)._last_undated:
            type(self)._last_undated = undated
            self.log.info(
                f"Sovsport: {undated} of {len(unique)} items without a parsable date; "
                f"the date is looked up on the article page for those that pass the filter")

        # Узел заголовка есть не у всех карточек — у компактных его и не бывает.
        # Тревожно другое: если он исчез у ВСЕХ, значит сломался селектор.
        if titled != type(self)._last_titled:
            type(self)._last_titled = titled
            if titled:
                self.log.debug(f"Sovsport: headline node found on {titled} cards")
            else:
                self.log.warning(
                    "Sovsport: headline node not found on a single card — the "
                    "markup has probably changed, titles may include the lead")

        return unique
