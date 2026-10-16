import asyncio
import logging
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings
from app.services import daily_review, delivery, heartbeat, payments, ping, source_watch
from app.services.alerts import alert_service
from app.services.digest import DigestOutcome, DigestService
from app.services.parser.championat import ChampionatParser
from app.services.parser.sovsport import SovsportParser
from app.services.parser.sport24 import Sport24Parser
from app.services.parser.sportexpress import SportExpressParser
from app.services.parser.sportsdaily import SportsdailyParser
from app.services.parser.sportsru import SportsRuParser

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


def sick_sources() -> set[str]:
    """
    Единственный ответ на вопрос «болен ли источник» — для /admin и report_sources.

    Объединение двух разных сигналов. Пустые опросы от EMPTY_POLL_THRESHOLD
    подряд — минуты, видны в логе. Тревога о тишине из source_watch — часы, ушла
    владельцу в личку: замёрзшая лента пустых опросов не даёт вовсе. Панель не
    должна говорить «здоров», когда личка говорит «молчит».
    """
    empty = {source for source, n in _empty_polls.items() if n >= EMPTY_POLL_THRESHOLD}
    return empty | source_watch.alarmed()


# Джобы, выполняющиеся прямо сейчас. Нужны при остановке: у AsyncIOScheduler
# shutdown(wait=True) — пустышка, в исходниках APScheduler так и написано
# («There is no way to honor wait=True without converting this method into a
# coroutine method»), и вместо ожидания он ОТМЕНЯЕТ корутину.
#
# Отмена опасна в трёх местах, и все три сюда попадают:
#   * опрос — save_items коммитит новости и лишь потом рассылает алерты; отмена
#     между этими шагами оставляет новость с непогашенным долгом. Насмерть это
#     больше не теряется, но алерт придёт позже или спишется просроченным;
#   * повтор — отмена между отправкой и снятием долга даст дубль в канале;
#   * дайджест — отмена между отправкой и пометкой «отправлено» повторит весь
#     выпуск.
# Раньше отслеживались только опросы, и два других случая оставались открытыми.
_running_jobs = set()


async def wait_for_jobs(timeout: float = 20.0):
    """Дождаться джоб, начатых до остановки. По таймауту — сдаться."""
    pending = set(_running_jobs)
    if not pending:
        return
    log.info(f"Waiting for {len(pending)} job(s) in flight...")
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if still_running:
        log.warning(f"{len(still_running)} job(s) did not finish in {timeout}s, dropping them")


# Прежнее имя: им пользуется main.py и тесты, менять ради переименования нечего.
wait_for_polls = wait_for_jobs


def tracked(coro_fn):
    """
    Обернуть корутину джобы так, чтобы остановка её дождалась.

    Обёртка, а не декоратор на месте: retry_pending и generate_digest —
    методы сервисов, и знать про планировщик им незачем.
    """

    async def run(*args, **kwargs):
        task = asyncio.current_task()
        if task is not None:
            _running_jobs.add(task)
        try:
            return await coro_fn(*args, **kwargs)
        finally:
            _running_jobs.discard(task)

    return run


async def run_parser(parser_cls, source_name):
    """Опрос источника под учётом остановки. Имя оставлено ради тестов."""
    await tracked(_poll_and_save)(parser_cls, source_name)


async def _poll_and_save(parser_cls, source_name):
    parser = parser_cls()
    # 6 источников раз в минуту — 8600 строк в сутки ни о чём.
    # Живость видна по сохранённым новостям и по /admin, а поломка —
    # по счётчику пустых опросов.
    log.debug(f"Starting poll for {source_name}")
    items = await parser.poll()

    # Опрос состоялся — процесс работает и сеть есть. Отметка ставится здесь, а
    # не в save_items: та возвращается сразу при пустой пачке, а пустой улов —
    # это не отсутствие жизни. В тихие часы пульс обязан продолжать биться,
    # иначе сторож начнёт ругаться впустую, и на его ругань перестанут смотреть.
    #
    # Про диск эта отметка НЕ говорит ничего: она ставится, даже когда база
    # открыта только на чтение. Доказательство диска — вторая отметка, её
    # ставит save_items после удачного коммита.
    heartbeat.polled()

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

    # Сторож тишины — до save_items, а не после: здоровье источника не должно
    # зависеть от базы. Стой он после, save_items, бросающий исключение,
    # ослеплял бы сторожа на всё время сбоя базы, и источник, умерший в эти
    # часы, не заметил бы никто. getattr — потому что тестовые парсеры
    # BaseParser не наследуют.
    await source_watch.observe(source_name, items, getattr(parser_cls, "SILENCE_HOURS", None))

    await parser.save_items(source_name, items)


