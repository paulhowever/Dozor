"""
Обработчики оплаты.

Два требования Telegram здесь не рекомендации, а условия работы:

* на pre_checkout_query надо ответить в течение десяти секунд, иначе платёж
  отменяется на стороне Telegram — деньги не спишутся, а подписчик увидит
  ошибку и решит, что бот сломан;
* бот обязан отвечать на /paysupport. Это прямое требование ToS для платных
  ботов, а не вежливость.
"""

import asyncio
import time

from sqlalchemy import select

from app.bot.handlers import payment as handler
from app.core.database import Subscriber
from app.services import subscriptions

DAY = 86400


class _Answerable:
    def __init__(self, user_id=1001):
        self.from_user = type("U", (), {"id": user_id})()
        self.replies = []

    async def answer(self, text="", **kw):
        self.replies.append(text)


class _PreCheckout(_Answerable):
    def __init__(self, user_id=1001, payload="tier:3"):
        super().__init__(user_id)
        self.invoice_payload = payload
        self.id = "pcq-1"
        self.ok = None

    async def answer(self, ok=True, error_message=None, **kw):
        self.ok = ok
        self.replies.append(error_message or "ok")


class _PaidMessage(_Answerable):
    def __init__(self, user_id=1001, charge="ch-1", payload="tier:3", stars=100):
        super().__init__(user_id)
        self.successful_payment = type(
            "SP",
            (),
            {
                "telegram_payment_charge_id": charge,
                "invoice_payload": payload,
                "total_amount": stars,
                "currency": "XTR",
            },
        )()


def test_pre_checkout_is_always_answered(run_with_db):
    """
    Без ответа Telegram отменит платёж через десять секунд.

    Причём выглядеть это будет как поломка бота, а не как наш отказ: подписчик
    увидит ошибку оплаты, деньги не спишутся, и он уйдёт.
    """

    async def scenario(maker):
        q = _PreCheckout()
        await handler.pre_checkout(q)
        return q

    q = run_with_db(scenario)
    assert q.ok is True, f"pre_checkout не подтверждён: {q.replies}"


def test_a_broken_payload_is_rejected_not_ignored(run_with_db):
    """
    Непонятный заказ отклоняется ЯВНО, а не проходит молча.

    Пропустить его значит взять деньги, не зная, за какой тариф, — и потом
    решать это вручную с подписчиком, у которого уже списали.
    """

    async def scenario(maker):
        q = _PreCheckout(payload="мусор")
        await handler.pre_checkout(q)
        return q

    q = run_with_db(scenario)
    assert q.ok is False, "заказ с непонятным содержимым подтверждён"


def test_a_successful_payment_grants_the_subscription(run_with_db):
    async def scenario(maker):
        msg = _PaidMessage()
        await handler.on_paid(msg)
        async with maker() as session:
            return msg, (await session.execute(select(Subscriber))).scalars().one()

    msg, sub = run_with_db(scenario)
    assert subscriptions.is_active(sub), "после оплаты подписка неактивна"
    assert sub.min_level == 3, f"тариф не применён: {sub.min_level}"
    assert msg.replies, "подписчику не подтвердили оплату"


def test_a_repeated_payment_notification_thanks_only_once(run_with_db):
    """
    Повтор апдейта не приводит ко второму «спасибо за оплату».

    Подписчик, получивший два подтверждения на один платёж, идёт проверять, не
    списали ли с него дважды, — и это худшее, чем можно встретить нового
    клиента.
    """

    async def scenario(maker):
        first, second = _PaidMessage(), _PaidMessage()
        await handler.on_paid(first)
        await handler.on_paid(second)
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
        return first, second, sub

    first, second, sub = run_with_db(scenario)
    left = (sub.paid_until - time.time()) / DAY
    assert 29 < left <= 30, f"повтор начислил {left:.1f} дней"
    assert first.replies, "первое подтверждение не отправлено"
    assert not second.replies, f"на повтор ответили ещё раз: {second.replies}"


