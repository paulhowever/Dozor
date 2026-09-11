"""
Digest Service - Generates and sends periodic news digests.
Uses RelevanceService for relevance checks and scoring.
"""
import logging
import time
import pytz
from enum import Enum
from datetime import datetime
from sqlalchemy import select, delete
from app.core.database import async_session, NewsItem, DigestHistory
from app.core.config import settings
from app.core.loader import bot
from app.core.constants import get_source_emoji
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

    # Сколько строк разбирать за раз. Релевантность считается в Python, а не в
    # SQL, поэтому строки всё равно надо поднимать — но не все сразу.
    CLEANUP_BATCH = 500

    async def cleanup_irrelevant_news(self):
        """
        Удалить из базы всё, что не про «Зенит».

        Раньше таблица поднималась целиком одним select() и удалялась по одной
        строке в Python. На нынешних объёмах незаметно, но расход памяти растёт
        линейно, а вызывается это кнопкой из админки — то есть в самый неудобный
        момент. Теперь идём страницами и удаляем одним запросом на страницу.
        """
        deleted = 0
        last_id = 0

        while True:
            async with async_session() as session:
                stmt = (select(NewsItem.id, NewsItem.title)
                        .where(NewsItem.id > last_id)
                        .order_by(NewsItem.id)
                        .limit(self.CLEANUP_BATCH))
                rows = (await session.execute(stmt)).all()
                if not rows:
                    break

                last_id = rows[-1][0]
                doomed = [row_id for row_id, title in rows
                          if not relevance.is_zenit_relevant(title)]
                if doomed:
                    await session.execute(
                        delete(NewsItem).where(NewsItem.id.in_(doomed))
                    )
                    await session.commit()
                    deleted += len(doomed)

        self.log.info(f"Cleanup complete: deleted {deleted} irrelevant items")
        return deleted

    def is_night_mode(self) -> bool:
        """Check if current time is in night mode (01:00-08:00 MSK)"""
        tz = pytz.timezone(settings.TZ)
        now = datetime.now(tz)
        return 1 <= now.hour < 8

    async def generate_digest(self, force: bool = False):
        """Generate and send digest."""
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

            # Apply limit - excess is dropped, but only marked as sent once the
            # digest actually goes out (see below). Marking it here would lose
            # those items for good if send_message failed.
            max_items = settings.MAX_DIGEST_ITEMS
            excess_items = []
            if len(scored_items) > max_items:
                self.log.warning(f"Too many items ({len(scored_items)}), limiting to {max_items}")
                excess_items = [item for item, _, _ in scored_items[max_items:]]
                scored_items = scored_items[:max_items]

            # Group by source
            groups = {}
            for item, score, prefix in scored_items:
                groups.setdefault(item.source, []).append((item, score, prefix))

            # Format message. Window is derived from what actually goes out, and
            # rendered in the configured timezone rather than the host's.
            lines = []
            sent_items = [item for item, _, _ in scored_items]
            tz = pytz.timezone(settings.TZ)
            pub_times = sorted(item.dt_pub_utc for item in sent_items)
            start_time = datetime.fromtimestamp(pub_times[0], tz).strftime("%H:%M")
            end_time = datetime.fromtimestamp(pub_times[-1], tz).strftime("%H:%M")

            lines.append(f"📰 <b>Дайджест новостей о Зените</b> ({start_time} — {end_time})")
            lines.append("")

            important_count = sum(1 for _, score, _ in scored_items if score >= 2)
            if important_count > 0:
                lines.append(f"🔔 <i>Важных новостей: {important_count}</i>")
                lines.append("")

            for source in sorted(groups.keys()):
                source_items = groups[source]
                emoji = get_source_emoji(source)
                lines.append(f"{emoji} <b>{source}</b>")
                
                for item, score, prefix in source_items:
                    clean_title = item.title.replace("<", "&lt;").replace(">", "&gt;")
                    if len(clean_title) > 100:
                        clean_title = clean_title[:97] + "..."
                    
                    line = f"{prefix} <a href='{item.url}'>{clean_title}</a>"
                    also = duplicates.get(item.id)
                    if also:
                        names = ", ".join(sorted({other.source for other in also}))
                        line += f" <i>(также: {names})</i>"
                    lines.append(line)
                
                lines.append("")

            lines.append(f"📊 Всего: {len(sent_items)} новостей")
            if excess_items:
                lines.append(f"➕ Ещё {len(excess_items)} менее важных не поместились")
            lines.append("#Digest #Zenit")

            text = "\n".join(lines)

            try:
                await bot.send_message(
                    chat_id=settings.TELEGRAM_CHANNEL,
                    text=text,
                    disable_web_page_preview=True
                )
            except Exception as e:
                # Nothing is marked as sent, so the next run retries these items.
                self.log.error(f"Failed to send digest: {type(e).__name__}: {e}")
                return DigestOutcome.FAILED

            collapsed = [other for group in duplicates.values() for other in group]
            for item in sent_items + excess_items + collapsed:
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
                f"({len(excess_items)} dropped as excess)."
            )
            return DigestOutcome.SENT
