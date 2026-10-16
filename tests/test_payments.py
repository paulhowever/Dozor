"""
Платежи: продление подписки и защита от двойного начисления.

Деньги отличаются от новостей тем, что ошибку видно обеим сторонам и она
обидна. Поэтому инварианты здесь жёстче, чем в доставке:

* доступ не выдаётся, пока платёж не подтверждён;
* одно подтверждение продлевает подписку ровно один раз, сколько бы раз оно ни
  пришло — Telegram вправе повторить доставку апдейта;
* оплата поверх действующей подписки ПРИБАВЛЯЕТ дни, а не сдвигает конец от
  сегодня: иначе заплативший заранее теряет оплаченное.
"""

import time

from sqlalchemy import select

from app.core.database import Payment, Subscriber
from app.services import payments, subscriptions

DAY = 86400


def _sub(session, user_id=1001, paid_until=0.0):
    session.add(
        Subscriber(
            user_id=user_id, min_level=3, paid_until=paid_until, created_at=time.time() - DAY
        )
    )


def test_a_payment_starts_a_subscription(run_with_db):
    async def scenario(maker):
        async with maker() as session:
            _sub(session)
            await session.commit()
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="c1", source="stars", stars=100)
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    assert subscriptions.is_active(sub), "после оплаты подписка неактивна"
    left = (sub.paid_until - time.time()) / DAY
    assert 29 < left <= 30, f"начислено {left:.1f} дней вместо тридцати"


def test_the_same_charge_does_not_pay_twice(run_with_db):
    """
    Одно подтверждение — одно продление.

    Telegram вправе повторить доставку апдейта, и на нашей стороне это не
    исключение, а штатный случай. Без защиты повтор дарит подписчику лишний
    месяц, а при внешнем провайдере — наоборот, скрывает недоплату.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session)
            await session.commit()
        for _ in range(3):
            async with maker() as session:
                await payments.grant(session, 1001, charge_id="c1", source="stars", stars=100)
                await session.commit()
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
            rows = (await session.execute(select(Payment))).scalars().all()
            return sub, rows

    sub, rows = run_with_db(scenario)
    left = (sub.paid_until - time.time()) / DAY
    assert 29 < left <= 30, f"тройной повтор начислил {left:.1f} дней"
    assert len(rows) == 1, f"платёж записан {len(rows)} раз(а) вместо одного"


def test_paying_early_adds_days_instead_of_losing_them(run_with_db):
    """
    Оплата поверх действующей подписки прибавляет дни к её концу.

    Сдвигать конец от сегодня значит отобрать у заплатившего заранее всё, что
    он уже оплатил, — и заметит он это не сразу, а через месяц.
    """
    already = time.time() + 10 * DAY

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=already)
            await session.commit()
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="c2", source="stars", stars=100)
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    left = (sub.paid_until - time.time()) / DAY
    assert 39 < left <= 40, f"осталось {left:.1f} дней вместо сорока — оплаченное сгорело"


def test_paying_after_a_lapse_starts_from_today(run_with_db):
    """
    Оплата после перерыва отсчитывается от сегодня, а не от старой даты.

    Иначе вернувшийся через полгода получил бы подписку, истёкшую пять месяцев
    назад, и деньги ушли бы в пустоту.
    """
    long_ago = time.time() - 180 * DAY

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=long_ago)
            await session.commit()
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="c3", source="stars", stars=100)
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    left = (sub.paid_until - time.time()) / DAY
    assert 29 < left <= 30, f"после перерыва начислено {left:.1f} дней"


def test_a_payment_from_an_unknown_user_creates_a_subscriber(run_with_db):
    """
    Заплатить может тот, кого мы ещё не знаем: оплата и есть подписка.

    Требовать предварительной регистрации значило бы терять деньги на ровном
    месте — человек заплатил, а доступа нет.
    """

    async def scenario(maker):
        async with maker() as session:
            await payments.grant(session, 5005, charge_id="c4", source="stars", stars=100)
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    assert sub.user_id == 5005
    assert subscriptions.is_active(sub)


def test_an_external_payment_uses_the_same_field(run_with_db):
    """
    Внешний платёж ведёт в то же paid_until, что и звёзды.

    Источник хранится для разбора, но на доступ не влияет: два источника,
    ведущие в два разных поля, рано или поздно разойдутся, и подписчик окажется
    одновременно оплаченным и нет.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session)
            await session.commit()
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="sbp-1", source="sbp", stars=0)
            await session.commit()
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
            row = (await session.execute(select(Payment))).scalars().one()
            return sub, row

    sub, row = run_with_db(scenario)
    assert subscriptions.is_active(sub)
    assert row.source == "sbp"


