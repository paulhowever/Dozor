from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from collections import Counter
from datetime import datetime
from app.core.config import settings
from app.services.parser.championat import ChampionatParser
from app.services.parser.sportexpress import SportExpressParser
from app.services.parser.sportsdaily import SportsdailyParser
from app.services.parser.sovsport import SovsportParser
from app.services.parser.sportsru import SportsRuParser
from app.services.parser.sport24 import Sport24Parser
from app.services.parser.x_collector import XParser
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


async def run_parser(parser_cls, source_name):
    parser = parser_cls()
    log.info(f"Starting poll for {source_name}")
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
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.CHAMPIONAT_INTERVAL, args=[ChampionatParser, "Championat"])
    
    if settings.ENABLE_SPORTEXPRESS:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.SPORTEXPRESS_INTERVAL, args=[SportExpressParser, "SportExpress"])
    
    if settings.ENABLE_SPORTSDAILY:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.SPORTSDAILY_INTERVAL, args=[SportsdailyParser, "Sportsdaily"])
    
    if settings.ENABLE_SOVSPORT:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.SOVSPORT_INTERVAL, args=[SovsportParser, "Sovsport"])
        
    if settings.ENABLE_SPORTSRU:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.SPORTSRU_INTERVAL, args=[SportsRuParser, "SportsRu"])

    if settings.ENABLE_SPORT24:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.SPORT24_INTERVAL, args=[Sport24Parser, "Sport24"])

    if settings.X_BEARER:
        scheduler.add_job(run_parser, "interval", next_run_time=datetime.now(), seconds=settings.X_INTERVAL, args=[XParser, "X"])

    # Regular digest (interval)
    digest_service = DigestService()
    scheduler.add_job(digest_service.generate_digest, "interval", minutes=settings.DIGEST_WINDOW_MINUTES)

    # Morning digest (cron at 08:00 MSK) - sends accumulated night news
    scheduler.add_job(
        morning_digest, 
        CronTrigger(hour=settings.MORNING_DIGEST_HOUR, minute=0, timezone=settings.TZ),
        id="morning_digest"
    )
    log.info(f"Morning digest scheduled at {settings.MORNING_DIGEST_HOUR}:00 {settings.TZ}")

    scheduler.start()

