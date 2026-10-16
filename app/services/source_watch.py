"""
Молчащий источник: личка владельцу, когда источник перестал давать новое.

10–11 октября 2026 SportsRu (весь sports.ru отвечал 502/504) и Sportsdaily
(лента замёрзла на их стороне) пролежали около 18 часов, и этого никто не
заметил. Сторожу канала хватает четырёх живых источников из шести, а счётчик
пустых опросов в планировщике видит только пустой ответ: замёрзшая лента отдаёт
27 давно виденных карточек и для него здорова.

Сигнал один на источник: «нет НОВЫХ адресов N дневных часов». Новый адрес —
свежий (без даты или моложе MAX_NEWS_AGE_HOURS) и не появлявшийся в выдаче
последние FORGET_AFTER секунд. Ночь тишину не копит: законные ночные паузы
доходят до 6–10 ч, и порог по часам будил бы каждую ночь. Порог — атрибут
SILENCE_HOURS у класса парсера; цифры, метод и оговорки — docs/BASELINE.md,
раздел «Молчащий источник».

На одну аварию — одна тревога со звуком и один беззвучный «вернулся», без
напоминаний. Пишем в служебную беседу ALERT_CHAT_ID, а если она не задана —
каждому из ADMIN_IDS в личку; без адресатов функция выключена целиком: ни
состояния, ни отправок.

Наружу отсюда не бросает ничего: сторож существует ради наблюдаемости, и уронив
из-за него опрос, мы поменяли бы тихий отказ на громкий, но настоящий. Тот же
принцип, что у heartbeat и ping.
"""

import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from datetime import time as day_time
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.config import settings

# По имени, а не через модуль: конфтест подменяет `bot` во всех модулях
# приложения падающим двойником, и тест без своего двойника не уйдёт в сеть.
from app.core.loader import bot
from app.core.utils import normalize_url
from app.services.parser.base import BaseParser

log = logging.getLogger("SourceWatch")

# Часы суток в settings.TZ, когда тишина не копится. Окно выбрано до подсчёта
# пауз, а не подобрано под данные.
NIGHT = (0, 7)

# Адрес забывается через столько секунд после ПОСЛЕДНЕГО появления в выдаче.
# Вдвое больше окна свежести. От последнего, а не от первого: вечная карточка
# без даты в замёрзшей ленте иначе через двое суток стала бы «новой» и прислала
# бы ложный «вернулся».
FORGET_AFTER = 2 * BaseParser.MAX_NEWS_AGE_HOURS * 3600

# Отсрочка после сорвавшейся отправки. Без неё постоянная ошибка — Forbidden
# от админа, не нажимавшего /start, — писала бы ERROR каждую минуту по каждому
# источнику. Хранится в памяти процесса: рестарт её сбрасывает, и это не беда.
RETRY_AFTER = 15 * 60

# Неизменившееся состояние всё равно пишется раз в столько секунд — ради
# last_seen. Замолчи все источники, файл без этого не обновлялся бы, и после
# рестарта через 48 ч замёрзшие карточки «забылись» бы — ложный «вернулся».
FLUSH_EVERY = 3600

# Пауза от этой длины по часам, закрытая новым адресом, идёт в журнал.
JOURNAL_MIN_PAUSE = 3600

# Сколько ждать Telegram на одного админа. Отправка идёт внутри опроса, до
# save_items: при зависшем Telegram опрос задержится на 10 с на каждого админа,
# а не на 60 с таймаута запроса в aiogram, и при одном админе остановка
# уложится в 20 с wait_for_jobs.
SEND_TIMEOUT = 10

PATH = Path(settings.DATA_DIR) / "source_watch.json"
JOURNAL = Path(settings.DATA_DIR) / "source_watch.jsonl"

# {источник: {"last_new_at": unix, "alarmed": unix | None, "seen": {адрес: unix}}}
# alarmed — начало тишины, о которой тревога уже доставлена; из него собирается
# текст «вернулся». Гонок нет: asyncio однопоточен, а опрос одного источника
# сам с собой не пересекается (max_instances=1).
_state: dict | None = None
_started_at: float | None = None  # первый observe этого процесса
_saved_at: float | None = None
_retry_at: dict[str, float] = {}
# Источники, за которыми этот процесс действительно следит, и те из них, что
# после старта хоть раз ответили непустой выдачей. Только память процесса:
# тревога выключенного источника иначе висела бы вечно, а простой бота
# засчитывался бы в тишину (см. _observe).
_guarded: set[str] = set()
_confirmed: set[str] = set()


