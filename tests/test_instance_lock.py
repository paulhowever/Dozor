"""
Один процесс бота на машину (B1 архитектурного ревью).

Два экземпляра с одним токеном каждый опрашивают источники и шлют в канал сам:
замер 2 октября — два алерта на одну новость и два выпуска на двенадцать
новостей. Защита обязана отпускать блокировку со смертью процесса, иначе
после kill -9 или OOM законный перезапуск не поднимется вовсе.
"""

import asyncio
import os
import signal
import subprocess
import sys

import pytest

from app.core import instance_lock


def _hold_in_child(path):
    """Чужой процесс держит блокировку, пока его не убьют."""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time\n"
            "f = open(sys.argv[1], 'a+')\n"
            "fcntl.flock(f, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout.readline().strip() == "held"
    return child


def test_second_acquire_in_same_machine_is_refused(tmp_path):
    lock = tmp_path / "bot.lock"
    first = instance_lock.acquire(lock)
    try:
        with pytest.raises(instance_lock.AlreadyRunning):
            instance_lock.acquire(lock)
    finally:
        first.close()


def test_lock_held_by_another_process_is_refused(tmp_path):
    lock = tmp_path / "bot.lock"
    child = _hold_in_child(lock)
    try:
        with pytest.raises(instance_lock.AlreadyRunning):
            instance_lock.acquire(lock)
    finally:
        child.kill()
        child.wait()


def test_kill_9_releases_the_lock_for_a_legitimate_restart(tmp_path):
    """
    Ради этого flock, а не файл-метка: метка пережила бы kill -9 и не пустила
    перезапуск, а блокировку ядро снимает само.
    """
    lock = tmp_path / "bot.lock"
    child = _hold_in_child(lock)
    os.kill(child.pid, signal.SIGKILL)
    child.wait()
    assert lock.exists(), "файл остался — проверяем именно, что он не мешает"

    instance_lock.acquire(lock).close()


def test_main_refuses_before_touching_anything(tmp_path, monkeypatch):
    """
    Отказ обязан случиться ДО on_startup: дальше идут база, планировщик и
    первые отправки в канал, то есть ровно то, что второй экземпляр дублирует.
    """
    from app import main as main_mod

    monkeypatch.setattr(main_mod.settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main_mod, "setup_logging", lambda: None)
    started = []

    async def fake_startup():
        started.append(True)

    monkeypatch.setattr(main_mod, "on_startup", fake_startup)

    held = instance_lock.acquire(tmp_path / "bot.lock")
    try:
        with pytest.raises(instance_lock.AlreadyRunning):
            asyncio.run(main_mod.main())
    finally:
        held.close()
    assert started == []
