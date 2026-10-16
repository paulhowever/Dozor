"""
Base Parser - Abstract class for news parsers.
Uses RelevanceService for Zenit filtering.
"""

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import NewsItem, RivalNews, async_session
from app.core.utils import normalize_url
from app.services import corpus, heartbeat, importance, relevance, rivals
from app.services.alerts import alert_service

# Разобранные даты по адресу: {url: datetime | None}. None значит «страница
# даты не отдала» — это тоже ответ, и переспрашивать его незачем.
#
# Без этой памяти обогащение работало бы против себя. Карточку, оказавшуюся
# старой, мы НЕ сохраняем — значит на следующем опросе она снова не в базе,
# снова релевантна и снова требует запроса. Живая таблица трансферов висит в
# листинге неделями: 1440 запросов в сутки за одной страницей. Хуже, что такие
# вечные карточки съедали бы предел на пачку, и настоящим новым новостям
# доставался бы фолбэк now() — то есть защита начала бы отнимать ровно то,
# ради чего написана.
#
# Сбой сети сюда НЕ пишется: он преходящий, и следующий опрос обязан
# попробовать снова.
_resolved_dates: dict = {}

# Предел размера: листинг держит полсотни карточек, за сутки набегают сотни.
# Сбрасываем целиком, а не по одной: порядок вытеснения здесь не важен, а
# лишняя сложность в памяти процесса — лишний способ ошибиться.
RESOLVED_DATES_LIMIT = 500


def _remember(url: str, published):
    if len(_resolved_dates) >= RESOLVED_DATES_LIMIT:
        _resolved_dates.clear()
    _resolved_dates[url] = published


# Sources whose existing backlog has already been ingested by this process.
# A source met for the first time with nothing in the DB dumps its entire
# listing page at once — that is a backlog, not breaking news.
_seeded_sources: set[str] = set()


