import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler
from app.core.config import settings
from app.core.loader import bot, dp
from app.core.database import init_db
from app.services.scheduler import setup_scheduler
from app.bot.handlers import admin, start
from app.core.server import start_server


def setup_logging():
    """Configure logging with rotation and console output."""
    # Create logs directory if it doesn't exist
    log_dir = "logs"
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
    await init_db()
    setup_scheduler()
    logging.info("Scheduler started.")

async def main():
    setup_logging()

    # Register routers
    dp.include_router(start.router)
    dp.include_router(admin.router)

    # Startup
    await on_startup()
    
    # Start Web Server (for Render/Fly health checks)
    await start_server()

    # Start polling
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Bot stopped!")

