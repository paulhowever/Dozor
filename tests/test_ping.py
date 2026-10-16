"""
Пинги внешнему сторожу: «эта работа сделана».

Отдельно от пульса в data/alive.json, и это по существу. Пульс говорит «процесс
жив и пишет на диск» — его читает шелл-сторож на хосте. Здесь другое: работа,
которая обязана случаться по расписанию, отчитывается сама, и отсутствие отчёта
поднимает тревогу у того, кто не умрёт вместе с ботом.

Главный инвариант: пинг НИКОГДА не ломает работу, о которой отчитывается.
Мониторинг, способный уронить дайджест, хуже отсутствующего.
"""
import asyncio
import logging

import httpx
import pytest

from app.services import ping


class _Recorder:
    """Двойник HTTP-клиента: помнит адреса, умеет падать."""

    def __init__(self, fail=False):
        self.urls = []
        self.fail = fail

    # Подменяется как АТРИБУТ класса, а не метод: экземпляр не является
    # дескриптором, поэтому httpx зовёт его без self клиента.
    async def __call__(self, url, **kw):
        self.urls.append(url)
        if self.fail:
            raise httpx.ConnectTimeout("сеть недоступна")
        return type("R", (), {"status_code": 200,
                              "raise_for_status": lambda self: None})()


