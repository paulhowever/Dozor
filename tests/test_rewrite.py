"""
Проверка пересказа: модель не должна добавлять фактов.

Это ядро шага, а не его отделка. Выдуманный трансфер, опубликованный в чужом
паблике от чужого имени, — не косметический дефект: бот в этот момент
становится источником недостоверной новости, а отвечает за неё подписчик.

Защита живёт в КОДЕ, а не в промпте. Промпт — это просьба, а просьбу модель
может не выполнить; проверка — это условие, при невыполнении которого пересказ
не публикуется вовсе, и вместо него уходит исходный заголовок.
"""
from app.services import rewrite


def ok(original, draft):
    return rewrite.verify(original, draft).ok


# ---------- выдуманные числа ----------

def test_a_number_that_is_not_in_the_source_is_rejected():
    """
    Сумма трансфера, которой не было в заголовке, — худший из возможных случаев:
    выглядит как эксклюзив и расходится по другим пабликам.
    """
    assert not ok("«Зенит» объявил о переходе Жерсона",
                  "«Зенит» купил Жерсона за 25 млн евро")


def test_numbers_from_the_source_are_allowed():
    assert ok("«Зенит» победил «Спартак» со счётом 3:1",
              "«Зенит» обыграл «Спартак» 3:1")


def test_a_changed_number_is_rejected():
    """Подменённая цифра опаснее выдуманной: она правдоподобна."""
    assert not ok("«Зенит» победил «Спартак» со счётом 3:1",
                  "«Зенит» победил «Спартак» со счётом 4:1")


# ---------- выдуманные имена ----------

def test_a_surname_that_is_not_in_the_source_is_rejected():
    assert not ok("«Зенит» объявил о переходе новичка",
                  "«Зенит» объявил о переходе Жерсона")


def test_a_club_that_is_not_in_the_source_is_rejected():
    """
    Выдуманный клуб отвергается ИМЕННО как выдуманное имя.

    Прежняя пара строк проверяла не то, что обещало имя теста: пересказ был
    длиннее исходника в полтора раза, и отказ наступал по длине — с вырезанной
    проверкой имён тест оставался зелёным. Теперь пересказ КОРОЧЕ исходника,
    и сработать может только сверка имён.
    """
    assert not ok("Семак прокомментировал результат прошедшего матча",
                  "Семак — о матче со «Спартаком»")


def test_names_from_the_source_survive_declension():
    """
    Падежи — не выдумка. «Жерсона» в заголовке и «Жерсон» в пересказе — одно
    имя, и отвергать такой пересказ значило бы отвергать почти все.
    """
    assert ok("«Зенит» объявил о переходе Жерсона",
              "Жерсон перешёл в «Зенит»")


# ---------- длина ----------

def test_a_draft_much_longer_than_the_source_is_rejected():
    """
    Длиннее исходника — почти всегда признак дописывания. Даже если добавленное
    само по себе безобидно, проверять его нам нечем.
    """
    long_draft = ("«Зенит» объявил о переходе, и это большое событие для клуба, "
                  "болельщиков, тренерского штаба и всего российского футбола, "
                  "который давно ждал подобного шага от петербургской команды")
    assert not ok("«Зенит» объявил о переходе", long_draft)


def test_a_short_faithful_draft_is_accepted():
    assert ok("«Зенит» объявил о переходе Жерсона", "Жерсон — игрок «Зенита»")


# ---------- пустое и мусор ----------

def test_an_empty_draft_is_rejected():
    assert not ok("«Зенит» объявил о переходе Жерсона", "")
    assert not ok("«Зенит» объявил о переходе Жерсона", "   ")


def test_the_verdict_says_what_exactly_was_invented():
    """
    Отказ обязан называть причину: без неё непонятно, промах это модели или
    промах проверки, и настроить ни то ни другое нельзя.
    """
    verdict = rewrite.verify("«Зенит» объявил о переходе Жерсона",
                             "«Зенит» купил Жерсона за 25 млн евро")
    assert verdict.ok is False
    assert "25" in verdict.reason, f"причина не называет выдуманное: {verdict.reason!r}"


def test_a_capitalised_ordinary_word_is_not_an_invented_name():
    """
    Обычное слово в начале предложения — не имя собственное.

    Перестановка слов при пересказе выносит вперёд то, что в исходнике стояло
    в середине со строчной: «Главной проблемой „Зенита“…» из «…назвал Семака
    главной проблемой». Заглавная тут от позиции, а не от того, что это имя.

    Ловушка коварна тем, что бьёт по САМЫМ естественным пересказам: чем больше
    модель перестраивает фразу, тем чаще что-то оказывается первым словом.
    """
    assert ok("Гурцкая назвал Семака главной проблемой «Зенита»",
              "Главной проблемой «Зенита» Гурцкая считает Семака")


def test_a_real_name_is_still_caught_when_it_leads_the_sentence():
    """Послабление не должно открыть дверь выдуманным именам в начале фразы."""
    assert not ok("«Зенит» объявил о переходе новичка",
                  "Жерсон перешёл в «Зенит»")


