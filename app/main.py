import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.bot.handlers import admin, daily_review, feedback, label, start
from app.core import instance_lock, profile
from app.core.config import settings
from app.core.database import engine, init_db
from app.core.loader import bot, dp
from app.services.scheduler import scheduler, setup_scheduler, wait_for_polls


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
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(file_handler)

    # httpx пишет строку на каждый запрос, APScheduler — на каждую отработавшую
    # джобу. При шести источниках раз в минуту это 40% лога и ~1.4 МБ в сутки
    # чистого шума: полезные строки в нём тонут, а ротация (5 МБ × 4) съедает
    # историю за неделю вместо десяти дней. Ошибки этих библиотек по-прежнему
    # видны — приглушается только INFO.
    for noisy in ("httpx", "httpcore", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def check_tariffs():
    """
    Пожаловаться на испорченные тарифы при старте.

    Именно при старте, а не при первом /subscribe: перезапуск делает владелец
    и смотрит в `docker compose logs`, а /subscribe нажимает клиент — и там
    узнавать о поломке уже поздно.

    Жалоба, а не отказ запускаться. Процесс один на всё: канал с новостями
    живёт в нём же, и ронять работающую рассылку из-за опечатки в прайсе —
    несоразмерно. Продать испорченный тариф всё равно нельзя, `tariffs()` его
    не вернёт; здесь решается только видимость.

    При выключенных подписках не проверяется вовсе: ругань про настройку,
    которой никто не пользуется, приучает не смотреть в лог.
    """
    if not settings.ENABLE_SUBSCRIPTIONS:
        return
    from app.bot.handlers.payment import tariff_problems, tariffs

    for problem in tariff_problems():
        logging.error(f"TARIFF_STARS: {problem}")
    if not tariffs():
        logging.error(
            "TARIFF_STARS: продавать нечего — ни одного исправного "
            "тарифа, /subscribe покажет пустой список"
        )


async def on_startup():
    logging.info(f"Starting {profile.text('name')} (profile {profile.directory().name})...")
    if not settings.ADMIN_IDS:
        lost = "" if settings.ALERT_CHAT_ID else ", и тревоги о молчащих источниках не придут"
        logging.warning(
            f"ADMIN_IDS пуст — /admin не работает{lost}. "
            f"Задайте ADMIN_IDS в .env (например, 123456789)."
        )
    check_tariffs()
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
        # Порядок важен. shutdown(wait=True) у AsyncIOScheduler НЕ ждёт, а
        # отменяет корутину — это прямо написано в исходниках APScheduler.
        # Отмена посреди save_items оставила бы новость в базе без алерта:
        # алерты рассылаются уже после коммита. Поэтому сначала запрещаем
        # новые запуски, потом даём доработать начатым, и только затем гасим.
        scheduler.pause()
        await wait_for_polls()
        scheduler.shutdown(wait=False)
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


def register_handlers(dispatcher):
    """
    Подключить все роутеры.

    Отдельной функцией, а не строчками внутри main(): написанный, но не
    подключённый обработчик — это кнопка, которая молча крутится и ничего не
    делает. Снаружи неотличимо от поломки, а по логу её не найти: aiogram
    пишет строку «Update id=… is not handled», но без callback_data, и какая
    кнопка мертва, из неё не видно. Регистрация внутри main() была
    непроверяемой, и это ровно та дыра, что нашлась у джоб планировщика.
    """
    dispatcher.include_router(start.router)
    dispatcher.include_router(admin.router)
    dispatcher.include_router(feedback.router)
    dispatcher.include_router(label.router)
    dispatcher.include_router(daily_review.router)
    # Кнопка «сделать пост» — только когда подписка включена. Роутер, висящий
    # при выключенной функции, перехватывал бы нажатия и отвечал на них.
    if settings.ENABLE_SUBSCRIPTIONS:
        from app.bot.handlers import payment, post

        dispatcher.include_router(post.router)
        dispatcher.include_router(payment.router)


async def main():
    setup_logging()
    # До всего, что трогает базу и канал: второй экземпляр успел бы отправить.
    try:
        instance_lock.acquire(Path(settings.DATA_DIR) / "bot.lock")
    except instance_lock.AlreadyRunning as e:
        logging.error(f"{e}. Второй экземпляр продублировал бы алерты и выпуски — выхожу.")
        raise
    register_handlers(dp)

    try:
        # Startup
        await on_startup()

        # Start polling.
        #
        # drop_pending_updates НЕ ставим. Обновление бота делается вручную и с
        # перезапуском, а апдейт, пришедший в это окно, был бы выброшен без
        # следа. Для новостей это безразлично — их мы берём из источников, а не
        # из апдейтов. Но апдейт об успешной оплате выбросить нельзя: деньги
        # списаны, начисления нет, записи в payments нет, в логе пусто, и узнать
        # об этом можно только от самого подписчика.
        #
        # Плата за это — нажатия кнопок, накопившиеся за время простоя,
        # обработаются при старте. Все обработчики к этому готовы: устаревшая
        # кнопка отвечает «Кнопка устарела», удалённая новость — «больше
        # недоступна», повторный платёж гасится по charge_id.
        await bot.delete_webhook()
        await dp.start_polling(bot)
    finally:
        # Общий предел на завершение: второй Ctrl+C здесь уже не сработает —
        # aiogram подменяет обработчик SIGINT и не снимает его, поэтому
        # зависший шаг иначе оставил бы процесс живым до kill -9.
        try:
            await asyncio.wait_for(on_shutdown(), timeout=45)
        except asyncio.TimeoutError:
            logging.error("Shutdown timed out, exiting anyway.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except instance_lock.AlreadyRunning:
        # Код ошибки, а не тишина ниже: start.sh и docker должны видеть отказ.
        sys.exit(1)
    except (KeyboardInterrupt, SystemExit):
        # aiogram гасит polling сам, здесь только глушим трейсбек.
        pass