async def morning_digest():
    """Send accumulated night digest at 08:00"""
    log.info("Morning digest triggered (08:00)")
    service = DigestService()
    outcome = await service.generate_digest(force=True)

    # Отчитываемся о том, что джоба ОТРАБОТАЛА, а не что что-то отправлено.
    # «Ночью не нашлось ни одной новости» — законный исход: считать его отказом
    # значило бы будить владельца за тихую ночь, а сторож, на чью ругань
    # перестали смотреть, хуже отсутствующего.
    #
    # А вот несостоявшийся утренний выпуск — это поломка, о которой сегодня не
    # узнаёт НИКТО: уведомления на этот случай в проекте нет вовсе, и канал
    # просто выглядит тихим с утра.
    #
    # Исключение сюда не доходит намеренно: при падении выпуска отчёта не
    # будет, и тревогу поднимет отсутствие пинга.
    if outcome is not DigestOutcome.FAILED:
        await ping.report(settings.PING_DIGEST_URL, "утренний дайджест")
    return outcome


async def report_sources():
    """
    Отчитаться, ПОКА все источники отвечают.

    Пинг ждёт приёмник по PING_SOURCES_URL, которого пока нет. Самому владельцу о тишине источника пишет source_watch, в
    личку; вечерняя карточка «за сутки ни одной новости» тут не помогает —
    при пяти живых источниках из шести день пустым не будет.

    Схема та же, что у шелл-сторожа: молчим, когда плохо, и тревогу поднимает
    сторона, которая не умрёт вместе с ботом.

    Вопросов о здоровье источника два, и они разные. «Опрос ничего не вернул»
    — минуты, счётчик пустых опросов, строка в логе. «Источник не дал нового»
    — часы, source_watch, личка владельцу: замёрзшая лента отвечает исправно, и
    первый вопрос её не видит. Ответ же на вопрос «болен ли источник» один —
    sick_sources(), его же читает /admin. Два определения однажды разъехались
    бы — этот класс ошибки в проекте уже случался.
    """
    sick = sick_sources()
    if sick:
        log.warning(
            f"Not reporting healthy sources: {sorted(sick)} are sick "
            f"({EMPTY_POLL_THRESHOLD}+ empty polls or a silence alarm)"
        )
        return False
    return await ping.report(settings.PING_SOURCES_URL, "опрос источников")


def _at_once():
    """
    Момент первого запуска — «прямо сейчас».

    APScheduler без next_run_time отсчитывает интервал ОТ ЗАПУСКА процесса.
    На маке это терялось в общем шуме: он и так просыпался рывками. На сервере
    перезапуск — это деплой или ребут, и каждый молча съедал окно: 15 сентября
    контейнер стартовал в 11:01, а дайджест впервые проснулся бы в 11:31, при
    последнем выпуске в 10:22. Три выкатки за день складывались в полтора часа
    тишины сверх обычной.

    Парсеры это делали с самого начала, остальные интервальные джобы — нет.
    """
    return datetime.now(ZoneInfo(settings.TZ))


def _add_source(parser_cls, source_name: str, seconds: int) -> None:
    """
    Завести опрос источника и сразу сказать сторожу тишины, что за ним следим.

    Одним вызовом, а не двумя списками: сторож заранее знает охраняемые
    источники, и панель видит их тревоги из файла ещё до первого опроса после
    рестарта. Выключенный рубильником источник сюда не попадает — его старая
    тревога не висит в панели вечно; снятый с охраны (порог None) стирается из
    состояния вместе с тревогой.
    """
    scheduler.add_job(
        run_parser,
        "interval",
        next_run_time=datetime.now(ZoneInfo(settings.TZ)),
        seconds=seconds,
        args=[parser_cls, source_name],
    )
    source_watch.watch(source_name, getattr(parser_cls, "SILENCE_HOURS", None))


