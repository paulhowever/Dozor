import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler
from app.core.config import settings
from app.core.loader import bot, dp
from app.core.database import init_db, engine
from app.services.scheduler import setup_scheduler, scheduler
from app.bot.handlers import admin, start
from app.core.server import start_server


def setup_logging():
    """Configure logging with rotation and console output."""
    log_dir = settings.LOG_DIR
    os.makedirs(log_dir, exist_ok=True)

    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # Root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(settings.LOG_LEVEL)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(console_handler)

    # File handler with rotation (max 5MB, keep 3 backups)
    file_handler = RotatingFileHandler(
        filename=os.path.join(log_dir, "zenit.log"),
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=3,
        encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(file_handler)


async def on_startup():
    logging.info("Starting Zenit Watcher v2...")
    if not settings.ADMIN_IDS:
        logging.warning("ADMIN_IDS is empty — /admin will not work. Set ADMIN_IDS in .env (e.g. 123456789).")
    await init_db()
    setup_scheduler()
    logging.info("Scheduler started.")

async def on_shutdown():
    """
    Аккуратно погасить всё, что держит ресурсы.

    Без этого Ctrl+C и SIGTERM (штатная остановка в Docker) обрывали
    незавершённую транзакцию и оставляли висеть HTTP-сессии бота и пул
    соединений к БД.
    """
    logging.info("Shutting down...")

    if scheduler.running:
        # wait=True: даём доработать уже начатому опросу источника, иначе
        # его новости сохранятся, а алерты по ним не уйдут.
        scheduler.shutdown(wait=True)
        logging.info("Scheduler stopped.")

    try:
        await bot.session.close()
    except Exception as e:
        logging.error(f"Failed to close bot session: {e}")

    try:
        await engine.dispose()
    except Exception as e:
        logging.error(f"Failed to dispose the database engine: {e}")

    logging.info("Bot stopped.")


async def main():
    setup_logging()

    # Register routers
    dp.include_router(start.router)
    dp.include_router(admin.router)

    try:
        # Startup
        await on_startup()

        # Start Web Server (for Render/Fly health checks)
        await start_server()

        # Start polling
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await on_shutdown()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        # aiogram гасит polling сам, здесь только глушим трейсбек.
        pass

