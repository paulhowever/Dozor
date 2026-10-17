"""
Вечерний вопрос владельцу: как сегодня отработала лента.

Зачем он, если под каждым алертом уже есть кнопки «важно / не важно». Те
кнопки отвечают про отдельную новость и копят обучающую выборку для P-17. Этот
опрос отвечает про день целиком: не «правильно ли размечена вот эта строка», а
«стало ли лучше после правки словаря». Такую величину по отдельным нажатиям не
собрать — она про впечатление, и спросить о ней можно только прямо.

Почему оценка идёт вместе со счётчиками дня. Балл сам по себе нечитаем: «7» при
четырёх алертах и «7» при пятнадцати — разные утверждения, а через месяц
вспомнить, какой был день, неоткуда. Поэтому в строку кладутся и оценка, и то,
из чего она сложилась; тогда её можно сопоставлять с правками фильтров.

Шкала десятибалльная — так попросил владелец. Для одного оценивающего она
шумновата (люди не различают 6 и 7 устойчиво), поэтому смотреть на неё стоит
как на тренд, а не на абсолют. Свободный комментарий рядом ценнее балла: он
называет причину, а балл только её итог.
"""

import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta

import pytz
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select

from app.core import profile
from app.core.config import settings
from app.core.database import NewsItem, async_session
from app.core.loader import bot
from app.services import feedback

log = logging.getLogger("DailyReview")

REVIEW_PATH = feedback.FEEDBACK_DIR / "daily-review.jsonl"

# Десять кнопок в один ряд Telegram сожмёт в нечитаемую полоску.
ROW = 5


def _tz():
    return pytz.timezone(settings.TZ)


def day_bounds(now: float | None = None) -> tuple[str, float, float]:
    """
    Границы текущих местных суток: (дата, начало, конец) в unix-времени.

    Местных, а не UTC: «сегодня» для владельца — это московское сегодня, и
    вечерний опрос в 22:00 иначе подводил бы итог не тому дню.
    """
    tz = _tz()
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    start = tz.localize(datetime(moment.year, moment.month, moment.day))
    return moment.strftime("%Y-%m-%d"), start.timestamp(), (start + timedelta(days=1)).timestamp()


# Сколько часов после назначенного времени карточка ещё имеет смысл. Мак спит
# по пятнадцать минут из шестнадцати, и вечер он может проспать целиком —
# тогда карточка уйдёт утром. Но подводить итог позапрошлого дня уже незачем:
# оценивать его задним числом некому, а канал засорится.
MAX_LATE_HOURS = 14

# Сутки, чья карточка ДОШЛА до канала, но её не удалось записать в журнал.
#
# `due_day` решает «слать ли» по отсутствию строки в журнале, поэтому без этой
# памяти провал записи превращался в рассылку: карточка уходила заново каждые
# двадцать минут всё окно опоздания — до сорока двух штук в канале. Тот же
# класс, что инвариант про долг по алерту: нельзя решать о повторе по
# отсутствию записи об успехе, если сама попытка нигде не отмечена.
#
# Память процесса, не файл: рестарт её обнуляет, и карточка уйдёт ещё раз. Одна
# лишняя после перезапуска лучше, чем ни одной из-за строки в файле, которую
# некому вычистить.
_undeliverable: set[str] = set()


def due_day(now: float | None = None) -> str | None:
    """
    За какие сутки карточки ещё нет. None — значит слать нечего.

    Крон ловил момент, и на спящем маке момента не было: 13 сентября джоба была
    должна в 22:00:00, процесс получил управление в 22:01:13, и
    misfire_grace_time в тридцать секунд её снял. За двое суток карточка не
    ушла ни разу.

    Проверять надо не «наступило ли 22:00», а «подведены ли итоги». Тогда
    пропущенный вечер догоняется первым же пробуждением, а не пропадает.
    """
    moment = datetime.fromtimestamp(now if now is not None else time.time(), _tz())
    # Если час ещё не наступил, кандидат — вчерашние сутки: вечер мог быть проспан.
    day = (
        moment.date()
        if moment.hour >= settings.DAILY_REVIEW_HOUR
        else moment.date() - timedelta(days=1)
    )
    date = day.strftime("%Y-%m-%d")

    due_at = _tz().localize(datetime(day.year, day.month, day.day, settings.DAILY_REVIEW_HOUR))
    if (moment - due_at).total_seconds() > MAX_LATE_HOURS * 3600:
        return None
    if date in _undeliverable:
        return None
    return None if find_by_date(date) else date


