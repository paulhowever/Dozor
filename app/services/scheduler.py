from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import asyncio
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
from app.core.config import settings
from app.services.parser.championat import ChampionatParser
from app.services.parser.sportexpress import SportExpressParser
from app.services.parser.sportsdaily import SportsdailyParser
from app.services.parser.sovsport import SovsportParser
from app.services.parser.sportsru import SportsRuParser
from app.services.parser.sport24 import Sport24Parser
from app.services.parser.x_collector import XParser
from app.services.alerts import alert_service
from app.services import daily_review
from app.services.digest import DigestService
import logging

# coalesce: если бот стоял, не догонять пропущенные запуски пачкой — хватит
#   одного, новости всё равно берутся из свежей выдачи источника.
# misfire_grace_time: запуск, опоздавший больше чем на это, отменяется, а не
#   выполняется невпопад.
# max_instances: два одновременных опроса одного источника ловили бы друг у
#   друга дубликаты; по умолчанию APScheduler молча пропускал такой запуск,
#   теперь это хотя бы видно в логах как предупреждение библиотеки.
scheduler = AsyncIOScheduler(
    timezone=settings.TZ,
    job_defaults={"coalesce": True, "misfire_grace_time": 30, "max_instances": 1},
)
log = logging.getLogger("Scheduler")

# Consecutive polls that returned nothing, per source. A working source always
# returns something (its listing page is never empty), so a growing counter here
# means the source is broken — a dead feed URL, a 403, changed markup. Without
# this a source can stay silent for months and look exactly like quiet news.
_empty_polls = Counter()

# How many empty polls in a row before we shout about it.
EMPTY_POLL_THRESHOLD = 5


def source_health() -> dict:
    """Sources that returned nothing recently, as {source: consecutive empty polls}."""
    return {source: n for source, n in _empty_polls.items() if n}


# Опросы, выполняющиеся прямо сейчас. Нужны при остановке: у AsyncIOScheduler
# shutdown(wait=True) — пустышка, в исходниках APScheduler так и написано
# («There is no way to honor wait=True without converting this method into a
# coroutine method»), и вместо ожидания он ОТМЕНЯЕТ корутину. А отмена опасна
# в конкретном месте: save_items сначала коммитит новости, и только потом, уже
# вне сессии, рассылает алерты. Отмена между этими шагами оставляет новость с
# непогашенным долгом alert_pending. Насмерть это больше не теряется — долг
# заберёт джоба повтора, — но алерт придёт позже, а то и вовсе спишется как
# просроченный, так что дождаться дешевле.
_running_polls = set()


async def wait_for_polls(timeout: float = 20.0):
    """Дождаться опросов, начатых до остановки. По таймауту — сдаться."""
    pending = set(_running_polls)
    if not pending:
        return
    log.info(f"Waiting for {len(pending)} poll(s) in flight...")
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if still_running:
        log.warning(f"{len(still_running)} poll(s) did not finish in {timeout}s, dropping them")


async def run_parser(parser_cls, source_name):
    task = asyncio.current_task()
    if task is not None:
        _running_polls.add(task)
    try:
        await _poll_and_save(parser_cls, source_name)
    finally:
        _running_polls.discard(task)


async def _poll_and_save(parser_cls, source_name):
    parser = parser_cls()
    # 6 источников раз в минуту — 8600 строк в сутки ни о чём.
    # Живость видна по сохранённым новостям и по /admin, а поломка —
    # по счётчику пустых опросов.
    log.debug(f"Starting poll for {source_name}")
    items = await parser.poll()

    if items:
        missed = _empty_polls.pop(source_name, 0)
        if missed >= EMPTY_POLL_THRESHOLD:
            log.info(f"{source_name} is back: got {len(items)} items after {missed} empty polls")
    else:
        _empty_polls[source_name] += 1
        missed = _empty_polls[source_name]
        # Shout at the threshold, then once per threshold, so logs stay readable.
        if missed >= EMPTY_POLL_THRESHOLD and missed % EMPTY_POLL_THRESHOLD == 0:
            log.error(
                f"{source_name} returned nothing {missed} polls in a row — "
                f"the source is most likely broken (dead URL, 403 or changed markup)"
            )

    await parser.save_items(source_name, items)

async def morning_digest():
    """Send accumulated night digest at 08:00"""
    log.info("Morning digest triggered (08:00)")
    service = DigestService()
    await service.generate_digest(force=True)

def setup_scheduler():
    # Parsers (interval-based)
    if settings.ENABLE_CHAMPIONAT:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.CHAMPIONAT_INTERVAL, args=[ChampionatParser, "Championat"])
    
    if settings.ENABLE_SPORTEXPRESS:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.SPORTEXPRESS_INTERVAL, args=[SportExpressParser, "SportExpress"])
    
    if settings.ENABLE_SPORTSDAILY:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.SPORTSDAILY_INTERVAL, args=[SportsdailyParser, "Sportsdaily"])
    
    if settings.ENABLE_SOVSPORT:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.SOVSPORT_INTERVAL, args=[SovsportParser, "Sovsport"])
        
    if settings.ENABLE_SPORTSRU:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.SPORTSRU_INTERVAL, args=[SportsRuParser, "SportsRu"])

    if settings.ENABLE_SPORT24:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.SPORT24_INTERVAL, args=[Sport24Parser, "Sport24"])

    if settings.X_BEARER:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(ZoneInfo(settings.TZ)), seconds=settings.X_INTERVAL, args=[XParser, "X"])

    # Досылка сорвавшихся алертов. Отдельной джобой, а не внутри опроса:
    # долг мог остаться после падения процесса между коммитом и отправкой, и
    # тогда его некому забрать — опрос про ту новость уже не вспомнит.
    scheduler.add_job(
        alert_service.retry_pending, "interval",
        minutes=settings.ALERT_RETRY_INTERVAL_MINUTES, id="alert_retry")

    # Regular digest (interval)
    digest_service = DigestService()
    scheduler.add_job(digest_service.generate_digest, "interval", minutes=settings.DIGEST_WINDOW_MINUTES)

    # Вечерний вопрос владельцу. Пропущенный запуск не догоняется: спросить
    # «как сегодня новости» в три часа ночи — не то же самое, что в десять
    # вечера, а misfire_grace_time у джоб как раз 30 секунд.
    scheduler.add_job(
        daily_review.ask,
        CronTrigger(hour=settings.DAILY_REVIEW_HOUR, minute=0, timezone=settings.TZ),
        id="daily_review")
    log.info(f"Daily review scheduled at {settings.DAILY_REVIEW_HOUR}:00 {settings.TZ}")

    # Morning digest (cron at 08:00 MSK) - sends accumulated night news
    scheduler.add_job(
        morning_digest, 
        CronTrigger(hour=settings.MORNING_DIGEST_HOUR, minute=0, timezone=settings.TZ),
        id="morning_digest"
    )
    log.info(f"Morning digest scheduled at {settings.MORNING_DIGEST_HOUR}:00 {settings.TZ}")

    scheduler.start()