def test_the_tariff_sets_what_the_subscriber_receives(run_with_db):
    """Оплата тарифа задаёт уровень, с которого приходят новости."""

    async def scenario(maker):
        async with maker() as session:
            await payments.grant(
                session, 7007, charge_id="c5", source="stars", stars=100, min_level=4
            )
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    assert run_with_db(scenario).min_level == 4


def test_a_known_charge_is_reported_as_already_applied(run_with_db):
    """
    Повтор отличается от первого начисления по возвращаемому значению.

    Обработчику это нужно, чтобы не благодарить за оплату дважды: подписчик,
    получивший два «спасибо за оплату» на один платёж, идёт проверять, не
    списали ли с него дважды.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session)
            await session.commit()
        out = []
        for _ in range(2):
            async with maker() as session:
                out.append(
                    await payments.grant(session, 1001, charge_id="c6", source="stars", stars=100)
                )
                await session.commit()
        return out

    first, second = run_with_db(scenario)
    assert first is True, "первое начисление обязано сообщить об успехе"
    assert second is False, "повтор выдал себя за новое начисление"


def test_the_database_itself_refuses_a_duplicate_charge(run_with_db):
    """
    Уникальность charge_id — последняя линия, и она в БАЗЕ, а не в коде.

    Проверка «знаем ли мы этот платёж» имеет окно гонки: повтор от Telegram
    может прийти, пока первый ещё обрабатывается, и оба увидят пустую таблицу.
    Тогда единственное, что стоит между подписчиком и лишним месяцем, —
    ограничение в схеме.
    """
    from sqlalchemy.exc import IntegrityError

    async def scenario(maker):
        async with maker() as session:
            session.add(Payment(user_id=1001, charge_id="same", source="stars"))
            await session.commit()
        async with maker() as session:
            session.add(Payment(user_id=1001, charge_id="same", source="stars"))
            try:
                await session.commit()
            except IntegrityError:
                return "отклонено"
            return "ПРОШЛО"

    assert run_with_db(scenario) == "отклонено", (
        "база приняла второй платёж с тем же идентификатором"
    )


# ---------- истечение ----------


def test_an_expired_subscriber_simply_stops_receiving(run_with_db, monkeypatch):
    """
    Истечение подписки НЕ удаляет подписчика и не трогает его данные.

    Удалять — значит терять историю платежей и его настройки: вернувшись через
    месяц, он завёлся бы заново, а его прежние оплаты повисли бы без хозяина.
    Достаточно того, что предикат доставки перестаёт его выбирать.
    """
    from app.core.config import settings as cfg
    from app.services import delivery as delivery_module

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)

    class _Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id, **kw):
            self.sent.append(chat_id)
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": chat_id})()})()

    bot = _Bot()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        from app.core.database import NewsItem

        now = time.time()
        async with maker() as session:
            _sub(session, paid_until=now - DAY)
            session.add(
                NewsItem(
                    url="https://a.test/exp",
                    source="Championat",
                    title="Зенит объявил о продлении контракта",
                    dt_pub_utc=now - 300,
                    dt_detect_utc=now - 300,
                    importance_level=4,
                    is_strict=True,
                )
            )
            await session.commit()
        await delivery_module.deliver_pending()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().all()

    subs = run_with_db(scenario)
    assert bot.sent == [], "истёкший подписчик получил новость"
    assert len(subs) == 1, "истечение подписки удалило подписчика"
    assert subs[0].min_level == 3, "истечение сбросило настройки подписчика"


def test_a_renewal_resumes_delivery(run_with_db, monkeypatch):
    """Оплата после перерыва возвращает доставку без лишних действий."""
    from app.core.config import settings as cfg
    from app.core.database import NewsItem
    from app.services import delivery as delivery_module

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)

    class _Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id, **kw):
            self.sent.append(chat_id)
            return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": chat_id})()})()

    bot = _Bot()
    monkeypatch.setattr(delivery_module, "bot", bot)

    async def scenario(maker):
        now = time.time()
        async with maker() as session:
            _sub(session, paid_until=now - DAY)
            session.add(
                NewsItem(
                    url="https://a.test/renew",
                    source="Championat",
                    title="Зенит объявил о продлении контракта",
                    dt_pub_utc=now - 300,
                    dt_detect_utc=now - 300,
                    importance_level=4,
                    is_strict=True,
                )
            )
            await session.commit()
        await delivery_module.deliver_pending()
        assert bot.sent == [], "истёкший получил новость до оплаты"
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="renew-1", source="stars", stars=100)
            await session.commit()
        await delivery_module.deliver_pending()

    run_with_db(scenario)
    assert bot.sent == [1001], f"после оплаты доставка не возобновилась: {bot.sent}"


def test_an_expiring_subscriber_is_told_once(run_with_db, monkeypatch):
    """
    Об истечении подписчику говорят — и ровно один раз.

    Иначе оплаченный продукт просто перестаёт работать в тишине, и подписчик
    решает, что бот сломался. Это та же болезнь, что и везде в этом проекте:
    молчание неотличимо от поломки. Но повторять каждый час нельзя — это уже
    не забота, а навязчивость, от которой блокируют.
    """
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    sent = []

    class _Bot:
        async def send_message(self, chat_id, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(pay, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() - 3600)
            await session.commit()
        await pay.notify_expired()
        await pay.notify_expired()
        await pay.notify_expired()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    assert sent == [1001], f"уведомление отправлено {len(sent)} раз(а) вместо одного"
    assert sub.expiry_notified is True


def test_a_paying_subscriber_is_not_told_about_expiry(run_with_db, monkeypatch):
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    sent = []

    class _Bot:
        async def send_message(self, chat_id, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(pay, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() + 10 * DAY)
            await session.commit()
        await pay.notify_expired()

    run_with_db(scenario)
    assert sent == [], "действующему подписчику сообщили об истечении"


def test_renewing_re_arms_the_expiry_notice(run_with_db, monkeypatch):
    """
    После продления флаг снимается — иначе о следующем истечении промолчим.

    Одноразовость должна быть одноразовой В ПРЕДЕЛАХ периода, а не навсегда.
    """
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    sent = []

    class _Bot:
        async def send_message(self, chat_id, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(pay, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() - 3600)
            await session.commit()
        await pay.notify_expired()
        async with maker() as session:
            await pay.grant(session, 1001, charge_id="again", source="stars", stars=100)
            await session.commit()
        async with maker() as session:
            sub = (await session.execute(select(Subscriber))).scalars().one()
            sub.paid_until = time.time() - 1
            await session.commit()
        await pay.notify_expired()

    run_with_db(scenario)
    assert sent == [1001, 1001], f"о втором истечении не сообщили: отправок {len(sent)}"


def test_expiry_notices_are_silent_while_the_switch_is_off(run_with_db, monkeypatch):
    """
    С выключенной подпиской никого не уведомляем.

    Мерж ветки в main не должен разослать письма об истечении людям, которые
    ничего не покупали, — а строки в таблице к тому моменту уже могут быть,
    например после обкатки.
    """
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", False)
    sent = []

    class _Bot:
        async def send_message(self, chat_id, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(pay, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() - 3600)
            await session.commit()
        await pay.notify_expired()

    run_with_db(scenario)
    assert sent == [], "с выключенным рубильником ушло уведомление"


def test_a_never_paying_user_is_not_told_about_expiry(run_with_db, monkeypatch):
    """
    Тому, кто не платил ни разу, об истечении не сообщают.

    У него paid_until равен нулю, и «подписка закончилась» для него — новость
    о том, чего не было. Заодно это защищает от рассылки всем, кто когда-либо
    нажал /start.
    """
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    sent = []

    class _Bot:
        async def send_message(self, chat_id, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(pay, "bot", _Bot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=0.0)
            await session.commit()
        await pay.notify_expired()

    run_with_db(scenario)
    assert sent == [], "никогда не плативший получил письмо об истечении"


def test_an_undelivered_expiry_notice_is_retried(run_with_db, monkeypatch):
    """
    Не дошло — флаг не ставим, попробуем в следующий раз.

    Пометить молча значит навсегда лишить человека объяснения: сообщение об
    истечении уходит один раз за период, и если этот раз пришёлся на сетевой
    сбой, второго не будет. Он останется без новостей и без причины.
    """
    from app.core.config import settings as cfg
    from app.services import payments as pay

    monkeypatch.setattr(cfg, "ENABLE_SUBSCRIPTIONS", True)
    attempts = []

    class _FlakyBot:
        async def send_message(self, chat_id, **kw):
            attempts.append(chat_id)
            if len(attempts) == 1:
                raise RuntimeError("сеть недоступна")

    monkeypatch.setattr(pay, "bot", _FlakyBot())

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() - 3600)
            await session.commit()
        await pay.notify_expired()
        async with maker() as session:
            after_failure = (
                (await session.execute(select(Subscriber))).scalars().one().expiry_notified
            )
        await pay.notify_expired()
        async with maker() as session:
            after_success = (
                (await session.execute(select(Subscriber))).scalars().one().expiry_notified
            )
        return after_failure, after_success

    after_failure, after_success = run_with_db(scenario)
    assert after_failure is False, (
        "недошедшее уведомление помечено доставленным — второй попытки не будет"
    )
    assert after_success is True
    assert len(attempts) == 2, f"повторной попытки не было: {attempts}"


# ---------- находки ревью перед выкаткой ----------


def test_two_payments_at_once_do_not_lose_a_month(run_with_db):
    """
    Два платежа, пришедшие внахлёст, начисляют оба периода.

    Чтение-изменение-запись здесь теряет деньги: второй обработчик читает
    paid_until ДО чужого коммита и затирает его своим. Проверено
    воспроизведением — вместо шестидесяти дней начислялось тридцать, при двух
    строках в журнале платежей. SQLite конфликта не видит: строка подписчика
    уже существует.
    """
    import asyncio as _asyncio

    async def scenario(maker):
        async with maker() as session:
            _sub(session, user_id=222, paid_until=0.0)
            await session.commit()

        async def pay(charge):
            async with maker() as session:
                await payments.grant(session, 222, charge_id=charge, source="stars", stars=250)
                await session.commit()

        await _asyncio.gather(pay("p1"), pay("p2"))
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    days = (sub.paid_until - time.time()) / DAY
    assert 59 < days <= 60, f"два оплаченных месяца превратились в {days:.0f} дней — платёж потерян"


def test_a_payment_without_a_tariff_does_not_grant_the_widest(run_with_db):
    """
    Платёж с непонятным тарифом не выдаёт самый широкий доступ.

    Проверено воспроизведением: заплативший одну звезду с испорченным payload
    получал min_level=0, то есть «Всё подряд» за 400 звёзд. Умолчание модели
    «ноль» здесь работает против нас, потому что ноль — это МАКСИМУМ доступа.

    Такой платёж возможен не только от злого умысла: тариф мог исчезнуть из
    настроек между выставлением счёта и оплатой.
    """

    async def scenario(maker):
        async with maker() as session:
            granted = await payments.grant(
                session, 333, charge_id="junk", source="stars", stars=1, min_level=None
            )
            await session.commit()
        async with maker() as session:
            return granted, (await session.execute(select(Subscriber))).scalars().one()

    granted, sub = run_with_db(scenario)
    assert sub.min_level == 4, (
        f"без понятного тарифа выдан уровень {sub.min_level}; "
        f"безопасное умолчание — самый УЗКИЙ доступ, а не самый широкий"
    )


def test_the_payment_source_is_recorded_on_the_subscriber(run_with_db):
    """
    Чем платил подписчик — записывается.

    Колонка существовала и комментарий обещал «нужно для разбора платежей», но
    её не заполнял никто: она всегда была пустой. Утверждение в комментарии —
    такое же обязательство, как код.
    """

    async def scenario(maker):
        async with maker() as session:
            await payments.grant(session, 444, charge_id="s1", source="sbp", stars=0)
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    assert run_with_db(scenario).source == "sbp"


def test_a_returning_subscriber_is_unblocked_by_any_command(run_with_db):
    """
    Разблокировавший бота снова получает ленту.

    Флаг ставился при 403 и не снимался НИГДЕ, а /status при этом обещал
    «разблокируйте, и доставка возобновится». Обещание было ложным: платящий
    подписчик, заблокировавший бота на час, оставался без всего навсегда — и
    без уведомления об истечении тоже, потому что оно фильтрует blocked.

    Снимаем на любом сообщении от него: если он написал боту, значит бот не
    заблокирован. Более надёжного признака у нас нет — Telegram не сообщает о
    разблокировке отдельным событием.
    """
    from app.bot.handlers import payment as ph

    class _Msg:
        def __init__(self, user_id):
            self.from_user = type("U", (), {"id": user_id})()
            self.replies = []

        async def answer(self, text, **kw):
            self.replies.append(text)

    async def scenario(maker):
        async with maker() as session:
            sub = Subscriber(
                user_id=1001,
                min_level=3,
                paid_until=time.time() + 10 * DAY,
                created_at=time.time() - DAY,
                blocked=True,
            )
            session.add(sub)
            await session.commit()
        await ph.cmd_status(_Msg(1001))
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    assert sub.blocked is False, "подписчик написал боту, значит не блокирует его — а флаг остался"


# ---------- возвраты ----------


def test_a_refund_takes_the_days_back(run_with_db):
    """
    Возврат отбирает начисленные дни.

    Без этого возврат — бесплатная подписка, повторяемая сколько угодно раз:
    заплатил, получил месяц, попросил деньги назад через поддержку Telegram,
    доступ остался. Наше согласие на возврат при этом не требуется.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=0.0)
            await session.commit()
        async with maker() as session:
            await payments.grant(session, 1001, charge_id="r1", source="stars", stars=250)
            await session.commit()
        async with maker() as session:
            taken = await payments.revoke(session, 1001, charge_id="r1")
            await session.commit()
        async with maker() as session:
            return taken, (await session.execute(select(Subscriber))).scalars().one()

    taken, sub = run_with_db(scenario)
    assert taken is True
    assert not subscriptions.is_active(sub), (
        f"после возврата подписка ещё жива: осталось "
        f"{(sub.paid_until - time.time()) / DAY:.1f} дней"
    )


