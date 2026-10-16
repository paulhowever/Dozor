"""
Тесты слежения за молчащими источниками.

Championat отдавал 404 неизвестно сколько времени и выглядел в точности как
затишье в новостях. Счётчик пустых опросов — единственное, что отличает
сломанный источник от спокойного дня.
"""

import asyncio
import logging

import pytest

from app.services import scheduler


@pytest.fixture(autouse=True)
def _clear_counter():
    scheduler._empty_polls.clear()
    yield
    scheduler._empty_polls.clear()


class _Silent:
    """Источник, который ничего не отдаёт: мёртвый URL, 403, сменившаяся вёрстка."""

    async def poll(self):
        return []

    async def save_items(self, source, items):
        pass


class _Working:
    async def poll(self):
        return [("https://example.com/1", "Заголовок", None)]

    async def save_items(self, source, items):
        pass


def _run(coro):
    return asyncio.run(coro)


def test_silent_source_is_counted():
    for _ in range(3):
        _run(scheduler.run_parser(_Silent, "Dead"))
    assert scheduler.source_health() == {"Dead": 3}


def test_working_source_is_not_reported():
    _run(scheduler.run_parser(_Working, "Alive"))
    assert scheduler.source_health() == {}


def test_counter_resets_after_recovery():
    for _ in range(scheduler.EMPTY_POLL_THRESHOLD + 1):
        _run(scheduler.run_parser(_Silent, "Flaky"))
    assert scheduler.source_health()["Flaky"] > scheduler.EMPTY_POLL_THRESHOLD

    _run(scheduler.run_parser(_Working, "Flaky"))
    assert scheduler.source_health() == {}


def test_sources_are_tracked_independently():
    _run(scheduler.run_parser(_Silent, "Dead"))
    _run(scheduler.run_parser(_Working, "Alive"))
    _run(scheduler.run_parser(_Silent, "Dead"))
    assert scheduler.source_health() == {"Dead": 2}


def test_no_sources_ping_while_alarmed(monkeypatch):
    """
    Пока владельцу висит тревога о молчащем источнике, отчёт «все источники
    отвечают» не уходит. Замёрзшая лента пустых опросов не даёт, поэтому
    счётчик её не видит — ответ на вопрос «болен ли источник» один, и это
    sick_sources(), а не два правила, которые однажды разойдутся.
    """
    import json
    import time

    from app.core.config import settings
    from app.services import ping, source_watch

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    reports = []

    async def fake_report(url, what):
        reports.append(what)
        return True

    monkeypatch.setattr(ping, "report", fake_report)
    _run(scheduler.report_sources())
    assert len(reports) == 1, "контроль: без тревоги отчёт уходит"

    now = time.time()
    source_watch.PATH.write_text(
        json.dumps(
            {"Sportsdaily": {"last_new_at": now - 6 * 3600, "alarmed": now - 6 * 3600, "seen": {}}}
        ),
        encoding="utf-8",
    )
    source_watch.reset()
    source_watch.watch("Sportsdaily", 5)  # как при старте, из setup_scheduler
    _run(scheduler.report_sources())
    assert len(reports) == 1, "источник в тревоге, а отчёт «все отвечают» ушёл"


# ---------- ожидание опросов при остановке ----------


class _Slow:
    """Опрос, который успевает сохранить новости, но не мгновенно."""

    finished = False

    async def poll(self):
        await asyncio.sleep(0.3)
        return []

    async def save_items(self, source, items):
        type(self).finished = True


def test_wait_for_polls_waits_for_an_inflight_poll():
    """
    Регрессия: shutdown(wait=True) у AsyncIOScheduler ничего не ждёт, а
    отменяет корутину — в исходниках APScheduler так и написано. Отмена посреди
    save_items оставила бы новость в базе без отправленного алерта, потому что
    алерты рассылаются уже после коммита.
    """
    _Slow.finished = False

    async def scenario():
        task = asyncio.create_task(scheduler.run_parser(_Slow, "Slow"))
        await asyncio.sleep(0.05)  # даём опросу начаться
        assert not _Slow.finished, "иначе тест ничего не проверяет"
        await scheduler.wait_for_polls(timeout=5)
        return task

    task = asyncio.run(scenario())
    assert _Slow.finished, "опрос обязан был доработать до конца"
    assert task.done()


def test_wait_for_polls_returns_at_once_when_idle():
    _run(scheduler.wait_for_polls(timeout=5))


