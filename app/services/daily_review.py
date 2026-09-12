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
            select(func.count()).select_from(NewsItem).where(
                NewsItem.is_strict == True,  # noqa: E712 — SQL, не Python
                NewsItem.alert_pending == False,  # noqa: E712
                NewsItem.dt_detect_utc >= start_ts, NewsItem.dt_detect_utc < end_ts))
        digested = await session.scalar(
            select(func.count()).select_from(NewsItem).where(
                NewsItem.in_digest == True,  # noqa: E712
                NewsItem.dt_detect_utc >= start_ts, NewsItem.dt_detect_utc < end_ts))
        found = await session.scalar(
            select(func.count()).select_from(NewsItem).where(
                NewsItem.dt_detect_utc >= start_ts, NewsItem.dt_detect_utc < end_ts))

    marks = feedback.count_between(start_ts, end_ts)
    return {"alerts": alerts or 0, "digested": digested or 0, "found": found or 0,
            "labeled": marks["total"], "labeled_important": marks["important"]}


def render(date: str, data: dict) -> str:
    """Карточка итогов. Цифры выше вопроса: оценивать вслепую нечего."""
    human = datetime.strptime(date, "%Y-%m-%d").strftime("%d.%m")
    lines = [
        f"🗳 <b>Итоги дня, {human}</b>",
        "",
        f"Найдено о «Зените»: {data['found']}",
        f"🔥 Срочными: {data['alerts']}",
        f"📰 В дайджестах: {data['digested']}",
    ]
    if data["labeled"]:
        lines.append(f"🏷 Оценено кнопками: {data['labeled']}"
                     f" (важными {data['labeled_important']})")
    lines += ["", "Насколько полезной была лента? <b>1</b> — мусор, <b>10</b> — отлично."]
    return "\n".join(lines)


def keyboard(date: str) -> InlineKeyboardMarkup:
    """Кнопки 1–10. Дата внутри callback_data, чтобы вчерашняя не молчала."""
    buttons = [InlineKeyboardButton(text=str(n), callback_data=f"day:{date}:{n}")
               for n in range(1, 11)]
    return InlineKeyboardMarkup(
        inline_keyboard=[buttons[i:i + ROW] for i in range(0, len(buttons), ROW)])


# ---------- хранилище ----------
#
# Строка на сутки, поэтому обновление переписывает файл целиком: за год это
# триста строк. Пишем через временный файл и os.replace — иначе падение
# посреди записи оставило бы обрезанный журнал вместо накопленного.

def _load() -> list[dict]:
    if not REVIEW_PATH.exists():
        return []
    rows = []
    for line in REVIEW_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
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


def record_card(date: str, message_id: int, data: dict) -> bool:
    """Запомнить отправленную карточку. Повторная за те же сутки заменяет старую."""
    try:
        rows = [r for r in _load() if r.get("date") != date]
        rows.append({"date": date, "message_id": message_id, "counters": data,
                     "score": None, "comment": None,
                     "sent_at": datetime.now(pytz.utc).isoformat()})
        _save(sorted(rows, key=lambda r: r.get("date", "")))
        return True
    except Exception as e:
        log.error(f"Failed to record the daily card: {type(e).__name__}: {e}")
        return False


def record_score(date: str, score: int, user_id: int) -> bool:
    """Проставить балл. Переоценка допускается — владелец вправе передумать."""
    try:
        rows = _load()
        for row in rows:
            if row.get("date") == date:
                row["score"] = score
                row["scored_by"] = user_id
                row["scored_at"] = datetime.now(pytz.utc).isoformat()
                _save(rows)
                return True
        log.error(f"Daily score for {date} has no card to attach to")
        return False
    except Exception as e:
        log.error(f"Failed to record the daily score: {type(e).__name__}: {e}")
        return False


def find_by_message(message_id: int) -> dict | None:
    """Найти карточку по сообщению, на которое ответили."""
    try:
        for row in _load():
            if row.get("message_id") == message_id:
                return row
    except Exception as e:
        log.error(f"Failed to read the daily journal: {type(e).__name__}: {e}")
    return None


def record_comment(date: str, comment: str) -> bool:
    """Дописать свободный комментарий. Он ценнее балла — называет причину."""
    try:
        rows = _load()
        for row in rows:
            if row.get("date") == date:
                row["comment"] = comment
                row["commented_at"] = datetime.now(pytz.utc).isoformat()
                _save(rows)
                return True
        return False
    except Exception as e:
        log.error(f"Failed to record the daily comment: {type(e).__name__}: {e}")
        return False


def stats() -> dict:
    """Сводка для панели: сколько оценок и какой средний балл за последнюю неделю."""
    rows = [r for r in _load() if isinstance(r.get("score"), int)]
    recent = rows[-7:]
    return {
        "total": len(rows),
        "week_avg": round(sum(r["score"] for r in recent) / len(recent), 1) if recent else None,
        "last": rows[-1] if rows else None,
    }


async def ask() -> bool:
    """
    Отправить вечерний вопрос. Возвращает, ушёл ли он.

    В пустой день не спрашиваем: если бот пролежал сутки, «как вам новости» —
    не вопрос, а шум, и ответ на него ничего не измерит.
    """
    date, start_ts, end_ts = day_bounds()
    data = await counters(start_ts, end_ts)
    if data["found"] == 0:
        log.info(f"Daily review for {date} skipped: nothing was found today")
        return False

    try:
        message = await bot.send_message(
            chat_id=settings.TELEGRAM_CHANNEL,
            text=render(date, data),
            reply_markup=keyboard(date),
            disable_web_page_preview=True,
        )
    except Exception as e:
        log.error(f"Failed to send the daily review: {type(e).__name__}: {e}")
        return False

    record_card(date, message.message_id, data)
    log.info(f"Daily review for {date} sent: {data}")
    return True