def test_paysupport_answers(run_with_db):
    """Ответ на /paysupport — прямое требование ToS для платных ботов."""

    async def scenario(maker):
        msg = _Answerable()
        await handler.cmd_paysupport(msg)
        return msg

    msg = run_with_db(scenario)
    assert msg.replies, "бот не отвечает на /paysupport — это нарушение ToS"


def test_status_tells_an_unsubscribed_user_what_to_do(run_with_db):
    async def scenario(maker):
        msg = _Answerable(user_id=404)
        await handler.cmd_status(msg)
        return msg

    msg = run_with_db(scenario)
    assert msg.replies and len(msg.replies[0]) > 10, "пустой ответ на /status"


def test_status_shows_when_the_subscription_ends(run_with_db):
    async def scenario(maker):
        async with maker() as session:
            session.add(
                Subscriber(
                    user_id=1001,
                    min_level=3,
                    paid_until=time.time() + 5 * DAY,
                    created_at=time.time() - DAY,
                )
            )
            await session.commit()
        msg = _Answerable()
        await handler.cmd_status(msg)
        return msg

    text = run_with_db(scenario).replies[0]
    assert "5" in text or "дн" in text.lower(), f"в статусе нет срока: {text[:120]}"


def test_the_payment_router_is_registered():
    """
    Роутер подключён к боту.

    Незарегистрированный обработчик оплаты — худший из всех: подписчик платит,
    Telegram шлёт подтверждение, а его никто не принимает. Деньги списаны,
    доступа нет, и в логе пусто.
    """
    import app.main as main_module
    from app.core.config import settings as cfg

    registered = []

    class _Dispatcher:
        def include_router(self, router):
            registered.append(router)

        def __getattr__(self, name):
            return lambda *a, **kw: None

    before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = True
    try:
        main_module.register_handlers(_Dispatcher())
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = before

    assert handler.router in registered, (
        "роутер оплаты не подключён — подтверждение платежа примет некому"
    )


def test_the_shipped_tariffs_are_sane():
    """
    Поставляемые тарифы разобраны и упорядочены по строгости.

    Чем уже тариф, тем он дешевле: «только срочное» это меньше новостей, а не
    привилегия. Перепутанный порядок цен заметит первый же клиент, и объяснить
    это будет нечем.
    """
    from app.core.config import Settings

    shipped = Settings.model_fields["TARIFF_STARS"].default
    before = handler.settings.TARIFF_STARS
    handler.settings.TARIFF_STARS = shipped
    try:
        prices = handler.tariffs()
    finally:
        handler.settings.TARIFF_STARS = before

    assert set(prices) == {0, 3, 4}, f"разобрано не то: {prices}"
    assert prices[4] < prices[3] < prices[0], f"узкий тариф дороже широкого: {prices}"


def test_the_external_button_is_not_shown_without_a_way_to_grant(run_with_db, monkeypatch):
    """
    Кнопки внешней оплаты нет, пока нет пути начисления.

    Ревью нашло, и я подтвердил grep'ом: `grant` вызывается ровно из одного
    места — обработчика звёзд. Ссылка на СБП вела бы к оплате, после которой в
    коде физически нет ничего, что выдало бы доступ. Это не дыра в защите, это
    способ взять деньги и не дать ничего — и восстановиться можно было бы
    только правкой базы руками.

    Второй контур вернётся, когда у него появится подтверждение с подписью,
    привязкой к Telegram-аккаунту и сверкой суммы. Пока этого нет, кнопки нет.
    """
    from app.core.config import settings as cfg

    monkeypatch.setattr(cfg, "EXTERNAL_PAY_URL", "https://pay.example.test/sbp")

    sent = []

    class _Msg:
        from_user = type("U", (), {"id": 1})()

        async def answer(self, text, **kw):
            sent.append(kw.get("reply_markup"))

    async def scenario(maker):
        await handler.cmd_subscribe(_Msg())

    run_with_db(scenario)
    urls = [b.url for row in sent[0].inline_keyboard for b in row if b.url]
    assert not urls, f"в меню оплаты есть внешняя ссылка, а пути начисления по ней нет: {urls}"