def setup_scheduler():
    # Parsers (interval-based)
    if settings.ENABLE_CHAMPIONAT:
        _add_source(ChampionatParser, "Championat", settings.CHAMPIONAT_INTERVAL)

    if settings.ENABLE_SPORTEXPRESS:
        _add_source(SportExpressParser, "SportExpress", settings.SPORTEXPRESS_INTERVAL)

    if settings.ENABLE_SPORTSDAILY:
        _add_source(SportsdailyParser, "Sportsdaily", settings.SPORTSDAILY_INTERVAL)

    if settings.ENABLE_SOVSPORT:
        _add_source(SovsportParser, "Sovsport", settings.SOVSPORT_INTERVAL)

    if settings.ENABLE_SPORTSRU:
        _add_source(SportsRuParser, "SportsRu", settings.SPORTSRU_INTERVAL)

    if settings.ENABLE_SPORT24:
        _add_source(Sport24Parser, "Sport24", settings.SPORT24_INTERVAL)

    # Досылка сорвавшихся алертов. Отдельной джобой, а не внутри опроса:
    # долг мог остаться после падения процесса между коммитом и отправкой, и
    # тогда его некому забрать — опрос про ту новость уже не вспомнит.
    scheduler.add_job(
        tracked(alert_service.retry_pending),
        "interval",
        next_run_time=_at_once(),
        minutes=settings.ALERT_RETRY_INTERVAL_MINUTES,
        id="alert_retry",
    )

    # Regular digest (interval)
    digest_service = DigestService()
    scheduler.add_job(
        tracked(digest_service.generate_digest),
        "interval",
        next_run_time=_at_once(),
        minutes=settings.DIGEST_WINDOW_MINUTES,
        id="digest",
    )

    # Вечерний вопрос владельцу. Не крон, а проверка состояния по интервалу.
    #
    # Кроном он не сработал ни разу за двое суток: мак просыпается на минуту из
    # шестнадцати, 13 сентября джоба была должна в 22:00:00, процесс получил
    # управление в 22:01:13, и misfire_grace_time в тридцать секунд её снял.
    # Момент на спящем хосте поймать нельзя — можно только спросить «за какие
    # сутки итогов ещё нет», и тогда пропущенный вечер догоняется первым же
    # пробуждением.
    scheduler.add_job(
        tracked(daily_review.ask_if_due),
        "interval",
        next_run_time=_at_once(),
        minutes=settings.DAILY_REVIEW_CHECK_MINUTES,
        id="daily_review",
    )
    log.info(
        f"Daily review: checking every {settings.DAILY_REVIEW_CHECK_MINUTES} min "
        f"whether the card for a finished day is still missing"
    )

    # Рассылка подписчикам. Регистрируется ТОЛЬКО при включённом рубильнике:
    # джоба, которую видно в расписании, читается как работающая функция, а
    # мерж ветки в main не должен добавлять на боевой бот даже холостых
    # пробуждений.
    #
    # tracked — по той же причине, что у остальных: рассылка отправляет и лишь
    # потом помечает отправленное. Отмена между этими шагами оставит строку в
    # состоянии sending навсегда, и новость для подписчика пропадёт молча.
    if settings.ENABLE_SUBSCRIPTIONS:
        scheduler.add_job(
            tracked(delivery.deliver_pending),
            "interval",
            next_run_time=_at_once(),
            minutes=settings.SUBSCRIPTION_DELIVERY_MINUTES,
            id="subscription_delivery",
        )
        log.info(f"Subscription delivery: every {settings.SUBSCRIPTION_DELIVERY_MINUTES} min")

        # Уведомление об истечении. Раз в два часа, а не раз в минуту: точность
        # тут не нужна вовсе, а лишние пробуждения ради письма, которое каждому
        # уходит один раз за период, — пустая работа.
        scheduler.add_job(
            tracked(payments.notify_expired),
            "interval",
            next_run_time=_at_once(),
            hours=2,
            id="subscription_expiry",
        )

    # Отчёт о живых источниках. Интервал вдвое короче периода проверки у
    # сторожа: одна пропущенная попытка не должна поднимать тревогу.
    scheduler.add_job(
        tracked(report_sources),
        "interval",
        next_run_time=_at_once(),
        minutes=5,
        id="sources_report",
    )

    # Morning digest (cron at 08:00 MSK) - sends accumulated night news.
    # tracked — по той же причине, что и у остальных: утренний выпуск отправляет
    # сообщения и лишь потом помечает отправленное, и отмена между этими шагами
    # повторит весь выпуск. Единственная джоба, которая обёртки не получила,
    # хотя опаснее прочих: за ночь в ней копится всё.
    scheduler.add_job(
        tracked(morning_digest),
        CronTrigger(hour=settings.MORNING_DIGEST_HOUR, minute=0, timezone=settings.TZ),
        id="morning_digest",
    )
    log.info(f"Morning digest scheduled at {settings.MORNING_DIGEST_HOUR}:00 {settings.TZ}")

    scheduler.start()
