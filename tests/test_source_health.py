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


def test_escalates_only_at_threshold(caplog):
    """Ругаемся на пороге, а не на каждом пустом опросе — иначе лог зашумится."""
    with caplog.at_level(logging.ERROR, logger="Scheduler"):
        for _ in range(scheduler.EMPTY_POLL_THRESHOLD - 1):
            _run(scheduler.run_parser(_Silent, "Dead"))
        assert not caplog.records

        _run(scheduler.run_parser(_Silent, "Dead"))
        assert len(caplog.records) == 1
        assert "Dead" in caplog.records[0].message