def test_a_refund_event_revokes_access(run_with_db):
    """
    Событие о возврате принимается и отбирает доступ.

    aiogram 3.31 отдаёт его как `Message.refunded_payment` — то есть оно до
    бота ДОХОДИТ, и мы его просто не принимали. Без обработчика возврат звёзд
    оставался бесплатной подпиской.
    """
    from app.core.database import Subscriber
    from app.services import subscriptions

    class _Refunded:
        def __init__(self, charge="ch-1"):
            self.from_user = type("U", (), {"id": 1001})()
            self.replies = []
            self.refunded_payment = type(
                "RP",
                (),
                {
                    "telegram_payment_charge_id": charge,
                    "invoice_payload": "tier:3",
                    "total_amount": 250,
                    "currency": "XTR",
                },
            )()

        async def answer(self, text, **kw):
            self.replies.append(text)

    async def scenario(maker):
        await handler.on_paid(_PaidMessage())
        msg = _Refunded()
        await handler.on_refunded(msg)
        async with maker() as session:
            return msg, (await session.execute(select(Subscriber))).scalars().one()

    msg, sub = run_with_db(scenario)
    assert not subscriptions.is_active(sub), "после возврата доступ остался"
    assert msg.replies, "подписчику не сказали, что доступ снят"


def test_the_refund_router_is_registered():
    """
    Обработчик возврата подключён к роутеру.

    Незарегистрированный он опаснее отсутствующего: выглядит как защита, а
    событие уходит в никуда, и возврат снова становится бесплатной подпиской.

    Сверяем по самой функции, а не по тексту фильтра: repr фильтра — это тот же
    грep по исходнику, запрещённый правилами проекта, и он сломался бы от
    переименования внутри aiogram.
    """
    import asyncio

    class _RefundShaped:
        from_user = type("U", (), {"id": 1})()
        refunded_payment = type("RP", (), {"telegram_payment_charge_id": "x"})()

    class _PlainShaped:
        from_user = type("U", (), {"id": 1})()
        refunded_payment = None

    # Спрашиваем сам фильтр обработчика, возьмёт ли он такое сообщение.
    # Проверки «функция есть в списке» недостаточно: подменённый фильтр
    # оставляет её на месте, а событие всё равно уходит в никуда — поймано
    # мутацией, которая заменила фильтр на команду и осталась зелёной.
    registered = [h for h in handler.router.message.handlers if h.callback is handler.on_refunded]
    assert registered, "обработчик возврата не зарегистрирован вовсе"

    takes_refund, _ = asyncio.run(registered[0].check(_RefundShaped()))
    takes_plain, _ = asyncio.run(registered[0].check(_PlainShaped()))

    assert takes_refund, "сообщение о возврате не попадает в обработчик возврата"
    assert not takes_plain, "обработчик возврата берёт и обычные сообщения — он перехватит чужое"


def test_the_owner_can_refund_a_payment(run_with_db, monkeypatch):
    """
    Владелец возвращает деньги командой, а не правкой базы руками.

    ToS обязывает отвечать на /paysupport, и самый частый повод обращения —
    «списалось, а доступа нет». Без команды урегулирование выглядит так: найти
    charge_id в логах контейнера, вызвать метод из питоновской консоли внутри
    docker, потом руками поправить paid_until. В споре о деньгах это слишком
    длинная цепочка, чтобы пройти её без ошибки.

    Сам возврат делает Telegram; наше дело — позвать метод и снять доступ.
    """
    from app.bot.handlers import admin as admin_module
    from app.core.database import Payment, Subscriber
    from app.services import subscriptions

    monkeypatch.setattr(admin_module.settings, "ADMIN_IDS_STR", "42")
    called = []

    class _Bot:
        async def refund_star_payment(self, user_id, telegram_payment_charge_id):
            called.append((user_id, telegram_payment_charge_id))
            return True

    monkeypatch.setattr(handler, "bot", _Bot())

    class _Cmd:
        def __init__(self, text, user_id=42):
            self.text = text
            self.from_user = type("U", (), {"id": user_id})()
            self.replies = []

        async def answer(self, text, **kw):
            self.replies.append(text)

    async def scenario(maker):
        await handler.on_paid(_PaidMessage(user_id=1001, charge="ch-refund"))
        msg = _Cmd("/refund 1001 ch-refund")
        await handler.cmd_refund(msg)
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
            pay = (await session.execute(select(Payment))).scalars().one()
        return msg, sub, pay

    msg, sub, pay = run_with_db(scenario)
    assert called == [(1001, "ch-refund")], f"метод возврата не вызван: {called}"
    assert not subscriptions.is_active(sub), "деньги вернули, а доступ остался"
    assert pay.refunded_at > 0
    assert msg.replies


