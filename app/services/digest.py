"""
Digest Service - Generates and sends periodic news digests.
Uses RelevanceService for relevance checks and scoring.
"""
import logging
import time
import pytz
from enum import Enum
from datetime import datetime
from sqlalchemy import select, delete, update
from app.core.database import async_session, NewsItem, DigestHistory
from app.core.config import settings
from app.core.loader import bot
from app.core.constants import clip_title, get_source_emoji
from app.services import relevance
from app.services import dedup
from app.services import importance

class DigestOutcome(str, Enum):
    """
    Чем закончился вызов generate_digest.

    Раньше метод ничего не возвращал, и вызывающий не мог отличить успех от
    молчания: кнопка админки рапортовала «отправлен» и когда слать было нечего,
    и когда отправка упала.
    """
    SENT = "sent"           # ушло в канал
    NOTHING = "nothing"     # нечего слать: пусто, всё вне окна или нерелевантно
    NIGHT = "night"         # ночной режим, вызов без force
    FAILED = "failed"       # отправка или запись не удались

class DigestService:
    def __init__(self):
        self.log = logging.getLogger("DigestService")

    async def _recent_titles(self, session, limit: int = 1000):
        """
        Заголовки для расчёта весов IDF.

        Считать редкость по одной пачке дайджеста нельзя: в ней десятки
        строк, и любое слово выглядит редким. Берём накопленную историю.
        """
        stmt = select(NewsItem.title).order_by(NewsItem.dt_detect_utc.desc()).limit(limit)
        result = await session.execute(stmt)
        return [row[0] for row in result.all()]

    # Окно дайджеста. Кнопка админки обязана считать ожидающие новости по тому
    # же окну: иначе она видит старые хвосты, рапортует «отправлено», а дайджест
    # уходит пустым.
    WINDOW_HOURS = 12

    # Telegram режет сообщение на 4096 символах. Берём с запасом: длину строки
    # задаёт заголовок, и посчитать её заранее до экранирования нельзя.
    MESSAGE_BUDGET = 3800

    # Длина заголовка в строке дайджеста. Короче, чем в алерте: там новость
    # одна и ей отдано всё сообщение, здесь их десятки и важнее, чтобы список
    # оставался списком.
    TITLE_LIMIT = 100

    # Сколько строк разбирать за раз. Релевантность считается в Python, а не в
    # SQL, поэтому строки всё равно надо поднимать — но не все сразу.
    CLEANUP_BATCH = 500

    async def _pages(self):
        """
        Пройти таблицу страницами, отдавая список (id, заголовок).

        Общий обход для подсчёта и удаления. Раньше цикл был написан дважды, и
        любой новый фильтр в одном месте молча разошёлся бы с другим — а число
        в подтверждении «удалить N?» перестало бы совпадать с удалённым.
        """
        last_id = 0
        while True:
            async with async_session() as session:
                stmt = (select(NewsItem.id, NewsItem.title)
                        .where(NewsItem.id > last_id)
                        .order_by(NewsItem.id)
                        .limit(self.CLEANUP_BATCH))
                rows = (await session.execute(stmt)).all()
            if not rows:
                return
            last_id = rows[-1][0]
            yield rows

    @staticmethod
    def _doomed(rows) -> list:
        """Идентификаторы строк, которые не про «Зенит»."""
        return [row_id for row_id, title in rows
                if not relevance.is_zenit_relevant(title)]

    async def count_irrelevant_news(self) -> int:
        """
        Сколько строк удалит чистка. Ничего не меняет.

        Нужен админке: спрашивать «удалить N новостей?» без числа бессмысленно,
        а узнать его иначе, чем перебрав таблицу, нельзя — релевантность
        считается в Python, а не в SQL.
        """
        total = 0
        async for rows in self._pages():
            total += len(self._doomed(rows))
        return total

    async def cleanup_irrelevant_news(self):
        """
        Удалить из базы всё, что не про «Зенит».

        Раньше таблица поднималась целиком одним select() и удалялась по одной
        строке в Python. На нынешних объёмах незаметно, но расход памяти растёт
        линейно, а вызывается это кнопкой из админки — то есть в самый неудобный
        момент. Теперь идём страницами и удаляем одним запросом на страницу.
        """
        deleted = 0
        async for rows in self._pages():
            doomed = self._doomed(rows)
            if not doomed:
                continue
            async with async_session() as session:
                result = await session.execute(
                    delete(NewsItem).where(NewsItem.id.in_(doomed))
                )
                await session.commit()
            # Считаем по факту удаления, а не по длине списка: при двух чистках
            # подряд часть строк уже не найдётся, и число в ответе оператору
            # оказалось бы завышенным.
            deleted += result.rowcount or 0

        self.log.info(f"Cleanup complete: deleted {deleted} irrelevant items")
        return deleted

    def _render_item(self, item, prefix, duplicates) -> str:
        """Одна строка новости со ссылкой и пометкой о дублях."""
        clean_title = clip_title(item.title, self.TITLE_LIMIT)
        clean_title = (clean_title.replace("&", "&amp;")
                       .replace("<", "&lt;").replace(">", "&gt;"))

        line = f"{prefix} <a href='{item.url}'>{clean_title}</a>"
        also = duplicates.get(item.id)
        if also:
            names = ", ".join(sorted({other.source for other in also}))
            line += f" <i>(также: {names})</i>"
        return line

    def _build_parts(self, scored_items, duplicates):
        """
        Разложить новости по сообщениям. Возвращает [(текст, [новости])].

        Одно сообщение не резиновое, поэтому раскладываем по частям, а не
        обрезаем. Каждая часть знает, какие именно новости в неё попали —
        пометить отправленным можно только то, что действительно ушло.

        Заголовок источника повторяется в каждой части, где есть его новости:
        читать «Чемпионат» без подписи, потому что она осталась в предыдущем
        сообщении, неудобно.
        """
        tz = pytz.timezone(settings.TZ)
        groups = {}
        for item, score, prefix in scored_items:
            groups.setdefault(item.source, []).append((item, score, prefix))

        parts = []          # [[ (строка, новость|None), ... ], ...]
        current, size = [], 0

        def flush():
            nonlocal current, size
            if current:
                parts.append(current)
            current, size = [], 0

        for source in sorted(groups):
            header = f"{get_source_emoji(source)} <b>{source}</b>"
            need_header = True
            for item, score, prefix in groups[source]:
                line = self._render_item(item, prefix, duplicates)
                extra = len(line) + 1 + (len(header) + 1 if need_header else 0)
                if current and size + extra > self.MESSAGE_BUDGET:
                    flush()
                    need_header = True
                    extra = len(line) + 1 + len(header) + 1
                if need_header:
                    current.append((header, None))
                    need_header = False
                current.append((line, item))
                size += extra
            if current:
                current.append(("", None))
                size += 1
        flush()

        # Лишнее не выбрасываем: оно просто не помечается отправленным и уедет
        # следующим выпуском.
        dropped = parts[settings.MAX_DIGEST_PARTS:]
        parts = parts[:settings.MAX_DIGEST_PARTS]
        deferred = [item for part in dropped for _, item in part if item is not None]

        rendered = []
        total = len(parts)
        shown = sum(1 for part in parts for _, item in part if item is not None)
        for n, part in enumerate(parts, 1):
            items = [item for _, item in part if item is not None]
            head = ["📰 <b>Дайджест новостей о Зените</b>"]
            if n == 1:
                times = sorted(i.dt_pub_utc for i in items)
                head[0] += (f" ({datetime.fromtimestamp(times[0], tz):%H:%M}"
                            f" — {datetime.fromtimestamp(times[-1], tz):%H:%M})")
                important = sum(1 for _, s, _ in scored_items if s >= 2)
                if important:
                    head += ["", f"🔔 <i>Важных новостей: {important}</i>"]
            if total > 1:
                head[0] += f" — часть {n} из {total}"
            head.append("")

            # «Всего» в части — обманка: их там не всего, а только часть.
            if total > 1:
                tail = [f"📊 В этой части: {len(items)} из {shown} новостей"]
            else:
                tail = [f"📊 Всего: {len(items)} новостей"]
            if n == total and deferred:
                tail.append(f"➕ Ещё {len(deferred)} — в следующем выпуске")
            tail.append("#Digest #Zenit")

            rendered.append(("\n".join(head + [l for l, _ in part] + tail), items))
        return rendered, deferred

    def is_night_mode(self) -> bool:
        """Check if current time is in night mode (01:00-08:00 MSK)"""
        tz = pytz.timezone(settings.TZ)
        now = datetime.now(tz)
        return 1 <= now.hour < 8

    async def retire_stale(self) -> int:
        """
        Списать новости, вышедшие из окна дайджеста так и не отправленными.

        Дайджест берёт только обнаруженное за последние WINDOW_HOURS часов.
        Всё, что старше, не уйдёт уже никогда — но с `in_digest = 0` оно
        остаётся «в очереди» и врёт счётчикам: на 12 сентября так висело сорок
        три новости, накопившиеся за время, пока бот стоял дольше окна.

        Пометка здесь означает «больше не ждёт отправки», а не «отправлено» —
        ровно в том же смысле, в каком помечается нерелевантное. Инвариант
        «не помечать отправленным до успеха отправки» не затрагивается: эти
        строки отправить нельзя в принципе.
        """
        cutoff = time.time() - self.WINDOW_HOURS * 3600
        async with async_session() as session:
            result = await session.execute(
                update(NewsItem)
                .where(NewsItem.in_digest == False, NewsItem.dt_detect_utc <= cutoff)
                .values(in_digest=True)
            )
            await session.commit()
        retired = result.rowcount or 0
        if retired:
            self.log.info(f"Retired {retired} items that left the digest window unsent")
        return retired

    async def generate_digest(self, force: bool = False):
        """Generate and send digest."""
        # Уборка идёт до проверки ночного режима: хвосты копятся круглосуточно,
        # и держать их до утра незачем.
        await self.retire_stale()

        if self.is_night_mode() and not force:
            self.log.info("Night mode (01:00-08:00) - skipping digest.")
            return DigestOutcome.NIGHT

        self.log.info("Generating digest...")
        async with async_session() as session:
            cutoff = time.time() - self.WINDOW_HOURS * 3600
            
            stmt = select(NewsItem).where(
                NewsItem.in_digest == False,
                NewsItem.dt_detect_utc > cutoff
            ).order_by(NewsItem.dt_pub_utc)
            
            result = await session.execute(stmt)
            all_items = result.scalars().all()

            # Keep Zenit-relevant news, retire the rest in the same pass
            items = []
            for item in all_items:
                if relevance.is_zenit_relevant(item.title):
                    items.append(item)
                else:
                    item.in_digest = True
            await session.commit()

            if not items:
                self.log.info("No Zenit-relevant items for digest.")
                return DigestOutcome.NOTHING

            # Sort by importance
            scored_items = []
            for item in items:
                score, prefix = importance.score(item.title)
                scored_items.append((item, score, prefix))
            
            scored_items.sort(key=lambda x: -x[1])
            
            # Схлопываем дубли между источниками. Ссылки у них разные, поэтому
            # уникальный url их не ловит: об одном трансфере пишут все сразу.
            # Представителем группы становится первый, а список отсортирован по
            # важности — то есть самая весомая формулировка события.
            idf = dedup.build_idf(await self._recent_titles(session))
            clusters = dedup.cluster(scored_items, idf, key=lambda triple: triple[0].title)
            duplicates = {}
            deduped = []
            for group in clusters:
                head = group[0]
                deduped.append(head)
                others = [it for it, _, _ in group[1:]]
                if others:
                    duplicates[head[0].id] = others
            if len(deduped) < len(scored_items):
                self.log.info(
                    f"Dedup: {len(scored_items)} items collapsed into {len(deduped)} events"
                )
            scored_items = deduped

            parts, deferred = self._build_parts(scored_items, duplicates)
            if deferred:
                self.log.info(
                    f"{len(deferred)} items did not fit into {settings.MAX_DIGEST_PARTS} "
                    f"messages, deferred to the next run"
                )

            # Каждая часть помечается отправленной сразу после успеха. Если
            # вторая не уйдёт, первая всё равно в канале — помечать надо ровно
            # то, что дошло, иначе следующий выпуск повторит уже показанное.
            sent_items = []
            for n, (text, items) in enumerate(parts, 1):
                try:
                    await bot.send_message(
                        chat_id=settings.TELEGRAM_CHANNEL,
                        text=text,
                        disable_web_page_preview=True
                    )
                except Exception as e:
                    self.log.error(
                        f"Failed to send digest part {n} of {len(parts)}: "
                        f"{type(e).__name__}: {e}"
                    )
                    break
                sent_items += items

            if not sent_items:
                # Ничего не помечено, следующий запуск повторит эти новости.
                return DigestOutcome.FAILED

            # Схлопнутые дубли уходят вместе со своим представителем: показывать
            # их отдельно незачем, но и перебирать вечно тоже.
            sent_ids = {item.id for item in sent_items}
            collapsed = [other for head_id, group in duplicates.items()
                         if head_id in sent_ids for other in group]
            for item in sent_items + collapsed:
                item.in_digest = True

            history = DigestHistory(items_count=len(sent_items))
            session.add(history)
            try:
                await session.commit()
            except Exception as e:
                # Сообщение УЖЕ в канале, а пометка не записалась. Следующий
                # цикл выберет те же строки и отправит их повторно. Логируем
                # явно: иначе дубль в канале выглядит необъяснимым, а причина —
                # сбой записи минутой раньше.
                await session.rollback()
                self.log.error(
                    f"Digest reached the channel but was not marked as sent "
                    f"({type(e).__name__}: {e}). The next run will resend "
                    f"{len(sent_items)} items."
                )
                return DigestOutcome.FAILED

            self.log.info(
                f"Digest sent with {len(sent_items)} Zenit items "
                f"in {len(parts)} message(s), {len(deferred)} deferred."
            )
            return DigestOutcome.SENT