def test_a_refund_only_takes_back_what_that_payment_gave(run_with_db):
    """
    Возврат одного платежа не отбирает оплаченное другим.

    Подписчик мог платить дважды; вернуть ему второй платёж — не повод
    аннулировать первый.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=0.0)
            await session.commit()
        for cid in ("a", "b"):
            async with maker() as session:
                await payments.grant(session, 1001, charge_id=cid, source="stars", stars=250)
                await session.commit()
        async with maker() as session:
            await payments.revoke(session, 1001, charge_id="b")
            await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    sub = run_with_db(scenario)
    left = (sub.paid_until - time.time()) / DAY
    assert 29 < left <= 30, (
        f"возврат второго платежа оставил {left:.1f} дней, а должен был оставить "
        f"тридцать от первого"
    )


def test_an_unknown_refund_changes_nothing(run_with_db):
    """
    Возврат платежа, которого мы не знаем, ничего не отбирает.

    Иначе подделанное или запоздавшее событие могло бы срезать оплаченное.
    """

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=time.time() + 10 * DAY)
            await session.commit()
        async with maker() as session:
            taken = await payments.revoke(session, 1001, charge_id="неизвестный")
            await session.commit()
        async with maker() as session:
            return taken, (await session.execute(select(Subscriber))).scalars().one()

    taken, sub = run_with_db(scenario)
    assert taken is False
    assert (sub.paid_until - time.time()) / DAY > 9


def test_the_same_refund_does_not_take_days_twice(run_with_db):
    """Повтор события о возврате не отбирает дни второй раз."""

    async def scenario(maker):
        async with maker() as session:
            _sub(session, paid_until=0.0)
            await session.commit()
        for cid in ("a", "b"):
            async with maker() as session:
                await payments.grant(session, 1001, charge_id=cid, source="stars", stars=250)
                await session.commit()
        for _ in range(3):
            async with maker() as session:
                await payments.revoke(session, 1001, charge_id="b")
                await session.commit()
        async with maker() as session:
            return (await session.execute(select(Subscriber))).scalars().one()

    left = (run_with_db(scenario).paid_until - time.time()) / DAY
    assert 29 < left <= 30, f"тройной повтор возврата срезал лишнее: {left:.1f} дней"