async def counters(start_ts: float, end_ts: float) -> dict:
    """
    Чем сегодня был занят бот. Числа, к которым привязывается оценка.

    «Срочных» считается по непогашенному долгу: алерт ушёл, если новость важная
    и долга по ней не осталось. Единственный случай, когда это завышает, —
    холодный старт на пустой базе: там долг не ставится вовсе, хотя и алертов
    не было. Бывает раз за жизнь базы.
    """
    async with async_session() as session:
        alerts = await session.scalar(
            select(func.count())
            .select_from(NewsItem)
            .where(
                NewsItem.is_strict == True,  # noqa: E712 — SQL, не Python
                NewsItem.alert_pending == False,  # noqa: E712
                NewsItem.dt_detect_utc >= start_ts,
                NewsItem.dt_detect_utc < end_ts,
            )
        )
        digested = await session.scalar(
            select(func.count())
            .select_from(NewsItem)
            .where(
                NewsItem.in_digest == True,  # noqa: E712
                NewsItem.dt_detect_utc >= start_ts,
                NewsItem.dt_detect_utc < end_ts,
            )
        )
        found = await session.scalar(
            select(func.count())
            .select_from(NewsItem)
            .where(NewsItem.dt_detect_utc >= start_ts, NewsItem.dt_detect_utc < end_ts)
        )

    marks = feedback.count_between(start_ts, end_ts)
    return {
        "alerts": alerts or 0,
        "digested": digested or 0,
        "found": found or 0,
        "labeled": marks["total"],
        "labeled_important": marks["important"],
    }


def render(date: str, data: dict) -> str:
    """
    Карточка итогов. Цифры выше вопроса: оценивать вслепую нечего.

    Поля читаются через get: карточку перерисовывают из журнала при нажатии
    балла, а строка там могла быть записана прежней версией кода. Падать на
    отсутствующем ключе значило бы молча не обновить сообщение.
    """
    human = datetime.strptime(date, "%Y-%m-%d").strftime("%d.%m")
    lines = [
        f"🗳 <b>Итоги дня, {human}</b>",
        "",
        f"Найдено {profile.text('about')}: {data.get('found', 0)}",
        f"🔥 Срочными: {data.get('alerts', 0)}",
        f"📰 В дайджестах: {data.get('digested', 0)}",
    ]
    if data.get("labeled"):
        lines.append(
            f"🏷 Оценено кнопками: {data['labeled']} (важными {data.get('labeled_important', 0)})"
        )
    lines += ["", "Насколько полезной была лента? <b>1</b> — мусор, <b>10</b> — отлично."]
    return "\n".join(lines)


def keyboard(date: str) -> InlineKeyboardMarkup:
    """Кнопки 1–10. Дата внутри callback_data, чтобы вчерашняя не молчала."""
    buttons = [
        InlineKeyboardButton(text=str(n), callback_data=f"day:{date}:{n}") for n in range(1, 11)
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[buttons[i : i + ROW] for i in range(0, len(buttons), ROW)]
    )


# ---------- хранилище ----------
#
# Строка на сутки, поэтому обновление переписывает файл целиком: за год это
# триста строк. Пишем через временный файл и os.replace — иначе падение
# посреди записи оставило бы обрезанный журнал вместо накопленного.