def test_wait_for_polls_gives_up_on_timeout(caplog):
    """Зависший источник не должен держать остановку бесконечно."""

    class _Hanging:
        async def poll(self):
            await asyncio.sleep(30)
            return []

        async def save_items(self, source, items):
            pass

    async def scenario():
        task = asyncio.create_task(scheduler.run_parser(_Hanging, "Hanging"))
        await asyncio.sleep(0.05)
        with caplog.at_level(logging.WARNING, logger="Scheduler"):
            await scheduler.wait_for_polls(timeout=0.2)
        task.cancel()
        return caplog.records

    records = asyncio.run(scenario())
    assert any("did not finish" in r.message for r in records)


def test_escalates_only_at_threshold(caplog):
    """Ругаемся на пороге, а не на каждом пустом опросе — иначе лог зашумится."""
    with caplog.at_level(logging.ERROR, logger="Scheduler"):
        for _ in range(scheduler.EMPTY_POLL_THRESHOLD - 1):
            _run(scheduler.run_parser(_Silent, "Dead"))
        assert not caplog.records

        _run(scheduler.run_parser(_Silent, "Dead"))
        assert len(caplog.records) == 1
        assert "Dead" in caplog.records[0].message


def test_tracked_jobs_are_waited_for_on_shutdown():
    """
    Раньше остановка ждала только опросы. Отмена повтора между отправкой и
    снятием долга даёт дубль в канале, отмена дайджеста — повтор всего выпуска,
    и оба этих случая оставались открытыми.
    """
    started = asyncio.Event()
    finished = []

    async def slow_job():
        started.set()
        await asyncio.sleep(0.2)
        finished.append("done")

    async def main():
        task = asyncio.create_task(scheduler.tracked(slow_job)())
        await started.wait()
        await scheduler.wait_for_jobs(timeout=5)
        assert finished == ["done"], "остановка не дождалась джобы"
        await task

    _run(main())


def test_a_finished_job_leaves_no_trace():
    """Иначе множество растёт вечно и остановка ждёт давно ушедшие задачи."""

    async def quick():
        return None

    async def main():
        await scheduler.tracked(quick)()
        assert not scheduler._running_jobs

    _run(main())


def test_every_cancellable_job_is_tracked():
    """
    В планировщике перечислены три места, где отмена корутины при остановке
    опасна. Четвёртое — вечерний опрос — обёртки не получило, и заметить это
    было нечем: обёртка проверялась отдельно от регистрации.
    """
    from app.core.config import settings

    # Список джоб не перечисляем руками: именно так и пропустили morning_digest —
    # тест спрашивал про две из четырёх. Проверяем ВСЕ, что регистрируются с id.
    registered = {}

    class _Collector:
        def add_job(self, func, *args, **kwargs):
            if kwargs.get("id"):
                # Запоминаем и триггер: тип расписания — часть поведения, а не
                # деталь регистрации.
                registered[kwargs["id"]] = (func, args[0] if args else None)

        def start(self):
            pass

    collector = _Collector()
    original, scheduler.scheduler = scheduler.scheduler, collector
    try:
        scheduler.setup_scheduler()
    finally:
        scheduler.scheduler = original

    assert set(registered) >= {"alert_retry", "digest", "daily_review", "morning_digest"}, (
        f"не все джобы зарегистрированы: {sorted(registered)}"
    )

    # Обёрнутая функция — это замыкание tracked.<locals>.run; необёрнутая
    # сохраняет собственное имя. Различаем по имени, а не по списку в тесте.
    for job_id, (func, _trigger) in sorted(registered.items()):
        assert getattr(func, "__name__", "") == "run", (
            f"джоба {job_id} зарегистрирована без tracked "
            f"(функция {getattr(func, '__name__', func)!r}) — остановка её не дождётся"
        )
    assert settings.DAILY_REVIEW_HOUR  # настройка на месте, иначе джоба не встанет


def test_the_daily_review_is_not_scheduled_by_the_clock():
    """
    Крон ловит момент, и на спящем маке момента нет: 13 сентября джоба была
    должна в 22:00:00, процесс получил управление в 22:01:13, и допуск в
    тридцать секунд её снял. За двое суток карточка не ушла ни разу.

    На таком хосте расписание обязано быть проверкой состояния по интервалу, а
    не попаданием в минуту.
    """
    registered = {}

    class _Collector:
        def add_job(self, func, *args, **kwargs):
            if kwargs.get("id"):
                registered[kwargs["id"]] = (func, args[0] if args else None, kwargs)

        def start(self):
            pass

    original, scheduler.scheduler = scheduler.scheduler, _Collector()
    try:
        scheduler.setup_scheduler()
    finally:
        scheduler.scheduler = original

    func, trigger, kwargs = registered["daily_review"]
    assert trigger == "interval", (
        f"вечерний опрос зарегистрирован как {trigger!r} — на спящем хосте "
        f"попадание в минуту не работает, нужна проверка состояния"
    )
    assert kwargs.get("minutes"), "интервальная джоба без периода"
    assert getattr(func, "__name__", "") == "run", "и по-прежнему под tracked"


