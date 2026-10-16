"""
Каждая кнопка, которую выпускает код, доходит до своего обработчика.

Написанный, но не подключённый обработчик — кнопка, которая молча крутится.
Подключённый, но перехваченный соседом — хуже: нажатие уходит в чужой
обработчик и делает там чужое. Обработчик `fb:` под алертом, например,
записывает любой флаг, кроме «1», как «не важно».

Маршрут считается так, как его считает aiogram: роутеры в порядке
register_handlers, обработчики в порядке объявления, первый, чьи фильтры
согласились, забирает нажатие. Тест опирается на внутренности aiogram
(`observer.handlers`, `HandlerObject.check`) и при его обновлении сломается —
громко, а не молча.
"""

import asyncio
from datetime import datetime, timezone

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

import app.main as main_module
from app.bot.handlers.admin import ADMIN_KB
from app.core.config import settings
from app.services import daily_review, survey
from app.services.alerts import AlertService
from app.services.digest import DigestService

USER = User(id=42, is_bot=False, first_name="Владелец")
H = "app.bot.handlers"


def _registered_routers():
    registered = []

    class _Dispatcher:
        def include_router(self, router):
            registered.append(router)

        def __getattr__(self, name):
            return lambda *a, **kw: None

    main_module.register_handlers(_Dispatcher())
    return registered


def _name(callback) -> str:
    return f"{callback.__module__}.{callback.__name__}"


async def _first_taker(routers, observer: str, event, **data):
    for router in routers:
        for handler in getattr(router, observer).handlers:
            # Кортеж распаковывается обязательно: непустой кортеж истинен
            # всегда, и без распаковки любая кнопка «дошла» бы до первого
            # обработчика в списке.
            ok, _ = await handler.check(event, **data)
            if ok:
                return _name(handler.callback)
    return None


def _data(keyboard):
    return [b.callback_data for row in keyboard.inline_keyboard for b in row]


def _issued_buttons():
    """(callback_data, ожидаемый обработчик) для всего, что выпускает код."""
    card = survey.Card(
        id=7,
        url="https://a.test/route",
        title="Зенит провёл тренировку",
        source="Championat",
        level=1,
        dt_pub_utc=0.0,
        dt_detect_utc=0.0,
    )
    item = type("Item", (), {"id": 7})()
    admin = {
        "admin_force_digest": f"{H}.admin.cb_force_digest",
        "admin_cleanup": f"{H}.admin.cb_cleanup",
        "admin_refresh": f"{H}.admin.cb_refresh",
        "lbl:go": f"{H}.label.cb_label",
    }
    admin_data = _data(ADMIN_KB)
    assert set(admin_data) == set(admin), (
        f"кнопки /admin разошлись с ожидаемыми: {admin_data}. Новая кнопка — новая строка здесь"
    )

    cases = [(d, f"{H}.label.cb_label") for d in _data(survey.card_keyboard(card))]
    cases += [(d, admin[d]) for d in admin_data]
    cases += [(d, f"{H}.feedback.cb_feedback") for d in _data(AlertService.feedback_keyboard(7))]
    cases += [
        (d, f"{H}.feedback.cb_digest_feedback")
        for d in _data(DigestService()._highlight_keyboard([(item, None, "▫️")]))
    ]
    cases += [
        (d, f"{H}.daily_review.cb_daily_score") for d in _data(daily_review.keyboard("2026-10-11"))
    ]
    return cases


@pytest.mark.parametrize("subscriptions", [True, False])
def test_each_button_reaches_its_handler(subscriptions, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_SUBSCRIPTIONS", subscriptions)
    routers = _registered_routers()

    async def route():
        wrong = []
        for data, expected in _issued_buttons():
            press = CallbackQuery(id="1", from_user=USER, chat_instance="ci", data=data)
            got = await _first_taker(routers, "callback_query", press)
            if got != expected:
                wrong.append(f"{data} → {got}, а должна в {expected}")

        command = Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=42, type="private"),
            from_user=USER,
            text="/label",
        )
        # Фильтру команды нужен бот только для упоминания (/label@имя); здесь
        # его нет, и бот не трогается.
        got = await _first_taker(routers, "message", command, bot=object())
        if got != f"{H}.label.cmd_label":
            wrong.append(f"/label → {got}, а должна в {H}.label.cmd_label")
        return wrong

    wrong = asyncio.run(route())
    assert not wrong, "Кнопки дошли не туда:\n" + "\n".join(wrong)
