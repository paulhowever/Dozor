from aiogram import Router
from aiogram.types import Message
from aiogram.filters import CommandStart

router = Router()

@router.message(CommandStart())
async def cmd_start(message: Message):
    """Handler for /start command - welcome message for all users"""
    text = (
        "⚽ <b>Zenit Watcher</b>\n\n"
        "Я слежу за новостями о ФК «Зенит» и отправляю дайджесты в канал.\n\n"
        "📢 Подписывайтесь на канал, чтобы не пропустить важные новости!\n\n"
        "🔔 <b>Что я умею:</b>\n"
        "• Мониторю 4+ источника новостей\n"
        "• Отправляю срочные новости мгновенно\n"
        "• Собираю дайджесты каждые 30 минут\n"
        "• Не беспокою ночью (01:00-08:00)\n\n"
        "👨‍💻 Для админов: /admin"
    )
    await message.answer(text)