def _load() -> list[dict]:
    """
    Журнал оценок. Битая строка пропускается, а не роняет чтение.

    Строка читается тремя путями, и один из них — админ-панель
    (`admin.py:105` зовёт `stats()`). Прерванная запись оставляет огрызок, и
    без этой защиты он гасил ВСЮ панель, включая строки о здоровье
    источников, — то есть инструмент разбора поломки ломался именно тогда,
    когда нужен. Пропуск одной строки теряет одну оценку; падение теряет
    панель целиком.
    """
    if not REVIEW_PATH.exists():
        return []
    rows = []
    for number, line in enumerate(REVIEW_PATH.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as e:
            log.warning(f"Строка {number} журнала оценок не разобрана, пропущена: {e}")
    return rows


def _save(rows: list[dict]):
    REVIEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=REVIEW_PATH.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, REVIEW_PATH)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def record_card(date: str, message_id: int, chat_id=None, data: dict = None) -> bool:
    """
    Запомнить отправленную карточку. Повторная за те же сутки заменяет старую.

    Ответы владельца при замене переносятся. Раньше новая строка приходила с
    пустыми score и comment, и вторая карточка — после рестарта, второго
    экземпляра бота или ручной отправки — молча стирала уже поставленную
    оценку. Потерять ответ владельца хуже, чем показать карточку дважды.
    """
    try:
        rows = _load()
        previous = next((r for r in rows if r.get("date") == date), None)
        rows = [r for r in rows if r.get("date") != date]
        card = {
            "date": date,
            "message_id": message_id,
            "chat_id": chat_id,
            "counters": data or {},
            "score": None,
            "comments": [],
            "sent_at": datetime.now(pytz.utc).isoformat(),
        }
        if previous:
            for field in ("score", "scored_at", "comments", "commented_at"):
                if previous.get(field) not in (None, []):
                    card[field] = previous[field]
            log.info(f"Daily card for {date} replaced; the owner's answers were carried over")
        rows.append(card)
        _save(sorted(rows, key=lambda r: r.get("date", "")))
        return True
    except Exception as e:
        log.error(f"Failed to record the daily card: {type(e).__name__}: {e}", exc_info=True)
        return False


def record_score(date: str, score: int, user_id: int) -> bool:
    """Проставить балл. Переоценка допускается — владелец вправе передумать."""
    try:
        rows = _load()
        for row in rows:
            if row.get("date") == date:
                row["score"] = score
                row["scored_at"] = datetime.now(pytz.utc).isoformat()
                _save(rows)
                return True
        log.error(f"Daily score for {date} has no card to attach to")
        return False
    except Exception as e:
        log.error(f"Failed to record the daily score: {type(e).__name__}: {e}", exc_info=True)
        return False


def find_by_date(date: str) -> dict | None:
    """Карточка за конкретные сутки."""
    try:
        for row in _load():
            if row.get("date") == date:
                return row
    except Exception as e:
        log.error(f"Failed to read the daily journal: {type(e).__name__}: {e}", exc_info=True)
    return None


def find_by_message(message_id: int) -> dict | None:
    """Найти карточку по сообщению, на которое ответили."""
    try:
        for row in _load():
            if row.get("message_id") == message_id:
                return row
    except Exception as e:
        log.error(f"Failed to read the daily journal: {type(e).__name__}: {e}", exc_info=True)
    return None


def record_comment(date: str, comment: str) -> bool:
    """
    Дописать свободный комментарий. Он ценнее балла — называет причину.

    Комментарии копятся списком, а не лежат в одном поле: второй ответ на
    карточку затирал первый молча, и владелец, дописавший мысль, терял
    предыдущую.
    """
    try:
        rows = _load()
        for row in rows:
            if row.get("date") == date:
                row.setdefault("comments", [])
                row["comments"].append(comment)
                row["commented_at"] = datetime.now(pytz.utc).isoformat()
                _save(rows)
                return True
        log.error(f"Daily comment for {date} has no card to attach to")
        return False
    except Exception as e:
        log.error(f"Failed to record the daily comment: {type(e).__name__}: {e}", exc_info=True)
        return False


def stats(now: float | None = None) -> dict:
    """
    Сводка для панели.

    Среднее считается по последним семи КАЛЕНДАРНЫМ дням, а не по последним
    семи оценкам. Прежняя версия брала rows[-7:], и если владелец отвечал раз
    в неделю, подпись «за неделю» накрывала два месяца.
    """
    rows = [r for r in _load() if isinstance(r.get("score"), int)]
    today, _, _ = day_bounds(now)
    edge = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")
    recent = [r for r in rows if r.get("date", "") >= edge]
    return {
        "total": len(rows),
        "week_avg": round(sum(r["score"] for r in recent) / len(recent), 1) if recent else None,
        "week_days": len(recent),
        "last": rows[-1] if rows else None,
    }