def test_a_stranger_cannot_refund(run_with_db, monkeypatch):
    """Команда возврата — только владельцу: иначе это кнопка «верни мне деньги»."""
    from app.bot.handlers import admin as admin_module

    monkeypatch.setattr(admin_module.settings, "ADMIN_IDS_STR", "42")
    called = []

    class _Bot:
        async def refund_star_payment(self, **kw):
            called.append(kw)

    monkeypatch.setattr(handler, "bot", _Bot())

    class _Cmd:
        text = "/refund 1001 ch-1"
        from_user = type("U", (), {"id": 999})()

        def __init__(self):
            self.replies = []

        async def answer(self, text, **kw):
            self.replies.append(text)

    async def scenario(maker):
        msg = _Cmd()
        await handler.cmd_refund(msg)
        return msg

    msg = run_with_db(scenario)
    assert called == [], "посторонний вызвал возврат"
    assert msg.replies, "посторонний не получил ответа"


def test_an_unknown_tariff_is_rejected_before_the_money_moves(run_with_db):
    """
    Заказ с несуществующим тарифом отклоняется до списания.

    Пропустить его дороже всего: `tier:999` дал бы min_level=999, а такой
    подписчик не получит НИ ОДНОЙ новости — предикат доставки не выберет
    ничего. То есть человек платит и получает пустоту при активной подписке.

    Проверялась только форма «мусор»; «tier:999» — другая ветка, и она про
    деньги.
    """

    async def scenario(maker):
        q = _PreCheckout(payload="tier:999")
        await handler.pre_checkout(q)
        return q

    assert run_with_db(scenario).ok is False, "заказ с несуществующим тарифом подтверждён"


def test_a_payload_without_the_prefix_is_rejected(run_with_db):
    """Третья форма отказа: число без префикса."""

    async def scenario(maker):
        q = _PreCheckout(payload="3")
        await handler.pre_checkout(q)
        return q

    assert run_with_db(scenario).ok is False


def test_the_invoice_asks_for_stars_and_the_right_price(run_with_db, monkeypatch):
    """
    Счёт выставляется в звёздах и на цену тарифа.

    Весь путь выставления счёта не проверялся ничем: валюту можно было сменить
    на рубли, цену подменить единицей, а ответ на нажатие убрать — и набор
    оставался зелёным. Это сумма, которую мы предъявляем к оплате.
    """
    sent = {}

    class _Bot:
        async def send_invoice(self, **kw):
            sent.update(kw)

    monkeypatch.setattr(handler, "bot", _Bot())
    price = handler.tariffs()[3]

    class _Cb:
        data = "buy:3"
        from_user = type("U", (), {"id": 1001})()

        def __init__(self):
            self.answers = []

        async def answer(self, text="", **kw):
            self.answers.append(text)

    async def scenario(maker):
        cb = _Cb()
        await handler.cb_buy(cb)
        return cb

    cb = run_with_db(scenario)
    assert sent.get("currency") == "XTR", f"счёт не в звёздах: {sent.get('currency')!r}"
    assert sent["prices"][0].amount == price, (
        f"в счёте {sent['prices'][0].amount} вместо цены тарифа {price}"
    )
    assert sent.get("payload") == "tier:3", f"в заказе не тот тариф: {sent.get('payload')!r}"
    assert cb.answers, "кнопка осталась крутиться после выставления счёта"