# ---------- готовый текст поста ----------
#
# Модель может отсутствовать, отказать, зависнуть или выдумать. Все четыре
# случая обязаны кончаться одинаково: подписчик получает текст, а не ошибку и
# не пустоту. Худший исход здесь — не «плохой пересказ», а «кнопка не работает»:
# подписчик платит за то, чтобы не ходить к источнику руками.

NEWS = {"title": "Гурцкая назвал Семака главной проблемой «Зенита»",
        "url": "https://a.test/1", "source": "Championat"}


def test_without_a_model_the_original_headline_is_used(monkeypatch):
    """
    Нет ключа — не поломка, а штатный режим.

    Обвязка полезна и без модели: кнопка работает, подписчик получает готовый к
    вставке текст со ссылкой и подписью источника. Пересказ включится, когда
    ключ появится, и ни одна строка вокруг не изменится.
    """
    monkeypatch.setattr(rewrite, "_ask_model", lambda prompt: None)
    post = rewrite.make_post(**NEWS)
    assert NEWS["title"] in post
    assert NEWS["url"] in post


def test_a_faithful_draft_replaces_the_headline(monkeypatch):
    monkeypatch.setattr(rewrite, "_ask_model",
                        lambda prompt: "Главной проблемой «Зенита» Гурцкая считает Семака")
    post = rewrite.make_post(**NEWS)
    assert "Главной проблемой" in post
    assert NEWS["title"] not in post, "пересказ получился, а ушёл исходник"


def test_an_invented_draft_is_thrown_away(monkeypatch):
    """
    Выдумка не публикуется вовсе — вместо неё идёт исходный заголовок.

    Это и есть смысл проверки: отказ модели должен быть незаметен подписчику,
    а не превращаться в недостоверную новость под его именем.
    """
    monkeypatch.setattr(rewrite, "_ask_model",
                        lambda prompt: "Гурцкая: проблема «Зенита» — Глушенков")
    post = rewrite.make_post(**NEWS)
    assert "Глушенков" not in post, "выдуманное имя уехало в готовый пост"
    assert NEWS["title"] in post


def test_a_model_failure_is_invisible_to_the_subscriber(monkeypatch):
    """Отказ модели не должен доходить до подписчика ни в каком виде."""
    def _boom(prompt):
        raise RuntimeError("модель недоступна")

    monkeypatch.setattr(rewrite, "_ask_model", _boom)
    post = rewrite.make_post(**NEWS)
    assert NEWS["title"] in post
    assert "RuntimeError" not in post and "недоступна" not in post


def test_an_empty_answer_falls_back(monkeypatch):
    monkeypatch.setattr(rewrite, "_ask_model", lambda prompt: "   ")
    assert NEWS["title"] in rewrite.make_post(**NEWS)


def test_the_post_is_ready_to_paste(monkeypatch):
    """
    Готовый пост — это текст, ссылка и источник, и ничего лишнего.

    Подписчик копирует его целиком к себе в паблик. Служебные пометки, отладка
    или наши значки в нём — это работа, которую он будет доделывать руками, то
    есть ровно то, за что он платил, чтобы её не делать.
    """
    monkeypatch.setattr(rewrite, "_ask_model", lambda prompt: None)
    post = rewrite.make_post(**NEWS)
    assert NEWS["source"] in post, "в посте нет источника"
    assert "СРОЧНО" not in post and "▫️" not in post, (
        f"в готовый пост попали наши служебные значки: {post[:120]}")


def test_a_model_failure_is_written_down(monkeypatch, caplog):
    """
    Отказ модели не доходит до подписчика — но доходит до лога.

    Разница между «погашено» и «проглочено молча» здесь не абстрактная: если
    модель начнёт отказывать на каждом втором заголовке, снаружи это выглядит
    как «пересказ почему-то не работает», и без записи в лог причину искать
    негде. Проверка от выдумок прикрывает подписчика, но она же скрывает
    поломку от нас.
    """
    import logging

    def _boom(prompt):
        raise RuntimeError("модель недоступна")

    monkeypatch.setattr(rewrite, "_ask_model", _boom)
    with caplog.at_level(logging.WARNING, logger="Rewrite"):
        rewrite.make_post(**NEWS)

    assert any("RuntimeError" in r.message for r in caplog.records), (
        f"отказ модели нигде не записан: {[r.message for r in caplog.records]}")


def test_a_rejected_draft_is_written_down(monkeypatch, caplog):
    """
    Отвергнутый пересказ тоже попадает в лог, и вместе с причиной.

    Без причины непонятно, промахнулась модель или промахнулась проверка, —
    а настроить нельзя ни то ни другое.
    """
    import logging

    monkeypatch.setattr(rewrite, "_ask_model",
                        lambda prompt: "Гурцкая: проблема «Зенита» — Глушенков")
    with caplog.at_level(logging.INFO, logger="Rewrite"):
        rewrite.make_post(**NEWS)

    assert any("Глушенков" in r.message for r in caplog.records), (
        "отвергнутый пересказ нигде не записан — настроить проверку будет нечем")
