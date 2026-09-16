import json
import logging
import httpx
from urllib.parse import urlparse
from datetime import datetime
from selectolax.parser import HTMLParser
from app.core.config import settings
from app.services.parser.base import BaseParser
from app.services.parser import dates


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

        Испорченный JSON проглатывается молча: разметку правит не тот, кто её
        читает, и у неё нет причин оставаться валидной.
        """
        for node in HTMLParser(html).css('script[type="application/ld+json"]'):
            try:
                data = json.loads(node.text())
            except Exception:
                continue
            for obj in (data if isinstance(data, list) else [data]):
                if not isinstance(obj, dict):
                    continue
                raw = obj.get("datePublished")
                if not raw:
                    continue
                try:
                    return datetime.fromisoformat(raw)
                except ValueError:
                    continue
        return None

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
                                   exc_info=self.log.isEnabledFor(logging.DEBUG, exc_info=True))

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
                f"Sovsport: {undated} of {len(unique)} items without a parsable date, "
                f"fell back to now()")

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