def render_empty_day(date: str) -> str:
    """
    Текст на сутки, в которые не нашлось ни одной новости.

    Это не тихий день, а перечень аварий: замолчали все источники, база открыта
    только на чтение, диск полон. Прежде карточка в таком случае не
    отправлялась вовсе, и здоровая суббота выглядела ровно как мёртвый бот.

    Имена молчащих источников — из двух сигналов, как у sick_sources(): счётчик
    пустых опросов и тревоги source_watch. Замёрзшая лента пустых опросов не
    даёт вовсе, и по одному счётчику карточка говорила «Источники отвечают»
    ровно тогда, когда дело в них — 11 октября так лежал Sportsdaily. Без имён
    владелец узнаёт «что-то не так», но не узнаёт что, и идёт читать логи
    вместо того, чтобы чинить.
    """
    # Импорт внутри функции: scheduler тянет за собой все шесть парсеров, а
    # daily_review импортируется из admin, и на верхнем уровне это дало бы
    # импортный цикл.
    from app.services import source_watch
    from app.services.scheduler import source_health

    day = datetime.strptime(date, "%Y-%m-%d").strftime("%d.%m")
    lines = [f"⚠️ <b>За {day} не найдено ни одной новости</b>", ""]

    silent = source_health()
    frozen = sorted(source_watch.alarmed() - silent.keys())
    if silent or frozen:
        lines.append("Молчат:")
        for name, misses in sorted(silent.items(), key=lambda kv: -kv[1]):
            lines.append(f"  • {name} — {misses} пустых опросов подряд")
        for name in frozen:
            lines.append(f"  • {name} — не даёт нового, тревога ушла в личку")
    else:
        lines.append("Источники отвечают — значит дело не в них.")
    lines += [
        "",
        "<i>Пустые сутки — это обычно поломка, а не тихий день. Стоит заглянуть в логи.</i>",
    ]
    return "\n".join(lines)


async def ask_if_due(now: float | None = None) -> bool:
    """
    Спросить, если за какие-то сутки итогов ещё нет. Зовётся по интервалу.

    Раньше здесь стоял крон на 22:00, и он ни разу не сработал: мак просыпается
    на минуту из шестнадцати, и попасть в тридцатисекундное окно допуска ему не
    удалось ни в один из двух вечеров.
    """
    date = due_day(now)
    if date is None:
        return False
    return await ask(for_date=date, now=now)


async def ask(for_date: str | None = None, now: float | None = None) -> bool:
    """
    Отправить вечерний вопрос. Возвращает, ушёл ли он.

    В пустой день не спрашиваем: если бот пролежал сутки, «как вам новости» —
    не вопрос, а шум, и ответ на него ничего не измерит.
    """
    if for_date is None:
        date, start_ts, end_ts = day_bounds(now)
    else:
        # Догоняем пропущенный вечер: границы берём у ТЕХ суток, а не у текущих.
        date = for_date
        tz = _tz()
        day = datetime.strptime(for_date, "%Y-%m-%d")
        start = tz.localize(datetime(day.year, day.month, day.day))
        start_ts, end_ts = start.timestamp(), (start + timedelta(days=1)).timestamp()
    data = await counters(start_ts, end_ts)
    empty_day = data["found"] == 0

    try:
        message = await bot.send_message(
            chat_id=settings.TELEGRAM_CHANNEL,
            text=render_empty_day(date) if empty_day else render(date, data),
            # У предупреждения шкалы нет: просить оценить по десятибалльной
            # день, в который новостей не было, — значит предложить оценить
            # аварию и испортить выборку, по которой считается среднее.
            reply_markup=None if empty_day else keyboard(date),
            disable_web_page_preview=True,
        )
    except Exception as e:
        log.error(f"Failed to send the daily review: {type(e).__name__}: {e}", exc_info=True)
        return False

    # Исход записи проверяем: без строки в журнале карточка висит в канале с
    # живой клавиатурой, но нажатие отвечает «не удалось записать», а ответ
    # комментарием молча уходит в никуда.
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if not record_card(date, message.message_id, chat_id, data):
        # Карточка уже в канале. Больше её за эти сутки не предлагать: строки в
        # журнале нет, и без отметки due_day слал бы её снова каждую проверку.
        _undeliverable.add(date)
        log.error(
            f"Daily review for {date} reached the channel but was not journalled; "
            f"the owner's answers to it cannot be recorded. No further attempts today"
        )
        return False
    log.info(f"Daily review for {date} sent: {data}")
    return True