def reset() -> None:
    """Забыть всё, что в памяти процесса. Для тестов: файл остаётся."""
    global _state, _started_at, _saved_at
    _state = None
    _started_at = None
    _saved_at = None
    _retry_at.clear()
    _guarded.clear()
    _confirmed.clear()


def alarmed() -> set[str]:
    """
    Источники, о чьей тишине владельцу ушла тревога, а «вернулся» — ещё нет.

    Только те, за кем этот процесс следит: их регистрирует setup_scheduler
    через watch(), ещё до первого опроса. Источник, выключенный рубильником
    или снятый с охраны после тревоги, больше не наблюдается, «вернулся» о нём
    прийти не может — и тревога висела бы вечно: ⚠️ в панели и «Молчат и» во
    всех будущих тревогах.
    """
    if not _recipients():
        return set()
    state = _ensure_loaded(time.time())
    return {
        source
        for source, entry in state.items()
        if entry["alarmed"] is not None and source in _guarded
    }


def watch(source: str, silence_hours) -> None:
    """
    Зарегистрировать источник при старте — из setup_scheduler.

    До первого опроса после рестарта панель уже должна видеть тревоги из
    файла, но только тех источников, за которыми бот следит: выключенный
    рубильником сюда не попадает, а снятый с охраны стирается. Никогда не
    бросает.
    """
    if not _recipients():
        return
    try:
        if silence_hours is None:
            _unwatch(source, time.time())
        else:
            _guarded.add(source)
    except Exception as e:
        log.error(f"{source}: регистрация в стороже не удалась: {type(e).__name__}: {e}")


def counted_hours(since: float, until: float) -> float:
    """Часы между двумя моментами за вычетом ночи NIGHT по суткам settings.TZ."""
    if until <= since:
        return 0.0
    tz = ZoneInfo(settings.TZ)
    night = 0.0
    day = datetime.fromtimestamp(since, tz).date()
    last = datetime.fromtimestamp(until, tz).date()
    while day <= last:
        lo = datetime.combine(day, day_time(NIGHT[0]), tz).timestamp()
        hi = datetime.combine(day, day_time(NIGHT[1]), tz).timestamp()
        night += max(0.0, min(hi, until) - max(lo, since))
        day += timedelta(days=1)
    return (until - since - night) / 3600


async def observe(source: str, items, silence_hours, now: float | None = None) -> None:
    """
    Учесть выдачу опроса и, если пора, написать владельцу. Никогда не бросает.

    silence_hours=None — источник не охраняется, и о нём ничего не хранится:
    если он охранялся раньше, его запись удаляется вместе с тревогой.
    """
    if not _recipients():
        return
    try:
        moment = time.time() if now is None else now
        if silence_hours is None:
            _unwatch(source, moment)
            return
        await _observe(source, items, silence_hours, moment)
    except Exception as e:
        log.error(
            f"{source}: сторож источника сломался, опрос идёт дальше: {type(e).__name__}: {e}"
        )


