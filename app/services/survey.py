"""
Слепая разметка P-39: владелец оценивает новость, которую выбрали не правила.

Кнопки «важно / не важно» стоят только под алертом и под «Главным», то есть
там, где правила уже сказали «важно». На уровнях 1–2 оценок нет по
построению, а модель P-17 спрашивают ровно там. Здесь владельцу по одной
выдаётся любая новость окна, без значка уровня. Первый честный результат —
не обучающая выборка, а ответ, сколько важного правила пропускают в сутки.

Почему порядок по хешу ссылки. Следующей идёт неотвеченная новость с
наименьшим `order_key(url)`. Отвеченным тогда оказывается множество
«ключ ≤ F», где F — наибольший отвеченный ключ; исключение — свежие новости с
ключом ниже F, ещё не показанные, но они и идут следующими. После разбора
хвоста каждая новость окна попадает в выборку с одной и той же вероятностью,
независимо от уровня и времени прихода. Поэтому веса не нужны:
`train_importance` и `evaluate` считают без них. Порядок — функция от данных: после перезапуска или упавшей
записи «следующей» снова окажется та же новость, флага «показано» в базе нет,
а кто попал в выборку, восстанавливается по url и версии схемы. Встроенный
`hash()` не годится — он солится в каждом процессе заново.

Почему `record_once` синхронная. Два нажатия на одной карточке обрабатываются
конкурентными задачами aiogram. Чтение журнала, проверка url и дозапись
обязаны идти без единого `await` между ними: иначе обе задачи увидят «ещё не
записано» и запишут по строке. Синхронную функцию в цикле событий никто не
прервёт; второй процесс исключён замком `data/bot.lock`.

Журнал — `survey-YYYY-MM-DD.jsonl` рядом с кнопочным `feedback-*`. Путь
строится от `feedback.FEEDBACK_DIR` в момент вызова, своей константы нет:
так его накрывает та же подмена каталога, что и кнопочный журнал. Префикс
`survey-` сортируется после `feedback-`, `feedback-recovered-` и `labeled-`,
поэтому при прогоне по `data/corpus/*.jsonl` слепая оценка побеждает и
кнопочную, и разметку чтением. Кнопочные счётчики — `feedback.stats`,
`count_between`, вечерняя карточка — такие файлы не видят по построению.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytz
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from app.core import profile
from app.core.config import settings
from app.core.constants import clip_title, escape_attr, escape_html, get_source_emoji
from app.core.database import NewsItem, async_session
from app.services import feedback, relevance

log = logging.getLogger("Survey")

# Версия схемы отбора. Схема, соль order_key и окно меняются только вместе:
# иначе в одном журнале смешаются строки двух разных выборок. Новая версия
# нужна и при пересчёте сохранённых уровней в окне, и при выкатке модели P-17 —
# уровни начнут включать её подъём.
SCHEME = "p39-v1"
# Новости с нового сервера: у них сохранённый уровень совпал с пересчитанным
# в 397 случаях из 397 (замер 11 октября). Сентябрьские строки с уровнем 0
# сюда не входят — только отдельной схемой.
WINDOW_START_UTC = datetime(2026, 10, 2, tzinfo=timezone.utc)
ORIGIN = "survey"

PREFIX = "lbl:"
# Буква в callback_data → вердикт. Пропуск («не знаю») метки не создаёт.
CODES = {"y": "important", "n": "not_important", "x": "not_zenit", "s": "skip"}
SKIP = "skip"
# Вердикт → (important, relevant). «Не про „Зенит“» — это «алерт не нужен»:
# модель P-17 работает после фильтра, и с null строка выпала бы из обучения.
LABELS = {"important": (True, True), "not_important": (False, True), "not_zenit": (False, False)}
MARKS = {"important": "✅", "not_important": "❌", "not_zenit": "🚫", "skip": "🤷"}

TITLE_LIMIT = 300

_COLUMNS = (
    NewsItem.id,
    NewsItem.url,
    NewsItem.title,
    NewsItem.source,
    NewsItem.importance_level,
    NewsItem.dt_pub_utc,
    NewsItem.dt_detect_utc,
)


@dataclass(frozen=True)
class Card:
    """
    Новость для карточки — копия нужных колонок, а не ORM-объект.

    Сессия закрывается до разбора и до любого похода в Telegram; дальше по
    коду ходит простое значение, за которым не тянется ни сессия, ни база.
    """

    id: int
    url: str
    title: str
    source: str
    level: int
    dt_pub_utc: float
    dt_detect_utc: float


def order_key(url: str) -> int:
    """Место новости в очереди. Соль — версия схемы: новая схема — новый порядок."""
    digest = hashlib.blake2b(f"{SCHEME}|{url}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def tag(url: str) -> str:
    """
    Отпечаток ссылки для кнопки, 8 hex.

    SQLite без AUTOINCREMENT отдаёт удалённый максимальный id новой новости:
    без сверки отпечатка оценка старой кнопки легла бы на чужой заголовок.
    """
    return hashlib.blake2b(url.encode("utf-8"), digest_size=4).hexdigest()


def _paths() -> list[Path]:
    return sorted(feedback.FEEDBACK_DIR.glob("survey-*.jsonl"))


def _path(day: str) -> Path:
    return feedback.FEEDBACK_DIR / f"survey-{day}.jsonl"


def answered() -> dict[str, dict]:
    """
    Всё, что уже есть в журнале: ключ — `url`, у пропуска — `skipped_url`.

    Битая строка пропускается с одним предупреждением на файл. А ошибка
    чтения самого файла бросается: пустой ответ заставил бы снова выдать уже
    оценённое и записать по нему вторую строку.

    Файл читается байтами и декодируется построчно. Обрыв записи почти
    наверняка придётся внутрь двухбайтовой кириллицы, и строгое декодирование
    всего файла сразу падало бы на нём целиком — разметка вставала бы до
    ручной правки. Битой должна оказаться одна строка, а не весь журнал.
    """
    done = {}
    for path in _paths():
        broken = 0
        for line in path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            try:
                # UnicodeDecodeError — подкласс ValueError и ловится ниже.
                row = json.loads(line.decode("utf-8"))
                key = row.get("url") or row.get("skipped_url")
            except (ValueError, AttributeError):
                broken += 1
                continue
            if not key:
                broken += 1
                continue
            done[key] = row
        if broken:
            log.warning(f"Survey: {path.name}: skipped {broken} broken line(s)")
    return done


async def next_card() -> Card | None:
    """
    Неотвеченная новость окна с наименьшим ключом или None, если всё оценено.

    Уровень, релевантность и время прихода в отбор не входят: иначе состав
    выборки зависел бы от правил, которые она и проверяет.
    """
    async with async_session() as session:
        rows = (
            await session.execute(
                select(*_COLUMNS).where(NewsItem.dt_detect_utc >= WINDOW_START_UTC.timestamp())
            )
        ).all()
    done = answered()
    fresh = [Card(*row) for row in rows if row.url not in done]
    return min(fresh, key=lambda card: order_key(card.url), default=None)


async def lookup(news_id: int) -> Card | None:
    async with async_session() as session:
        row = (await session.execute(select(*_COLUMNS).where(NewsItem.id == news_id))).first()
    return Card(*row) if row else None


def _row(card: Card, verdict: str, now: datetime) -> dict:
    """
    Строка журнала. У пропуска нет ни `url`, ни `important`.

    Загрузчики со схлопыванием по url дают такой строке уникальный ключ, и она
    не сотрёт чужую метку ни при каком порядке файлов — так однажды рубрики
    стёрли 81 метку.
    """
    row = {"source": card.source}
    if verdict == SKIP:
        row.update(skipped_url=card.url, title=card.title)
    else:
        important, relevant = LABELS[verdict]
        row.update(url=card.url, title=card.title, important=important, relevant=relevant)
    row.update(
        verdict=verdict,
        origin=ORIGIN,
        scheme=SCHEME,
        # Страта на момент сохранения, а рядом — что скажут одни правила
        # сейчас. Когда выкатят модель P-17, она не протечёт в страту.
        level=card.level,
        rules_level=relevance.calculate_importance(card.title)[0],
        detected_at=datetime.fromtimestamp(card.dt_detect_utc, timezone.utc).isoformat(),
        labeled_at=now.isoformat(),
    )
    return row


def _append(path: Path, row: dict) -> None:
    """
    Дописать строку. Если файл обрывается без перевода строки, сначала он.

    Иначе новая оценка склеилась бы с огрызком прошлой записи в одну битую
    строку и пропала бы при чтении.
    """
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with path.open("a+b") as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                line = "\n" + line
        f.write(line.encode("utf-8"))


def record_once(card: Card, verdict: str) -> str:
    """
    Записать вердикт, если по этой ссылке ещё ничего нет.

    Возвращает "written", "duplicate" или "failed" и никогда не бросает.
    Синхронная намеренно — см. docstring модуля. Журнал не читается или не
    пишется — "failed": без чтения не проверить повтор, без записи нечего
    подтверждать.
    """
    try:
        if verdict != SKIP and verdict not in LABELS:
            raise ValueError(f"unknown verdict {verdict!r}")
        if card.url in answered():
            return "duplicate"
        now = datetime.now(timezone.utc)
        feedback.FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
        _append(_path(now.strftime("%Y-%m-%d")), _row(card, verdict, now))
        return "written"
    except Exception as e:
        log.error(f"Survey: failed to record {card.url}: {type(e).__name__}: {e}", exc_info=True)
        return "failed"


def stats() -> dict:
    """
    Счётчики для панели. `rated` — строки с меткой, то есть всё, кроме пропусков.

    `important_low` — важные ниже порога алерта: ровно то, что правила
    пропускают и ради чего задумана модель P-17.
    """
    rows = list(answered().values())
    rated = [r for r in rows if isinstance(r.get("important"), bool)]
    important = [r for r in rated if r["important"]]
    return {
        "rated": len(rated),
        "important": len(important),
        "important_low": sum(
            1
            for r in important
            if isinstance(r.get("level"), int) and r["level"] < settings.ALERT_MIN_LEVEL
        ),
        "not_zenit": sum(1 for r in rated if r.get("verdict") == "not_zenit"),
        "skipped": sum(1 for r in rows if r.get("verdict") == SKIP),
    }


def _title(card: Card) -> str:
    return escape_html(clip_title(card.title, TITLE_LIMIT)).strip() or "(без заголовка)"


def render_card(card: Card, number: int) -> str:
    """
    Карточка без вердикта правил.

    Ни значка уровня, ни подписи «СРОЧНО», ни слова «Главное»: владелец судит
    заголовок, а не согласие с правилами. Поэтому здесь нет ни
    `importance_emoji`, ни `importance_label`, ни `AlertService.render`.
    Нет и «осталось N»: новости приходят весь день, и финиш отъезжал бы.
    """
    published = datetime.fromtimestamp(card.dt_pub_utc, timezone.utc).astimezone(
        pytz.timezone(settings.TZ)
    )
    return (
        f"🎯 Вслепую · №{number}\n"
        f"{get_source_emoji(card.source)} {escape_html(card.source)} · "
        f"{published:%d.%m %H:%M} · <a href='{escape_attr(card.url)}'>статья ↗</a>\n\n"
        f"<b>{_title(card)}</b>\n\n"
        f"Нужен был бы мгновенный алерт?"
    )


def render_done(card: Card, verdict: str) -> str:
    """Свёрнутая карточка: пометка и заголовок-ссылка, без кнопок."""
    return f"{MARKS[verdict]} <a href='{escape_attr(card.url)}'>{_title(card)}</a>"


def _capitalized(text: str) -> str:
    """«не про «Зенит»» → «Не про «Зенит»»: str.capitalize() опустил бы «Зенит»."""
    return text[:1].upper() + text[1:]


def card_keyboard(card: Card) -> InlineKeyboardMarkup:
    """
    Те же слова и тот же порядок, что под алертом, плюс верхний ряд.

    В callback_data только id и отпечаток ссылки: у Telegram на неё 64 байта.
    """

    def button(text: str, code: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=f"{PREFIX}{code}:{card.id}:{tag(card.url)}"
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                button("🚫 " + _capitalized(profile.text("not_about")), "x"),
                button("🤷 Не знаю", "s"),
            ],
            [button("✅ Важно", "y"), button("❌ Не важно", "n")],
        ]
    )