def test_money_taken_but_not_granted_is_loud_and_apologised_for(run_with_db, monkeypatch, caplog):
    """
    Худший исход обязан быть громким и объяснённым.

    Деньги списаны, доступ не записан — вернуть их можно только руками. Ни лог,
    ни извинение подписчику не проверялись: и то и другое снималось молча.
    """
    import logging

    from app.services import payments as pay

    async def _boom(*a, **kw):
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(pay, "grant", _boom)

    async def scenario(maker):
        msg = _PaidMessage()
        with caplog.at_level(logging.ERROR, logger="Payment"):
            await handler.on_paid(msg)
        return msg

    msg = run_with_db(scenario)
    assert msg.replies, "подписчику не сказали, что доступ не выдан"
    assert "paysupport" in msg.replies[0].lower(), (
        f"не сказано, куда идти за деньгами: {msg.replies[0]}"
    )
    assert any("PAID BUT NOT GRANTED" in r.message for r in caplog.records), (
        "потеря денег нигде не записана"
    )


def test_every_router_is_registered():
    """
    Проверяются ВСЕ роутеры, а не только новые.

    Прежний тест смотрел на роутер оплаты — и пропажа feedback или daily_review
    прошла бы незаметно: кнопки оценки и вечерняя карточка просто перестали бы
    работать, а в логе было бы пусто. Ровно тот класс, который однажды пропустил
    morning_digest, потому что тест спрашивал про две джобы из четырёх.

    Список модулей берётся обходом пакета, а не перечислением руками. Ручной
    кортеж проверял только те роутеры, о которых автор теста помнил: новый
    модуль с обработчиками, забытый в register_handlers, проходил его зелёным.
    """
    import importlib
    import pkgutil

    import app.bot.handlers as handlers_package
    import app.main as main_module
    from app.core.config import settings as cfg

    registered = []

    class _Dispatcher:
        def include_router(self, router):
            registered.append(router)

        def __getattr__(self, name):
            return lambda *a, **kw: None

    before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = True
    try:
        main_module.register_handlers(_Dispatcher())
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = before

    modules = [
        importlib.import_module(f"{handlers_package.__name__}.{info.name}")
        for info in pkgutil.iter_modules(handlers_package.__path__)
    ]
    with_router = [m for m in modules if hasattr(m, "router")]
    # Предохранитель самого обхода: пустой список прошёл бы проверку ниже.
    assert handler in with_router and len(with_router) >= 6, (
        f"обход пакета не нашёл модули с роутерами: {[m.__name__ for m in with_router]}"
    )
    for module in with_router:
        assert module.router in registered, (
            f"роутер {module.__name__} не подключён — его обработчики молча мертвы"
        )


# ---------- разбор тарифов ----------


def _with_tariffs(value):
    """Подменить строку тарифов на время одной проверки."""
    import contextlib

    @contextlib.contextmanager
    def cm():
        before = handler.settings.TARIFF_STARS
        handler.settings.TARIFF_STARS = value
        try:
            yield
        finally:
            handler.settings.TARIFF_STARS = before

    return cm()


def test_a_level_no_news_can_reach_is_not_sold():
    """
    Тариф с несуществующим уровнем не продаётся вовсе.

    Опечатка `9:150` вместо `4:150` даёт кнопку, которая выглядит рабочей:
    подписчик платит, получает min_level=9 и НИ ОДНОЙ новости — шкала важности
    кончается на четвёрке. Подписка при этом активна, деньги списаны, в логе
    пусто. Из всех способов сломать настройку этот единственный берёт деньги
    и не даёт ничего, поэтому уровень сверяется со шкалой, а не с int().
    """
    with _with_tariffs("9:150,3:250"):
        prices = handler.tariffs()
        assert 9 not in prices, f"недостижимый уровень выставлен на продажу: {prices}"
        assert prices == {3: 250}, f"остальные тарифы пострадали: {prices}"
        assert handler._parse_payload("tier:9") is None, (
            "заказ на недостижимый уровень обязан отклоняться до оплаты"
        )