class BaseParser(ABC):
    MAX_NEWS_AGE_HOURS = 24

    # Сколько страниц статей готовы открыть за одну пачку ради недостающей
    # даты. Предел, а не настройка: если разметка листинга изменится и даты
    # пропадут у ВСЕХ карточек, без него мы раз в минуту тянули бы полсотни
    # страниц по полмегабайта — то есть сами устроили бы себе блокировку у
    # источника, который до сих пор нас пускал.
    MAX_DATE_FETCHES_PER_BATCH = 10

    # Насколько дата публикации может опережать наши часы. Небольшой допуск
    # нужен: часы источника и наши расходятся на секунды, и отбрасывать из-за
    # этого честную дату было бы вредно.
    FUTURE_TOLERANCE_MINUTES = 30

    # Порог тишины в дневных часах; None — источник не охраняется.
    #
    # Тишина — время без НОВЫХ адресов за вычетом 00:00–07:00, по ней
    # source_watch пишет владельцу в личку. Порог — свойство источника и замер,
    # а не выбор, поэтому живёт здесь, рядом с адресами ленты, а не в .env.
    # Цифры и оговорки — docs/BASELINE.md, «Молчащий источник».
    SILENCE_HOURS: float | None = None

    # Origin used to expand site-relative hrefs; set by HTML parsers.
    BASE_URL: str = ""

    # Все источники ходят под одним User-Agent: строка была скопирована в трёх
    # парсерах, и разойтись ей ничто не мешало. HTML-парсеры добавляют к этому
    # Accept и Accept-Language через HTML_HEADERS.
    # Представляемся честно, а не браузером.
    #
    # Формально по «User-agent: *» нам разрешено всё: проверено штатным
    # robotparser, все восемь адресов открыты. Но Sovsport и Sportsdaily —
    # единственные два, которые мы парсим скрапингом, — поимённо запрещают в
    # robots.txt Python-urllib, Wget, httplib и десятки других клиентов.
    # Намерение владельца читается однозначно, и браузерный User-Agent
    # превращает «читали открытое» в «обходили».
    #
    # Риск блокировки замерен ПЕРЕД правкой: под честным именем все шесть
    # источников ответили ровно так же, как под Chrome, — тот же код, тот же
    # объём. Ссылка в представлении нужна, чтобы источник мог узнать, кто к
    # нему ходит, и написать нам вместо того, чтобы блокировать молча.
    USER_AGENT = "ZenitWatcherBot/1.0 (+https://github.com/paulhowever/dozor)"

    HEADERS = {"User-Agent": USER_AGENT}

    # Листинги отдают HTML; RSS-лентам эти заголовки не нужны.
    HTML_HEADERS = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }

    def __init__(self):
        self.log = logging.getLogger(self.__class__.__name__)

    def _norm(self, href: str) -> str:
        """Expand a protocol- or site-relative href into an absolute URL."""
        if href.startswith("//"):
            return "https:" + href
        if href.startswith("/"):
            return self.BASE_URL + href
        return href

    @staticmethod
    def clean_title(title: str) -> str:
        """
        Схлопнуть пробелы: заголовок приходит из чужой вёрстки как есть.

        selectolax отдаёт текст узла вместе с переносами и отступами исходного
        HTML, а strip() снимает только края. Многострочный заголовок доезжает в
        лог, в базу, в корпус и в канал сразу: в логе формат
        «время - модуль - уровень - сообщение» без экранирования, и вторая
        строка чужого заголовка становится неотличима от настоящей записи —
        ровно тогда, когда лог читают при разборе поломки. В канале список
        разъезжается, а отсечка по длине считает отступы вёрстки.

        Чиним в одном месте на все парсеры: в трёх по отдельности этот класс
        уже закрывали наполовину.
        """
        return " ".join((title or "").split())

    @staticmethod
    def _dedupe(items: List[Tuple[str, str, datetime]]) -> List[Tuple[str, str, datetime]]:
        """Drop repeated links, keeping the first occurrence and page order."""
        seen = set()
        unique = []
        for item in items:
            if item[0] in seen:
                continue
            seen.add(item[0])
            unique.append(item)
        return unique

    def is_news_too_old(self, dt: datetime) -> bool:
        """Check if news is too old (older than MAX_NEWS_AGE_HOURS)"""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.MAX_NEWS_AGE_HOURS)
        return dt < cutoff

    async def fetch_publication_date(self, url: str):
        """
        Дата публикации со страницы статьи. None — «не умею» или «не нашлось».

        Часть карточек листинга даты не несёт вовсе, и раньше им подставлялось
        now(). Свежую новость это почти не искажало, а вот живую таблицу
        трансферов, опубликованную два месяца назад, превращало в сегодняшнюю
        новость.

        По умолчанию None, и это не заглушка: пять парсеров из шести дату в
        листинге отдают, и требовать от них реализации значило бы менять их все
        ради одного. Обогащение — удобство, а не условие работы.
        """
        return None

    @abstractmethod
    async def poll(self) -> List[Tuple[str, str, datetime]]:
        """
        Returns list of (link, title, dt_utc).

        dt_utc может быть None — «дата неизвестна». Тогда save_items спросит
        её у fetch_publication_date, и только для тех карточек, которые и так
        поедут в ленту: страница статьи весит полмегабайта.
        """
        pass

    async def _with_dates(self, items):
        """
        Заполнить недостающие даты, НЕ держа сессию открытой.

        Возвращает список той же формы, где dt уже никогда не None.

        Быстрый путь первый: если дат не хватает ни одной карточке — а так у
        пяти источников из шести, — список возвращается как есть, и ни сессия,
        ни сеть не трогаются вовсе.

        За страницей идём только для карточек, которые РЕАЛЬНО поедут в ленту:
        прошли фильтр релевантности (это чистая функция от заголовка, база не
        нужна) и ещё не лежат в базе. Страница статьи весит полмегабайта, а
        листинг отдаёт полсотни карточек каждую минуту.
        """
        undated = [i for i in items if i[2] is None]
        if not undated:
            return items

        # Релевантность — чистая функция от заголовка: считаем до всякой базы.
        wanted = {
            normalize_url(i[0])
            for i in undated
            if relevance.is_zenit_relevant(self.clean_title(i[1]))
        }
        wanted -= set(_resolved_dates)

        if wanted:
            # Короткая ЧИТАЮЩАЯ сессия: за уже сохранённым ходить незачем.
            async with async_session() as session:
                known = (
                    (await session.execute(select(NewsItem.url).where(NewsItem.url.in_(wanted))))
                    .scalars()
                    .all()
                )
            wanted -= set(known)

        spent = 0
        for link in sorted(wanted):
            if spent >= self.MAX_DATE_FETCHES_PER_BATCH:
                self.log.warning(
                    f"Date lookup limit of {self.MAX_DATE_FETCHES_PER_BATCH} reached; "
                    f"{len(wanted) - spent} card(s) keep the now() fallback"
                )
                break
            spent += 1
            ok, published = await self._fetch_date(link)
            if ok:
                _remember(link, published)

        out = []
        for item in items:
            link, title, dt = item[0], item[1], item[2]
            if dt is None:
                # get() с двумя обращениями намеренно: закэшированный None —
                # это «страницы даты нет», и он обязан давать СВЕЖИЙ фолбэк,
                # а не замороженный момент первой попытки.
                dt = _resolved_dates.get(normalize_url(link)) or datetime.now(timezone.utc)
            out.append((link, title, dt) + tuple(item[3:]))
        return out

    async def _fetch_date(self, url: str):
        """
        Спросить дату у парсера. Возвращает (ответ получен, дата или None).

        Две разные неудачи различаются намеренно. «Страница даты не отдала» —
        это ответ, его запоминают и больше не переспрашивают. «Сеть моргнула» —
        не ответ, и следующий опрос обязан попробовать снова; запомнить его
        значило бы навсегда назначить карточке фолбэк из-за одной секунды
        неудачи.

        Ни та, ни другая новости не стоят: обе кончаются прежним фолбэком на
        now(). Менять тихую неточность в дате на тихую потерю новости было бы
        плохим разменом.
        """
        try:
            found = await self.fetch_publication_date(url)
        except Exception as e:
            self.log.warning(
                f"Could not read the publication date of {url}: {type(e).__name__}: {e}"
            )
            return False, None
        if found is not None and found.tzinfo is None:
            found = found.replace(tzinfo=timezone.utc)
        tolerance = timedelta(minutes=self.FUTURE_TOLERANCE_MINUTES)
        if found is not None and found > datetime.now(timezone.utc) + tolerance:
            # Дата из будущего — признак ошибки разбора, а не сенсации: чаще
            # всего это наивный московский timestamp, проштампованный как UTC,
            # то есть промах на три часа. Проверка «не слишком ли старая»
            # такую новость пропускает — верхней границы у неё нет, — и
            # новость встаёт первой в сортировке дайджеста, обгоняя настоящие.
            #
            # Ответ получен, но доверять ему нечему: возвращаем «даты нет»,
            # чтобы сработал прежний фолбэк. Запоминается тоже как «нет» —
            # страница не исправится к следующему опросу.
            self.log.warning(
                f"Publication date of {url} is in the future ({found}); "
                f"ignoring it and keeping the now() fallback"
            )
            return True, None
        return True, found

    async def save_items(self, source: str, items: List[Tuple[str, str, datetime]]):
        if not items:
            return

        # Даты разрешаются ДО открытия сессии, и это несущее требование, а не
        # стиль. Поход за страницей внутри сессии держал бы пишущую блокировку
        # SQLite всё время HTTP-запроса: проверка дубля флашит уже добавленные
        # строки, а флаш — это INSERT и RESERVED-lock. Писатель у SQLite один,
        # busy_timeout пять секунд, таймаут запроса двадцать — в это окно не
        # смог бы записаться ни коммит соседнего парсера, ни снятие долга по
        # алерту. Второе страшнее: несnятый долг означает второй экземпляр
        # алерта в канале, то есть пробой инварианта, который в этом проекте
        # уже стоил дублей.
        #
        # Воспроизведено до правки: сторонний писатель падал с
        # «database is locked» за 5.2 с.
        items = await self._with_dates(items)

        saved_count = 0
        skipped_irrelevant = 0
        skipped_duplicate = 0
        skipped_old = 0
        saved_rivals = 0

        # Alerts are queued and sent only after a successful commit: sending first
        # would spam the channel again on the next poll if the commit failed.
        pending_alerts = []
        # Два сырых URL из одной пачки могут нормализоваться в один (слеш на
        # конце, utm-метки). Набор экономит лишний запрос к БД и делает
        # намерение явным.
        #
        # Уточнение к прежнему комментарию здесь: падения commit это НЕ
        # предотвращает — его и не было. У сессии включён autoflush, поэтому
        # запрос на дубль сбрасывает уже добавленный элемент и находит его сам.
        # Проверено мутацией: с отключённым набором тесты остаются зелёными.
        seen_in_batch = set()

        seeding = await self._cold_start(source)

        async with async_session() as session:
            # Автор необязателен: половина лент его не отдаёт, и требовать
            # значило бы потерять эти новости целиком.
            for raw in items:
                link, title, dt = raw[0], raw[1], raw[2]
                author = raw[3] if len(raw) > 3 else ""
                # Normalize URL to prevent duplicates from tracking params
                normalized_link = normalize_url(link)

                # Skip old news
                if self.is_news_too_old(dt):
                    skipped_old += 1
                    continue

                title = self.clean_title(title)

                # В корпус попадает всё, что дошло сюда, — и то, что фильтр
                # сейчас отбросит. Иначе в выборке не будет пропусков и recall
                # посчитать нечем. Сборщик сам дедуплицирует по URL.
                corpus.record(source, normalized_link, title, dt)

                # Check Zenit relevance
                if not relevance.is_zenit_relevant(title):
                    skipped_irrelevant += 1
                    # Кадровый факт у соперника по РПЛ — не про «Зенит», но
                    # нужен дайджесту (P-44). В свою таблицу, а не в news_items:
                    # счётчики, разметка и подписки читают только новости о
                    # «Зените». Алерта нет и долга нет — только дайджест.
                    if normalized_link not in seen_in_batch and rivals.is_fact(title):
                        known = await session.execute(
                            select(RivalNews.id).where(RivalNews.url == normalized_link)
                        )
                        if known.first() is None:
                            session.add(
                                RivalNews(
                                    url=normalized_link,
                                    source=source,
                                    title=title,
                                    dt_pub_utc=dt.timestamp(),
                                )
                            )
                            seen_in_batch.add(normalized_link)
                            saved_rivals += 1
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

                # Уровень берём один раз и сохраняем: по нему различаются
                # тарифы подписки, а решение об алерте — тот же уровень против
                # порога, владелец которого один (importance.alerts_at).
                level, _ = importance.score(title)
                should_alert = importance.alerts_at(level)
                # Долг ставим ровно тогда, когда алерт собираемся слать. При
                # холодном старте и с выключенным рубильником слать нечего, и
                # долга быть не должно — иначе включение рубильника вывалило бы
                # в канал всю накопленную историю.
                owes_alert = should_alert and settings.ENABLE_INSTANT_ALERTS and not seeding

                # Create new item (save normalized URL)
                item = NewsItem(
                    url=normalized_link,
                    source=source,
                    title=title,
                    dt_pub_utc=dt.timestamp(),
                    is_strict=should_alert,
                    author=author or "",
                    importance_level=level,
                    alert_pending=owes_alert,
                )
                session.add(item)
                seen_in_batch.add(normalized_link)
                saved_count += 1
                self.log.info(f"✅ New Zenit news: {title[:60]}...")

                if owes_alert:
                    # Сам объект, а не его id: идентификатор появится только
                    # после коммита, а очередь набирается до него.
                    pending_alerts.append((item, title, normalized_link))

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                self.log.error(
                    f"Parser {source}: failed to save batch of {saved_count}, no alerts sent: "
                    f"{type(e).__name__}: {e}"
                )
                return

            # Данные дошли до диска — и только если их ДЕЙСТВИТЕЛЬНО писали.
            #
            # Условие saved_count здесь несущее, а не украшение. commit()
            # проходит успешно и на пустой транзакции: писать нечего, ошибиться
            # негде. А пустых коммитов подавляющее большинство — шесть
            # источников раз в минуту отдают ту же выдачу. Без этой проверки
            # отметка обновлялась ежеминутно независимо от состояния диска,
            # порог в двенадцать часов не срабатывал никогда, и самый тихий
            # отказ — readonly-база, полный диск — оставался невидимым, то есть
            # вся вторая отметка не делала ничего.
            if saved_count:
                heartbeat.committed()

        await self._dispatch_alerts(source, pending_alerts)
        self._log_batch(source, saved_count, skipped_old, skipped_irrelevant, skipped_duplicate)
        if saved_rivals:
            self.log.info(f"Parser {source}: {saved_rivals} rival fact(s) saved for the digest")

    async def _cold_start(self, source: str) -> bool:
        """
        Первая ли это пачка от источника, о котором в базе нет ни строки.

        На холодном старте весь листинг выглядит новым. Его сохраняют молча —
        иначе каждый перезапуск на свежей базе заливал бы канал алертами.
        """
        if source in _seeded_sources:
            return False
        async with async_session() as probe:
            known = await probe.scalar(
                select(func.count(NewsItem.id)).where(NewsItem.source == source)
            )
        # Пометка СТРОГО после удачной пробы. Стояла до неё, и любой сбой
        # запроса — блокировка, перезапуск базы — оставлял источник
        # «засеянным», не прочитав ни строки. На следующем опросе seeding
        # становился False на пустой базе, и весь листинг уезжал в канал
        # алертами: замерено 5 штук.
        _seeded_sources.add(source)
        if not known:
            self.log.info(f"Cold start for {source}: storing backlog without alerts")
        return not known

    async def _dispatch_alerts(self, source: str, pending_alerts: list) -> None:
        """
        Разослать алерты по уже закоммиченной пачке.

        Идентификатор нужен кнопкам «важно / не важно»: по нему обработчик
        находит новость, чтобы записать оценку владельца. expire_on_commit
        выключен, поэтому после коммита id читается без похода в базу.

        Долг снимается сразу после каждой подтверждённой отправки, а не одним
        запросом в конце. Пачкой было нельзя: отсрочка у джобы повтора
        отсчитывается от обнаружения новости, то есть от коммита, и стоит
        рассылке затянуться дольше отсрочки — повтор увидит уже доставленные
        строки непогашенными и вышлет их вторым экземпляром. Затянуться
        несложно: таймаут одного запроса к Telegram в aiogram — 60 секунд.
        Та же дыра открывалась при остановке процесса посреди рассылки.
        """
        delivered = 0
        for item, title, url in pending_alerts:
            if not await alert_service.send_alert(
                source, title, url, news_id=item.id, published=item.dt_pub_utc
            ):
                # Дальше по очереди почти наверняка то же самое: смысла
                # долбиться нет, долг остаётся, повтор заберёт остаток.
                break
            # Снимает долг сам сервис алертов: раньше здесь стоял его дословный
            # двойник, и инвариант «долг снимается после каждой отправки» жил в
            # двух местах. Любая правка политики обязана была попасть в оба —
            # ровно тот класс ошибки, от которого защищает правило «починил
            # класс — проверь все его экземпляры». Сообщение о неудаче и
            # предупреждение о возможном дубле теперь тоже одни.
            if await alert_service.clear_debt(item.id):
                delivered += 1

        undelivered = len(pending_alerts) - delivered
        if undelivered:
            self.log.warning(
                f"Parser {source}: {undelivered} alert(s) not delivered, they stay queued for retry"
            )

    def _log_batch(
        self,
        source: str,
        saved_count: int,
        skipped_old: int,
        skipped_irrelevant: int,
        skipped_duplicate: int,
    ) -> None:
        """
        Итог цикла интересен, только когда что-то изменилось. «saved=0» шесть
        раз в минуту — это 8600 строк в сутки, в которых тонет всё остальное.
        """
        summary = (
            f"Parser {source}: saved={saved_count}, old={skipped_old}, "
            f"irrelevant={skipped_irrelevant}, duplicates={skipped_duplicate}"
        )
        if saved_count:
            self.log.info(summary)
        else:
            self.log.debug(summary)