def test_interval_jobs_start_at_once_after_a_restart(monkeypatch):
    """
    Интервальные джобы проверяют своё дело сразу при старте, а не через интервал.

    APScheduler без next_run_time отсчитывает интервал ОТ МОМЕНТА ЗАПУСКА.
    На маке это было незаметно — он и так просыпался рывками. На сервере
    перезапуск означает деплой или ребут, и каждый такой перезапуск молча
    съедал окно: 15 сентября контейнер стартовал в 11:01, а джоба дайджеста
    впервые проснулась бы в 11:31, при том что последний выпуск был в 10:22.
    Три выкатки за день — до полутора часов тишины сверх обычной.

    Парсеры от этого защищены явно, остальные интервальные джобы — нет. Крону
    (утренний выпуск) next_run_time не нужен и не ставится: у него есть свой
    момент.
    """
    from datetime import datetime

    from app.core.config import settings as cfg

    # Рубильники включены ВСЕ: джоба, которую видно только при включённой
    # функции, иначе остаётся вне проверки — а это ровно то место, где
    # появляется новый код. Проверено на себе: джоба рассылки подписчикам
    # приехала без next_run_time и тест этого не заметил.
    for name in dir(cfg):
        if name.startswith("ENABLE_"):
            monkeypatch.setattr(cfg, name, True, raising=False)

    registered = {}

    class _Collector:
        def add_job(self, func, *args, **kwargs):
            if kwargs.get("id"):
                registered[kwargs["id"]] = (args[0] if args else None, kwargs)

        def start(self):
            pass

    original, scheduler.scheduler = scheduler.scheduler, _Collector()
    try:
        scheduler.setup_scheduler()
    finally:
        scheduler.scheduler = original

    interval_jobs = {job_id for job_id, (trigger, _) in registered.items() if trigger == "interval"}
    assert interval_jobs, f"интервальных джоб не нашлось вовсе: {sorted(registered)}"

    for job_id in sorted(interval_jobs):
        _trigger, kwargs = registered[job_id]
        start = kwargs.get("next_run_time")
        assert isinstance(start, datetime), (
            f"джоба {job_id} без next_run_time: после перезапуска она впервые "
            f"проснётся только через свой интервал, и окно пропадёт молча"
        )


def test_setup_registers_only_the_watched_sources(monkeypatch):
    """
    Сторож узнаёт охраняемые источники при старте, из того же вызова, что
    заводит опрос. Выключенный рубильником источник не регистрируется — его
    старая тревога не висит в панели; источник без порога (Sport24) снимается
    с охраны вместе с записью в файле.
    """
    import json
    import time

    from app.core.config import settings
    from app.services import source_watch

    monkeypatch.setattr(settings, "ADMIN_IDS_STR", "42")
    for flag in (
        "ENABLE_CHAMPIONAT",
        "ENABLE_SPORTEXPRESS",
        "ENABLE_SOVSPORT",
        "ENABLE_SPORTSRU",
        "ENABLE_SPORT24",
    ):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, "ENABLE_SPORTSDAILY", False)
    now = time.time()
    source_watch.PATH.write_text(
        json.dumps(
            {
                name: {"last_new_at": now - 9 * 3600, "alarmed": now - 9 * 3600, "seen": {}}
                for name in ("Sportsdaily", "SportsRu", "Sport24")
            }
        ),
        encoding="utf-8",
    )
    source_watch.reset()

    class _Collector:
        def add_job(self, *args, **kwargs):
            pass

        def start(self):
            pass

    original, scheduler.scheduler = scheduler.scheduler, _Collector()
    try:
        scheduler.setup_scheduler()
    finally:
        scheduler.scheduler = original

    assert source_watch.alarmed() == {"SportsRu"}, (
        "тревоги — только у включённых охраняемых источников"
    )
    on_disk = json.loads(source_watch.PATH.read_text(encoding="utf-8"))
    assert "Sport24" not in on_disk, "источник без порога остался в файле"