@pytest.fixture
def http(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(httpx.AsyncClient, "get", rec)
    return rec


# ---------- сам пинг ----------

def test_an_empty_address_makes_no_request(http):
    """
    Пустой адрес — функция выключена, а не сломана.

    Так монитор включается настройкой в .env и не требует правки кода. И так же
    он выключен на машине разработчика: тесты и локальные прогоны не должны
    стучаться к внешнему сервису.
    """
    assert asyncio.run(ping.report("", "дайджест")) is False
    assert http.urls == [], f"при пустом адресе ушёл запрос: {http.urls}"


def test_a_successful_ping_reports_success(http):
    assert asyncio.run(ping.report("https://ping.test/ok", "дайджест")) is True
    assert http.urls == ["https://ping.test/ok"]


def test_a_network_failure_never_reaches_the_caller(monkeypatch, caplog):
    """
    Сбой пинга не имеет права уронить работу, о которой он отчитывается.

    Дайджест уже отправлен в канал, когда мы идём отчитываться. Исключение
    отсюда прошло бы сквозь джобу наружу, и в логе осталась бы ошибка сети
    вместо работы — то есть мониторинг сам создал бы аварию, которую должен
    ловить.
    """
    rec = _Recorder(fail=True)
    monkeypatch.setattr(httpx.AsyncClient, "get", rec)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(ping.report("https://ping.test/x", "дайджест")) is False
    assert "дайджест" in caplog.text, (
        f"о несостоявшемся пинге нигде не сказано: {caplog.text[:200]}")


# ---------- монитор «утренний дайджест ушёл» ----------

@pytest.fixture
def _quiet_scheduler(monkeypatch):
    """Утренний выпуск без настоящей отправки: подменяем сам дайджест."""
    from app.services import digest as digest_module

    calls = {}

    def make(outcome, boom=False):
        async def fake(self, force=False):
            calls["force"] = force
            if boom:
                raise RuntimeError("канал недоступен")
            return outcome
        monkeypatch.setattr(digest_module.DigestService, "generate_digest", fake)
        return calls
    return make


@pytest.mark.parametrize("outcome, should_ping, note", [
    ("SENT", True, "выпуск ушёл"),
    ("NOTHING", True, "ночь была пустой — это не отказ"),
    ("FAILED", False, "отправка не удалась — отчитываться не о чем"),
])
def test_the_morning_digest_reports_only_when_it_finished(
        _quiet_scheduler, http, monkeypatch, outcome, should_ping, note):
    """
    Отчитываемся о том, что джоба ОТРАБОТАЛА, а не что что-то отправлено.

    «Ночью не нашлось ни одной новости» — законный исход, и считать его
    отказом значило бы будить владельца за тихую ночь: сторож, на чью ругань
    перестали смотреть, хуже отсутствующего. А вот FAILED — это именно та
    поломка, о которой сейчас не узнаёт никто: уведомления о несостоявшемся
    утреннем выпуске в проекте нет вовсе.
    """
    from app.core.config import settings as cfg
    from app.services import digest as digest_module
    from app.services import scheduler as sched

    monkeypatch.setattr(cfg, "PING_DIGEST_URL", "https://ping.test/digest")
    _quiet_scheduler(getattr(digest_module.DigestOutcome, outcome))
    asyncio.run(sched.morning_digest())

    if should_ping:
        assert http.urls == ["https://ping.test/digest"], f"{note}: отчёта нет"
    else:
        assert http.urls == [], f"{note}: отчитались зря — {http.urls}"


def test_a_crashing_digest_does_not_report_success(_quiet_scheduler, http, monkeypatch):
    """Исключение внутри выпуска — тем более не повод отчитываться."""
    from app.core.config import settings as cfg
    from app.services import scheduler as sched

    monkeypatch.setattr(cfg, "PING_DIGEST_URL", "https://ping.test/digest")
    _quiet_scheduler(None, boom=True)
    with pytest.raises(RuntimeError):
        asyncio.run(sched.morning_digest())
    assert http.urls == [], f"отчитались об упавшем выпуске: {http.urls}"


# ---------- монитор «источники отвечают» ----------

def test_sources_are_reported_while_they_all_answer(http, monkeypatch):
    """
    Пингуем, ПОКА всё хорошо, — та же схема, что у шелл-сторожа.

    Молчащий источник сейчас виден только в логе и в панели, которую надо
    открыть самому. Карточка «за сутки ни одной новости» не поможет: она
    срабатывает лишь когда пустыми оказались ВСЕ сутки, а при пяти живых
    источниках из шести день пустым не будет.
    """
    from app.core.config import settings as cfg
    from app.services import scheduler as sched

    monkeypatch.setattr(cfg, "PING_SOURCES_URL", "https://ping.test/sources")
    sched._empty_polls.clear()
    asyncio.run(sched.report_sources())
    assert http.urls == ["https://ping.test/sources"]


def test_a_silent_source_stops_the_report(http, monkeypatch):
    """
    Замолчавший источник прекращает отчёты, и сторож будит.

    Порог тот же, по которому парсер уже кричит в лог: заводить здесь второй
    ответ на вопрос «молчит ли источник» значило бы получить два определения,
    которые однажды разъедутся.
    """
    from app.core.config import settings as cfg
    from app.services import scheduler as sched

    monkeypatch.setattr(cfg, "PING_SOURCES_URL", "https://ping.test/sources")
    sched._empty_polls.clear()
    sched._empty_polls["Sovsport"] = sched.EMPTY_POLL_THRESHOLD
    asyncio.run(sched.report_sources())
    assert http.urls == [], f"источник молчит, а мы отчитались: {http.urls}"
    sched._empty_polls.clear()


def test_a_single_empty_poll_is_not_treated_as_death(http, monkeypatch):
    """
    Один пустой опрос — это шум, а не поломка.

    Обратная сторона: если отчёты прекращать от любого нуля, тревога станет
    ежедневной и на неё перестанут смотреть.
    """
    from app.core.config import settings as cfg
    from app.services import scheduler as sched

    monkeypatch.setattr(cfg, "PING_SOURCES_URL", "https://ping.test/sources")
    sched._empty_polls.clear()
    sched._empty_polls["Sovsport"] = 1
    asyncio.run(sched.report_sources())
    assert http.urls == ["https://ping.test/sources"], "один пустой опрос погасил отчёт"
    sched._empty_polls.clear()


def test_the_source_report_is_scheduled(monkeypatch):
    """Написанная, но не подключённая джоба неотличима от исправной."""
    from app.services import scheduler as sched

    registered = []
    monkeypatch.setattr(sched.scheduler, "add_job",
                        lambda *a, **kw: registered.append(kw.get("id")))
    monkeypatch.setattr(sched.scheduler, "start", lambda: None)
    sched.setup_scheduler()
    assert "sources_report" in registered, f"джоба не заведена: {registered}"
