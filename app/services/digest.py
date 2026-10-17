"""
Digest Service - Generates and sends periodic news digests.
Uses RelevanceService for relevance checks and scoring.
"""

import asyncio
import logging
import time
from datetime import datetime
from enum import Enum

import pytz
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select, update

from app.core import profile
from app.core.config import settings
from app.core.constants import clip_title, escape_attr, escape_html, get_source_emoji
from app.core.database import DigestHistory, NewsItem, async_session
from app.core.loader import bot
from app.services import dedup, importance, relevance, rivals


class DigestOutcome(str, Enum):
    """
    Чем закончился вызов generate_digest.

    Раньше метод ничего не возвращал, и вызывающий не мог отличить успех от
    молчания: кнопка админки рапортовала «отправлен» и когда слать было нечего,
    и когда отправка упала.
    """

    SENT = "sent"  # ушло в канал
    NOTHING = "nothing"  # нечего слать: пусто, всё вне окна или нерелевантно
    NIGHT = "night"  # ночной режим, вызов без force
    WAITING = "waiting"  # очередь ещё копится: меньше порога и ждёт недолго
    FAILED = "failed"  # отправка или запись не удались


# Выпуск собирается из трёх мест: интервальная джоба, утренний крон и кнопка
# админки. max_instances у планировщика защищает джобу только от самой себя, а
# generate_digest читает очередь, отправляет и лишь потом помечает — два
# одновременных вызова выберут один набор и вышлют в канал два одинаковых
# выпуска. Процесс один, поэтому хватает замка внутри процесса.
_digest_lock = asyncio.Lock()

# Сколько часов новость считается ожидающей отправки. Всё, что старше, дайджест
# уже не возьмёт никогда.
WINDOW_HOURS = 12


def pending_in_window(now: float | None = None):
    """
    Условие «новость ждёт отправки в текущем окне» — одно на весь проект.

    Было написано руками в четырёх местах: дважды в дайджесте и дважды в
    панели. Совпадение держалось на том, что четыре копии одинаковы, и уже
    один раз не удержалось: панель показывала «в очереди 44» там, где в канал
    уходила одна новость. Тогда починили копированием константы, а не
    устранением копии условия.

    Возвращает кортеж условий SQLAlchemy, готовый к распаковке в where().
    """
    cutoff = (now if now is not None else time.time()) - WINDOW_HOURS * 3600
    return (
        NewsItem.in_digest == False,  # noqa: E712 — SQL, не Python
        NewsItem.dt_detect_utc > cutoff,
    )


def stale_outside_window(now: float | None = None):
    """Обратное: ждёт отправки, но окно уже прошло. Отправлено не будет никогда."""
    cutoff = (now if now is not None else time.time()) - WINDOW_HOURS * 3600
    return (
        NewsItem.in_digest == False,  # noqa: E712
        NewsItem.dt_detect_utc <= cutoff,
    )


