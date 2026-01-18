from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.core.config import settings
from app.services.parser.championat import ChampionatParser
from app.services.parser.sportexpress import SportExpressParser
from app.services.parser.sportsdaily import SportsdailyParser
from app.services.parser.sovsport import SovsportParser
from app.services.parser.x_collector import XParser
from app.services.digest import DigestService
import logging

scheduler = AsyncIOScheduler(timezone=settings.TZ)
log = logging.getLogger("Scheduler")

async def run_parser(parser_cls, source_name):
    parser = parser_cls()
    log.info(f"Starting poll for {source_name}")
    items = await parser.poll()
    await parser.save_items(source_name, items)

async def morning_digest():
    """Send accumulated night digest at 08:00"""
    log.info("Morning digest triggered (08:00)")
    service = DigestService()
    await service.generate_digest(force=True)

def setup_scheduler():
    # Parsers (interval-based)
    if settings.ENABLE_CHAMPIONAT:
        scheduler.add_job(run_parser, "interval", seconds=settings.CHAMPIONAT_INTERVAL, args=[ChampionatParser, "Championat"])
    
    if settings.ENABLE_SPORTEXPRESS:
        scheduler.add_job(run_parser, "interval", seconds=settings.SPORTEXPRESS_INTERVAL, args=[SportExpressParser, "SportExpress"])
    
    if settings.ENABLE_SPORTSDAILY:
        scheduler.add_job(run_parser, "interval", seconds=settings.SPORTSDAILY_INTERVAL, args=[SportsdailyParser, "Sportsdaily"])
    
    if settings.ENABLE_SOVSPORT:
        scheduler.add_job(run_parser, "interval", seconds=settings.SOVSPORT_INTERVAL, args=[SovsportParser, "Sovsport"])
        
    if settings.X_BEARER:
        scheduler.add_job(run_parser, "interval", seconds=settings.X_INTERVAL, args=[XParser, "X"])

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