async def _observe(source: str, items, silence_hours: float, now: float) -> None:
    global _started_at
    state = _ensure_loaded(now)
    if _started_at is None:
        _started_at = now
    _guarded.add(source)
    if items:
        _confirmed.add(source)

    shown = {normalize_url(item[0]) for item in items}
    fresh = {normalize_url(item[0]) for item in items if _is_fresh(item[2], now)}
    changed = False

    entry = state.get(source)
    if entry is None:
        # Файла нет или источник впервые: вся выдача новая, таймер идёт от этого
        # опроса. Мёртвый с первого опроса источник поднимет тревогу по порогу.
        entry = state[source] = {"last_new_at": now, "alarmed": None, "seen": {}}
        new = set()
        changed = True
    else:
        _forget(entry["seen"], now)
        new = fresh - entry["seen"].keys()

    # Сначала выдача вливается в память и таймер, потом считается тишина. Иначе
    # первый опрос после простоя бота поднял бы тревогу о тишине, которую сам
    # же и прерывает.
    for url in shown:
        entry["seen"][url] = now
    if new:
        _pause_closed(source, entry["last_new_at"], now)
        entry["last_new_at"] = now
        changed = True

    # Возврат: тревога доставлена, и с тех пор пришло новое. Условие по
    # last_new_at, а не по «новое в этом опросе»: сорвавшийся «вернулся»
    # повторится и без следующего нового адреса.
    if (
        entry["alarmed"] is not None
        and entry["last_new_at"] > entry["alarmed"]
        and now >= _retry_at.get(source, 0)
    ):
        since = entry["alarmed"]
        if await _notify(_back_text(source, since, now), silent=True):
            entry["alarmed"] = None
            changed = True
            _journal(
                {
                    "event": "back",
                    "source": source,
                    "since": _iso(since),
                    "at": _iso(now),
                    "hours": round((now - since) / 3600, 2),
                }
            )
        else:
            _retry_at[source] = now + RETRY_AFTER

    since = entry["last_new_at"]
    # Простой бота — не наблюдение. Пока после старта не было ни одного
    # непустого ответа, отсчёт идёт от старта: иначе разовый 502 на первом
    # опросе после выкатки засчитал бы весь простой в тишину и сразу поднял
    # тревогу. Непустой ответ, где всё уже виденное, — наблюдение, что нового
    # не было и за простой: тогда отсчёт от последнего нового, как обычно.
    start = since if source in _confirmed else max(since, _started_at)
    counted = counted_hours(start, now)
    if entry["alarmed"] is None and counted >= silence_hours and now >= _retry_at.get(source, 0):
        text = _alarm_text(source, since, counted, items, now, state)
        # Отметка только после доставки: недоставленная тревога, помеченная
        # отправленной, не пришла бы уже никогда.
        if await _notify(text, silent=False):
            entry["alarmed"] = since
            changed = True
            _journal(
                {
                    "event": "alarm",
                    "source": source,
                    "since": _iso(since),
                    "at": _iso(now),
                    "hours": round((now - since) / 3600, 2),
                    "counted": round(counted, 2),
                    "empty": not items,
                }
            )
        else:
            _retry_at[source] = now + RETRY_AFTER

    if changed or now - _saved_at >= FLUSH_EVERY:
        _save(now)


def _is_fresh(dt, now: float) -> bool:
    """
    То же правило, по которому пишется корпус и отсекает is_news_too_old.

    Без даты — свежий: так приходят карточки Sovsport. Наивный dt — UTC.
    """
    if dt is None:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() >= now - BaseParser.MAX_NEWS_AGE_HOURS * 3600


def _forget(seen: dict, now: float) -> None:
    for url in [url for url, last in seen.items() if now - last > FORGET_AFTER]:
        del seen[url]


def _alarm_text(source: str, since: float, counted: float, items, now: float, state: dict) -> str:
    """
    Причина — по последнему опросу. При чередовании ответов у Sportsdaily она
    может сказать «пусто», хотя соседний опрос отдал замёрзшую ленту; для
    решения «идти смотреть» этого хватает.
    """
    text = (
        f"{source} молчит: нового нет с {_when(since)} — "
        f"{_hours(now - since)} ч по часам, {counted:.0f} ч без ночи. "
    )
    if items:
        text += (
            f"Лента отвечает ({len(items)} {_materials(len(items))}), "
            f"но все уже виденные — похоже, замёрзла у них. "
        )
    else:
        text += (
            "Последний опрос не вернул ни одного материала — ошибка ответа "
            "или сломанная вёрстка, подробности в docker compose logs. "
        )
    text += "Напишу, когда появится новое."
    others = [
        (name, entry["alarmed"])
        for name, entry in sorted(state.items())
        if name != source and entry["alarmed"] is not None and name in _guarded
    ]
    if others:
        named = ", ".join(f"{name} (с {_when(start, now)})" for name, start in others)
        text += (
            f"\nМолчат и: {named}. Если молчат почти все — вероятнее, дело в "
            f"нашем сервере, а не в сайтах."
        )
    return text


def _back_text(source: str, since: float, now: float) -> str:
    return (
        f"{source} вернулся: первый новый материал после тишины с {_when(since)} "
        f"({_hours(now - since)} ч)."
    )


def _when(moment: float, today: float | None = None) -> str:
    """«10.10 23:30»; с today — только время, если день тот же."""
    tz = ZoneInfo(settings.TZ)
    at = datetime.fromtimestamp(moment, tz)
    if today is not None and at.date() == datetime.fromtimestamp(today, tz).date():
        return at.strftime("%H:%M")
    return at.strftime("%d.%m %H:%M")


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.0f}"


def _materials(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "материал"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "материала"
    return "материалов"


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, ZoneInfo(settings.TZ)).isoformat(timespec="seconds")