def test_a_tariff_that_costs_nothing_is_not_sold():
    """
    Нулевая и отрицательная цена не продаются.

    Telegram не примет счёт на ноль звёзд — подписчик увидит ошибку оплаты и
    решит, что бот сломан. Но опаснее, если бы принял: `0:400` с перепутанными
    местами полями это тариф «всё подряд даром».
    """
    with _with_tariffs("4:0,3:-10,0:400"):
        prices = handler.tariffs()
        assert prices == {0: 400}, f"бесплатный тариф выставлен на продажу: {prices}"


def test_a_broken_tariff_list_is_named_out_loud():
    """
    Каждая испорченная пара названа поимённо, а не молча выброшена.

    Молчаливый пропуск — это как раз то, из-за чего опечатку в `.env` замечает
    клиент, а не владелец: `4-150` вместо `4:150` просто убирает тариф из
    списка, и бот выглядит исправным.
    """
    with _with_tariffs("4-150,x:250,9:100,0:400"):
        problems = handler.tariff_problems()
        joined = " | ".join(problems)
        for broken in ("4-150", "x:250", "9:100"):
            assert broken in joined, f"про «{broken}» не сказано ничего: {joined}"
        assert "0:400" not in joined, f"исправный тариф назван сломанным: {joined}"


def test_a_healthy_tariff_list_has_nothing_to_report():
    """Обратная сторона: на исправной настройке жалоб нет."""
    from app.core.config import Settings

    with _with_tariffs(Settings.model_fields["TARIFF_STARS"].default):
        assert handler.tariff_problems() == []


def test_startup_shouts_about_broken_tariffs(caplog):
    """
    Жалобы попадают в лог при старте, а не при первом нажатии /subscribe.

    Разница решающая: перезапуск владелец делает сам и смотрит в `docker
    compose logs`, а /subscribe нажимает клиент — и там уже поздно.
    """
    import logging

    import app.main as main_module
    from app.core.config import settings as cfg

    before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = True
    try:
        with _with_tariffs("4-150,3:250"):
            with caplog.at_level(logging.ERROR):
                main_module.check_tariffs()
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = before

    assert "4-150" in caplog.text, f"старт промолчал о сломанном тарифе: {caplog.text}"


def test_startup_says_nothing_while_the_switch_is_off(caplog):
    """
    При выключенных подписках тарифы не проверяются вовсе.

    Настройка, которой никто не пользуется, не повод ругаться в лог боевого
    бота: на эту ругань перестанут смотреть ровно тогда, когда она понадобится.
    """
    import logging

    import app.main as main_module
    from app.core.config import settings as cfg

    before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = False
    try:
        with _with_tariffs("4-150,3:250"):
            with caplog.at_level(logging.ERROR):
                main_module.check_tariffs()
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = before

    assert "4-150" not in caplog.text, "ругань при выключенной функции"


def test_the_startup_check_is_actually_wired_in(caplog, monkeypatch):
    """
    Проверка вызывается ИЗ on_startup, а не просто существует рядом.

    Тот же класс, ради которого регистрация роутеров вынесена в отдельную
    функцию: написанная, но не подключённая проверка снаружи неотличима от
    исправной настройки, и в логе про неё тоже пусто. Мутация подтвердила —
    вызов удалялся из on_startup, и весь набор оставался зелёным.
    """
    import logging

    import app.main as main_module
    from app.core.config import settings as cfg

    async def _noop():
        pass

    monkeypatch.setattr(main_module, "init_db", _noop)
    monkeypatch.setattr(main_module, "setup_scheduler", lambda: None)

    before = cfg.ENABLE_SUBSCRIPTIONS
    cfg.ENABLE_SUBSCRIPTIONS = True
    try:
        with _with_tariffs("4-150,3:250"):
            with caplog.at_level(logging.ERROR):
                asyncio.run(main_module.on_startup())
    finally:
        cfg.ENABLE_SUBSCRIPTIONS = before

    assert "4-150" in caplog.text, (
        "on_startup не зовёт проверку тарифов — опечатку увидит клиент, не владелец"
    )
