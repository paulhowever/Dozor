from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message

from app.core import profile
from app.core.config import settings
from app.core.constants import SOURCE_SWITCHES

router = Router()


def _enabled_sources() -> int:
    """Считаем по рубильникам, а не пишем число руками: «4+» врало на шести."""
    return sum(1 for _, switch in SOURCE_SWITCHES if getattr(settings, switch, False))


@router.message(CommandStart())
async def cmd_start(message: Message):
    """Handler for /start command - welcome message for all users"""
    # Про ночь раньше стояло «Не беспокою ночью (01:00-08:00)» — неправда:
    # молчит только автодайджест, а срочная новость прилетит в канал и в три
    # часа ночи. Это сообщение читают и подписчики, и владелец.
    text = (
        f"⚽ <b>{profile.text('name')}</b>\n\n"
        f"Я слежу за новостями о {profile.text('subject')} и отправляю их в канал.\n\n"
        "📢 Подписывайтесь на канал, чтобы не пропустить важные новости!\n\n"
        "🔔 <b>Что я умею:</b>\n"
        f"• Слежу за источниками: {_enabled_sources()}\n"
        "• Срочное отправляю сразу, в любое время суток\n"
        f"• Дайджест собираю каждые {settings.DIGEST_WINDOW_MINUTES} минут\n"
        f"• Ночью (01:00-{settings.MORNING_DIGEST_HOUR:02d}:00) дайджест молчит "
        f"и уходит утром одним выпуском\n\n"
        "👨‍💻 Для админов: /admin"
    )
    if settings.ABUSE_CONTACT:
        # Правообладателю нужен адрес, по которому можно попросить убрать
        # материал, не идя сразу к юристу — так это устроено у самого
        # Sports.ru. Показываем только когда он задан: строка «пишите на »
        # без адреса хуже, чем её отсутствие.
        text += (
            f"\n\n📄 Публикуются заголовок и ссылка на оригинал. "
            f"Правообладателям: {settings.ABUSE_CONTACT} — "
            f"удаляем по запросу в течение суток."
        )
    await message.answer(text)