def _recipients() -> list[int]:
    """
    Беседа ALERT_CHAT_ID, если задана, иначе каждый из ADMIN_IDS. Пустой
    список выключает сторожа целиком: ни состояния, ни отправок.
    """
    if settings.ALERT_CHAT_ID:
        return [settings.ALERT_CHAT_ID]
    return list(settings.ADMIN_IDS)


async def _notify(text: str, silent: bool) -> bool:
    """
    Написать каждому админу. Удача — дошло хотя бы до одного.

    parse_mode=None указан явно: у бота по умолчанию HTML (app/core/loader.py),
    и `<` или `&` в тексте превратили бы отправку в постоянную ошибку.

    Приставку от текста отделяет код, а не настройка: python-dotenv срезает
    хвостовой пробел у значения без кавычек, и «[ТЕСТ] » из .env.dev приходит
    как «[ТЕСТ]».
    """
    prefix = settings.NOTICE_PREFIX.strip()
    body = f"{prefix} {text}" if prefix else text
    delivered = False
    for admin in _recipients():
        try:
            await bot.send_message(
                admin,
                body,
                parse_mode=None,
                disable_web_page_preview=True,
                disable_notification=silent,
                request_timeout=SEND_TIMEOUT,
            )
            delivered = True
        except Exception as e:
            log.error(
                f"Не удалось написать админу {admin} о молчащем источнике: {type(e).__name__}: {e}"
            )
    return delivered


def _pause_closed(source: str, since: float, now: float) -> None:
    """
    Записать паузу, которую закрыл новый адрес, — для пересчёта порогов.

    Замер держался на часах, восстановленных по порядку строк корпуса: это
    оценка снизу, ночью она отстаёт до полутора часов, а логи docker
    ротируются. Журнал даёт точные моменты обнаружения.

    restart_inside — процесс стартовал внутри паузы или в её начале. Начало
    такой паузы — не момент обнаружения, а первый опрос после простоя, и при
    пересчёте она исключается.
    """
    if now - since < JOURNAL_MIN_PAUSE:
        return
    _journal(
        {
            "event": "pause",
            "source": source,
            "from": _iso(since),
            "to": _iso(now),
            "hours": round((now - since) / 3600, 2),
            "counted": round(counted_hours(since, now), 2),
            "restart_inside": _started_at is not None and since <= _started_at,
        }
    )


def _journal(row: dict) -> None:
    """Дописать строку журнала. Сбой журнала не трогает ни таймеры, ни отправку."""
    try:
        JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        with JOURNAL.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning(f"Журнал пауз не записан: {type(e).__name__}: {e}")


def _unwatch(source: str, now: float) -> None:
    """Снятый с охраны источник: стереть запись вместе с тревогой."""
    _guarded.discard(source)
    state = _ensure_loaded(now)
    if source in state:
        del state[source]
        _save(now)


def _ensure_loaded(now: float) -> dict:
    global _state, _saved_at
    if _state is None:
        _state = _load(now)
        _saved_at = now
    return _state


def _load(now: float) -> dict:
    """
    Состояние из файла. Нет файла — пустое молча, битый — пустое с WARNING.

    Худший исход битого файла — повторная тревога или пропущенный «вернулся»:
    таймеры начинаются заново.
    """
    try:
        raw = PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning(f"Состояние {PATH} не читается, начинаю с нуля: {type(e).__name__}: {e}")
        return {}
    try:
        state = {}
        for source, entry in json.loads(raw).items():
            alarmed_at = entry.get("alarmed")
            state[source] = {
                "last_new_at": float(entry["last_new_at"]),
                "alarmed": None if alarmed_at is None else float(alarmed_at),
                "seen": {str(url): float(last) for url, last in entry["seen"].items()},
            }
            _forget(state[source]["seen"], now)
        return state
    except Exception as e:
        log.warning(f"Состояние {PATH} битое, начинаю с нуля: {type(e).__name__}: {e}")
        return {}


def _save(now: float) -> None:
    """
    Записать состояние целиком.

    Через уникальный временный файл и os.replace — тот же приём, что в
    heartbeat._touch: прерванная запись не оставит огрызок на месте файла.
    """
    global _saved_at
    for entry in _state.values():
        _forget(entry["seen"], now)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(PATH.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(_state, ensure_ascii=False))
        os.replace(tmp, PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _saved_at = now
