"""
Пульс: чем бот доказывает снаружи, что он жив и исправен.

Сегодня отказ и тихий день выглядят одинаково — молчанием. Три класса отказа
невидимы полностью: сервер выключен, контейнер встал, контейнер жив но не пишет
в базу (неверный HOST_UID или полный диск дают Up в docker compose ps и зелёный
лог, падая на ПЕРВОЙ записи).

Отметок две, и это не избыточность. «Опросили источник» доказывает, что процесс
работает и сеть есть, но ничего не говорит про диск. «Записали в базу»
доказывает диск, но при тихом потоке может не случаться часами — и одна такая
отметка протухала бы без всякой аварии.
"""
import json
import time

from app.services import heartbeat


def test_a_poll_marks_the_process_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")
    before = time.time()
    heartbeat.polled()
    data = json.loads((tmp_path / "alive.json").read_text(encoding="utf-8"))
    assert data["polled_at"] >= before


def test_a_commit_marks_the_disk_writable(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")
    before = time.time()
    heartbeat.committed()
    data = json.loads((tmp_path / "alive.json").read_text(encoding="utf-8"))
    assert data["committed_at"] >= before


def test_the_two_marks_do_not_erase_each_other(tmp_path, monkeypatch):
    """
    Отметки живут в одном файле и обязаны дополнять друг друга.

    Если запись одной затирает другую, пульс начинает врать в обе стороны:
    при тихом потоке «записали» пропадёт, а при сломанном диске «опросили»
    будет бодро обновляться и прятать аварию.
    """
    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")
    heartbeat.committed()
    committed = json.loads((tmp_path / "alive.json").read_text(encoding="utf-8"))["committed_at"]
    heartbeat.polled()
    data = json.loads((tmp_path / "alive.json").read_text(encoding="utf-8"))
    assert data["committed_at"] == committed, "опрос затёр отметку о записи"
    assert data["polled_at"] >= committed


def test_a_broken_heartbeat_file_does_not_stop_the_bot(tmp_path, monkeypatch):
    """
    Битый файл пульса — не повод ронять опрос.

    Пульс существует ради наблюдаемости; уронив из-за него парсер, мы поменяли
    бы тихий отказ на громкий, но настоящий.
    """
    path = tmp_path / "alive.json"
    path.write_text("{ это не json", encoding="utf-8")
    monkeypatch.setattr(heartbeat, "PATH", path)
    heartbeat.polled()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "polled_at" in data, "битый файл должен перезаписываться, а не ломать опрос"


def test_an_unwritable_path_does_not_raise(tmp_path, monkeypatch):
    """Некуда писать — молча пропускаем, но не падаем."""
    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "нет-такого-каталога" / "alive.json")
    heartbeat.polled()  # не должно бросить


def test_the_heartbeat_reports_its_own_age(tmp_path, monkeypatch):
    """
    Возраст отметок читается — по нему и принимает решение внешний сторож.

    Отсутствующий файл обязан выглядеть как «бесконечно давно», а не как
    «только что»: иначе сторож, запущенный до первого опроса, промолчит.
    """
    path = tmp_path / "alive.json"
    monkeypatch.setattr(heartbeat, "PATH", path)
    assert heartbeat.age()["polled"] == float("inf")
    heartbeat.polled()
    assert heartbeat.age()["polled"] < 5
    assert heartbeat.age()["committed"] == float("inf")


# ---------- подключение к парсеру ----------

def test_a_successful_save_marks_the_disk_writable(run_with_db, tmp_path, monkeypatch):
    """Удачный коммит ставит отметку о записи."""
    from datetime import datetime, timezone
    from app.services.parser import base as base_module

    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")
    monkeypatch.setattr(base_module.settings, "ENABLE_INSTANT_ALERTS", False)

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    async def scenario(maker):
        await _Parser().save_items("Championat", [
            ("https://a.test/1", "Зенит подписал контракт с нападающим",
             datetime.now(timezone.utc))])

    run_with_db(scenario)
    assert heartbeat.age()["committed"] < 5, "удачный коммит не отметился в пульсе"


def test_a_failed_commit_leaves_the_disk_mark_alone(run_with_db, tmp_path, monkeypatch):
    """
    Провал коммита НЕ ставит отметку о записи.

    Это и есть весь смысл пульса: отметка означает «данные дошли до диска».
    Поставить её при откате значит заверить сторожа, что диск в порядке,
    ровно в тот момент, когда он сломан, — и авария снова станет невидимой.
    """
    from datetime import datetime, timezone
    from app.services.parser import base as base_module

    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")
    monkeypatch.setattr(base_module.settings, "ENABLE_INSTANT_ALERTS", False)

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    class _FailingCommit:
        def __init__(self, ctx):
            self._ctx = ctx

        async def __aenter__(self):
            session = await self._ctx.__aenter__()

            async def _boom():
                raise RuntimeError("attempt to write a readonly database")

            session.commit = _boom
            return session

        async def __aexit__(self, *exc):
            return await self._ctx.__aexit__(*exc)

    async def scenario(maker):
        monkeypatch.setattr(base_module, "async_session", lambda: _FailingCommit(maker()))
        await _Parser().save_items("Championat", [
            ("https://a.test/1", "Зенит подписал контракт с нападающим",
             datetime.now(timezone.utc))])

    run_with_db(scenario)
    assert heartbeat.age()["committed"] == float("inf"), (
        "провал записи отметился как успешный — сторож не увидит сломанный диск")


def test_a_poll_marks_liveness_even_with_no_news(run_with_db, tmp_path, monkeypatch):
    """
    Опрос без новостей всё равно доказывает жизнь.

    Иначе в тихие часы пульс протухал бы сам собой, сторож ругался бы впустую,
    и на его ругань перестали бы смотреть — что хуже, чем его отсутствие.

    Отметка стоит в джобе опроса, а не в save_items: та возвращается сразу при
    пустой пачке, и пустой улов остался бы неотличим от мёртвого процесса.
    """
    import asyncio

    from app.services import scheduler as scheduler_module
    from app.services.parser import base as base_module

    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    asyncio.run(scheduler_module._poll_and_save(_Parser, "Championat"))
    assert heartbeat.age()["polled"] < 5, "пустой опрос не отметился как признак жизни"


def test_a_poll_alone_does_not_claim_the_disk_is_fine(run_with_db, tmp_path, monkeypatch):
    """
    Отметка об опросе НЕ означает, что диск пишется.

    Это ровно тот отказ, ради которого пульс и заводился: контейнер работает,
    источники отвечают, а база открыта только на чтение. Если бы опрос ставил
    обе отметки, сторож молчал бы именно тогда, когда нужен.
    """
    import asyncio

    from app.services import scheduler as scheduler_module
    from app.services.parser import base as base_module

    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "alive.json")

    class _Parser(base_module.BaseParser):
        BASE_URL = "https://a.test"

        async def poll(self):
            return []

    asyncio.run(scheduler_module._poll_and_save(_Parser, "Championat"))
    assert heartbeat.age()["committed"] == float("inf"), (
        "опрос без записи заявил, что диск в порядке")