class DigestService:
    # Со скольки часов молчит автодайджест. Верхняя граница — настройка
    # MORNING_DIGEST_HOUR: её печатают панель и приветствие.
    NIGHT_STARTS_AT = 1

    # Длина окна — для подписи «(окно 12 ч)». Само условие отбора живёт в
    # pending_in_window: значение и предикат разъезжались бы по отдельности.
    WINDOW_HOURS = WINDOW_HOURS

    # Telegram режет сообщение на 4096 символах. Берём с запасом: длину строки
    # задаёт заголовок, и посчитать её заранее до экранирования нельзя.
    MESSAGE_BUDGET = 3800

    # Длина заголовка в строке дайджеста. Короче, чем в алерте: там новость
    # одна и ей отдано всё сообщение, здесь их десятки и важнее, чтобы список
    # оставался списком. Семьдесят — это примерно две строки на телефоне
    # вместо трёх; на длинных цитатах чаще появляется многоточие, и это
    # осознанный размен в пользу того, чтобы выпуск читался с одного взгляда.
    TITLE_LIMIT = 70

    # Сколько важных новостей выносить наверх с кнопками. Больше трёх — это
    # уже не «главное», а второй дайджест, и стена кнопок под ним.
    MAX_HIGHLIGHTS = 3

    # Потолок самого блока. Число важных ограничено, а вот их длина — нет:
    # заголовок режется по TITLE_LIMIT, но URL, подпись источника и пометка
    # «(также: …)» не режутся ничем. Без потолка блок мог съесть весь бюджет,
    # и первая часть переваливала за лимит Telegram — отправка падала, ничего
    # не помечалось, и следующий выпуск собирал тот же набор и падал так же,
    # пока новости не выпадут из окна.
    HIGHLIGHT_BUDGET = 1400

    # Жёсткий предел Telegram. Последняя проверка перед отправкой: если текст
    # всё же длиннее, лучше уронить блок, чем зациклить дайджест.
    TELEGRAM_LIMIT = 4096

    def __init__(self):
        self.log = logging.getLogger("DigestService")

    def _render_item(self, item, prefix, duplicates) -> str:
        """Одна строка новости со ссылкой и пометкой о дублях."""
        clean_title = escape_html(clip_title(item.title, self.TITLE_LIMIT))

        line = f"{prefix} <a href='{escape_attr(item.url)}'>{clean_title}</a>"
        also = duplicates.get(item.id)
        if also:
            names = ", ".join(sorted({other.source for other in also}))
            line += f" <i>(также: {names})</i>"
        return line

    def _highlights(self, scored_items):
        """
        Новости, ради которых стоит читать выпуск.

        Порог тот же, что у мгновенного алерта. Раньше счётчик в шапке считал
        по захардкоженной двойке и после подъёма ALERT_MIN_LEVEL до трёх стал
        обещать «важных: 1» там, где важным по нашему же определению не было
        ничего.
        """
        return [triple for triple in scored_items if triple[1] >= settings.ALERT_MIN_LEVEL][
            : self.MAX_HIGHLIGHTS
        ]

    def _highlight_block(self, highlights, duplicates) -> list[str]:
        """
        Блок «Главное» в начале первой части.

        Шапка объявляла «Важных новостей: 1» и на этом замолкала: какая именно
        — приходилось искать глазами среди трёх десятков строк, сгруппированных
        по источнику. Номер строки нужен кнопкам: под сообщением их несколько
        пар, и без номера непонятно, какая к чему.
        """
        if not highlights:
            return []
        lines = ["🔔 <b>Главное</b>", ""]
        for n, (item, _, prefix) in enumerate(highlights, 1):
            line = self._render_item(item, f"{prefix} <b>{n}.</b>", duplicates)
            lines.append(f"{line} <i>— {item.source}</i>")
        lines.append("")
        return lines

    def _highlight_keyboard(self, highlights) -> InlineKeyboardMarkup | None:
        """
        Кнопки оценки под дайджестом.

        До этого оценить можно было только то, что пришло мгновенным алертом.
        Но алерт мог и не дойти — сеть моргнула, — и тогда новость оставалась
        без единой кнопки. Разметка владельца нужна для P-17, и терять её
        из-за сбоя отправки незачем.

        Префикс fbd: отличается от fb: под алертом намеренно: там нажатие
        правит текст сообщения, здесь правит только клавиатуру — дайджест
        общий, дописывать в его конец «отмечено важной» бессмысленно.
        """
        if not highlights:
            return None
        rows = [
            [
                InlineKeyboardButton(text=f"{n} ✅ важно", callback_data=f"fbd:1:{item.id}"),
                InlineKeyboardButton(text=f"{n} ❌ нет", callback_data=f"fbd:0:{item.id}"),
            ]
            for n, (item, _, _) in enumerate(highlights, 1)
        ]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _build_parts(self, scored_items, duplicates):
        """
        Разложить новости по сообщениям. Возвращает [(текст, [новости], кнопки)].

        Одно сообщение не резиновое, поэтому раскладываем по частям, а не
        обрезаем. Каждая часть знает, какие именно новости в неё попали —
        пометить отправленным можно только то, что действительно ушло.

        Заголовок источника повторяется в каждой части, где есть его новости:
        читать «Чемпионат» без подписи, потому что она осталась в предыдущем
        сообщении, неудобно.
        """
        tz = pytz.timezone(settings.TZ)

        highlights = self._highlights(scored_items)
        # Урезаем, пока блок не влезает в свой потолок. Выброшенное не теряется:
        # оно возвращается в список по источникам ниже.
        while (
            highlights
            and sum(len(line) + 1 for line in self._highlight_block(highlights, duplicates))
            > self.HIGHLIGHT_BUDGET
        ):
            highlights = highlights[:-1]

        highlight_ids = {item.id for item, _, _ in highlights}
        block = self._highlight_block(highlights, duplicates)
        # Место под блок резервируем заранее: он уезжает в первое сообщение, и
        # без резерва оно могло бы перевалить за лимит Telegram.
        reserve = sum(len(line) + 1 for line in block)

        groups = {}
        for item, score, prefix in scored_items:
            # Вынесённое наверх не повторяем в списке по источникам: источник у
            # него подписан прямо в блоке.
            if item.id in highlight_ids:
                continue
            groups.setdefault(item.source, []).append((item, score, prefix))

        parts = []  # [[ (строка, новость|None), ... ], ...]
        current, size = [], 0

        def budget():
            return self.MESSAGE_BUDGET - (reserve if not parts else 0)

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
                if current and size + extra > budget():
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

        # Важное обязано уехать в этом же выпуске: оно не попало ни в одну
        # группу, и без своей части осталось бы непомеченным навсегда.
        if highlights and not parts:
            parts.append([])

        # Лишнее не выбрасываем: оно просто не помечается отправленным и уедет
        # следующим выпуском.
        dropped = parts[settings.MAX_DIGEST_PARTS :]
        parts = parts[: settings.MAX_DIGEST_PARTS]
        deferred = [item for part in dropped for _, item in part if item is not None]

        rendered = []
        total = len(parts)
        shown = sum(1 for part in parts for _, item in part if item is not None) + len(highlights)
        for n, part in enumerate(parts, 1):
            items = [item for _, item in part if item is not None]
            head = [f"📰 <b>{profile.text('digest_title')}</b>"]
            keyboard = None
            if n == 1:
                items = [item for item, _, _ in highlights] + items
                times = sorted(i.dt_pub_utc for i in items)
                first = f"{datetime.fromtimestamp(times[0], tz):%H:%M}"
                last = f"{datetime.fromtimestamp(times[-1], tz):%H:%M}"
                # Одна новость (или все в одну минуту) давала «(09:52 — 09:52)»
                # — формально честный диапазон нулевой длины, читающийся как
                # поломка.
                head[0] += f" ({first})" if first == last else f" ({first} — {last})"
                if block:
                    head.append("")
                    head += block
                keyboard = self._highlight_keyboard(highlights)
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
            tail.append(profile.text("hashtags"))

            text = "\n".join(head + [line for line, _ in part] + tail)
            if len(text) > self.TELEGRAM_LIMIT:
                # Досюда доходить не должно — бюджет и потолок блока считаются
                # заранее. Но отправка длинного сообщения падает, ничего не
                # помечается, и следующий выпуск собирает тот же набор: молча
                # пропустить такой случай значит остановить дайджест насовсем.
                self.log.error(
                    f"Digest part {n} is {len(text)} chars, over the Telegram limit; "
                    f"dropping {len(items)} item(s) from it to keep the digest moving"
                )
                deferred += items
                continue
            rendered.append((text, items, keyboard))
        return rendered, deferred

    def _attach_rivals(self, parts, rival_lines):
        """
        Дописать блок «У соперников» в последнюю часть, перед итоговой строкой.

        Возвращает (части, номер части с блоком или None). Не влезает в лимит
        Telegram — блок не едет и ждёт следующего выпуска: ронять из-за него
        выпуск о «Зените» нельзя.
        """
        if not parts or not rival_lines:
            return parts, None
        text, items, keyboard = parts[-1]
        lines = text.split("\n")
        tail_at = next((i for i, line in enumerate(lines) if line.startswith("📊")), len(lines))
        merged = "\n".join(lines[:tail_at] + rival_lines + [""] + lines[tail_at:])
        if len(merged) > self.TELEGRAM_LIMIT:
            self.log.info("Rival block did not fit into the last digest part; deferred")
            return parts, None
        return parts[:-1] + [(merged, items, keyboard)], len(parts) - 1

    def _still_accumulating(self, items) -> bool:
        """
        Рано ли слать: новостей меньше порога и самая старая ждёт недолго.

        Выпуск из одной новости — это не дайджест, а медленный алерт с лишней
        шапкой; таких за историю набралось 29%. Порог придерживает только
        неважное: важное уходит мгновенным алертом отдельно и дайджеста не
        ждёт.

        Вторая половина условия — страховка от «две новости висят до утра».
        Возраст считается от обнаружения, а не от публикации: ждём мы с того
        момента, как узнали.
        """
        if len(items) >= settings.DIGEST_MIN_ITEMS:
            return False
        oldest = min(i.dt_detect_utc for i in items)
        waited_h = (time.time() - oldest) / 3600
        if waited_h >= settings.DIGEST_MAX_HOLD_HOURS:
            self.log.info(
                f"Digest goes out short ({len(items)} items): the oldest has "
                f"waited {waited_h:.1f} h"
            )
            return False
        self.log.info(
            f"Digest accumulating: {len(items)} of {settings.DIGEST_MIN_ITEMS} items, "
            f"the oldest waited {waited_h:.1f} h of {settings.DIGEST_MAX_HOLD_HOURS}"
        )
        return True

    def is_night_mode(self) -> bool:
        """
        Молчит ли автодайджест прямо сейчас.

        Верхняя граница — MORNING_DIGEST_HOUR, а не захардкоженная восьмёрка:
        панель и приветствие печатают именно настройку, и при её смене они
        обещали бы одно, а дайджест делал другое.
        """
        tz = pytz.timezone(settings.TZ)
        now = datetime.now(tz)
        return self.NIGHT_STARTS_AT <= now.hour < settings.MORNING_DIGEST_HOUR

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
        async with async_session() as session:
            result = await session.execute(
                update(NewsItem).where(*stale_outside_window()).values(in_digest=True)
            )
            # Соперники (P-44) списываются тем же правилом и в той же транзакции.
            await rivals.retire_stale(session)
            await session.commit()
        retired = result.rowcount or 0
        if retired:
            self.log.info(f"Retired {retired} items that left the digest window unsent")
        return retired

    async def _pending_items(self, session=None):
        """
        Новости, которые уйдут в ближайшем выпуске.

        Отдельным методом, чтобы панель и кнопка спрашивали ровно то же, что
        возьмёт дайджест, а не повторяли его условие за ним.
        """
        stmt = select(NewsItem).where(*pending_in_window()).order_by(NewsItem.dt_pub_utc)
        if session is not None:
            return (await session.execute(stmt)).scalars().all()
        async with async_session() as own:
            return (await own.execute(stmt)).scalars().all()

    async def generate_digest(self, force: bool = False):
        """Generate and send digest."""
        async with _digest_lock:
            # Уборка идёт до проверки ночного режима: хвосты копятся круглосуточно,
            # и держать их до утра незачем.
            await self.retire_stale()

            if self.is_night_mode() and not force:
                self.log.info("Night mode (01:00-08:00) - skipping digest.")
                return DigestOutcome.NIGHT

            self.log.info("Generating digest...")
            async with async_session() as session:
                all_items = await self._pending_items(session)

                # Keep Zenit-relevant news, retire the rest in the same pass
                items = []
                for item in all_items:
                    if relevance.is_relevant(item.title):
                        items.append(item)
                    else:
                        item.in_digest = True
                await session.commit()

                if not items:
                    self.log.info("No relevant items for digest.")
                    return DigestOutcome.NOTHING

                if not force and self._still_accumulating(items):
                    return DigestOutcome.WAITING

                # Sort by importance
                scored_items = []
                for item in items:
                    score, prefix = importance.score(item.title)
                    scored_items.append((item, score, prefix))

                scored_items.sort(key=lambda x: -x[1])

                scored_items, duplicates = await dedup.collapse(scored_items, session)

                # Блок «У соперников» (P-44) едет в этом же выпуске, если есть
                # что слать о «Зените»: сам по себе выпуска он не создаёт.
                rival_rows = await rivals.pending(session)
                rival_lines, rival_cover = (
                    rivals.block(rival_rows, dedup.build_idf(await dedup.recent_titles(session)))
                    if rival_rows
                    else ([], [])
                )

                parts, deferred = self._build_parts(scored_items, duplicates)
                parts, rival_part = self._attach_rivals(parts, rival_lines)
                rivals_sent = []
                if deferred:
                    self.log.info(
                        f"{len(deferred)} items did not fit into {settings.MAX_DIGEST_PARTS} "
                        f"messages, deferred to the next run"
                    )

                # Каждая часть помечается отправленной сразу после успеха. Если
                # вторая не уйдёт, первая всё равно в канале — помечать надо ровно
                # то, что дошло, иначе следующий выпуск повторит уже показанное.
                sent_items = []
                # part_items, а не items: снаружи цикла этим именем уже назван
                # весь релевантный улов (строка выше), и после цикла оно
                # означало бы «новости последней части» — рядом с sent_items,
                # на различении которых держится инвариант «помечаем ровно то,
                # что дошло». Сегодня безвредно, но следующая правка вида
                # «пометить items» прочлась бы верно и была бы неверной.
                for n, (text, part_items, keyboard) in enumerate(parts, 1):
                    try:
                        await bot.send_message(
                            chat_id=settings.TELEGRAM_CHANNEL,
                            text=text,
                            reply_markup=keyboard,
                            disable_web_page_preview=True,
                        )
                    except Exception as e:
                        self.log.error(
                            f"Failed to send digest part {n} of {len(parts)}: "
                            f"{type(e).__name__}: {e}"
                        )
                        break
                    sent_items += part_items
                    if n - 1 == rival_part:
                        rivals_sent = rival_cover

                if not sent_items:
                    # Ничего не помечено, следующий запуск повторит эти новости.
                    return DigestOutcome.FAILED

                # Схлопнутые дубли уходят вместе со своим представителем: показывать
                # их отдельно незачем, но и перебирать вечно тоже.
                sent_ids = {item.id for item in sent_items}
                collapsed = [
                    other
                    for head_id, group in duplicates.items()
                    if head_id in sent_ids
                    for other in group
                ]
                # Соперники помечаются по той же правке: ушла их часть — и только.
                for row in rivals_sent:
                    row.in_digest = True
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
                    f"Digest sent with {len(sent_items)} relevant items "
                    f"in {len(parts)} message(s), {len(deferred)} deferred."
                )
                return DigestOutcome.SENT
