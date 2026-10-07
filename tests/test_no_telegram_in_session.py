"""
Поход в Telegram внутри открытой сессии базы — только из известного списка.

Это линт, как pyflakes, а не проверка поведения подстрокой: правило
структурное, и поведение под ним замерено отдельно. Цена нарушения уже
платилась: HTTP внутри транзакции держал пишущую блокировку SQLite всё время
запроса, а писатель у SQLite один — сосед падал с «database is locked» за
5.2 с, и не снятый вовремя долг по алерту означал второй алерт в канале
(разбор — комментарий у save_items).

Замер 7 октября (B4 ревью): выпуск дайджеста две секунды висит на отправке
внутри сессии — сторонний коммит в это время ждёт не больше 5 мс. Тот же
прибор под мутацией «записать и флашнуть до отправки» показал 1.6 с, то есть
блокировку он видит.

Каждое место в списке — с причиной, почему блокировки в момент отправки нет.
Новое место краснеет: его надо разобрать и вписать, а не просто вписать.
"""
import ast
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Методы, за которыми стоит поход в Telegram, включая наши обёртки.
TELEGRAM = {
    "send_message", "send_photo", "send_document", "send_media_group",
    "send_invoice", "copy_message", "forward_message", "delete_message",
    "edit_message_text", "edit_message_reply_markup", "edit_text",
    "edit_reply_markup", "answer", "reply", "answer_callback_query",
    "answer_pre_checkout_query", "refund_star_payment", "pin_chat_message",
    "send_alert",
}

# (файл, функция, вызов): сколько раз встречается — и почему это безопасно.
ALLOWED = {
    # Ответ после session.rollback() в ветке ошибки: транзакции уже нет.
    ("app/bot/handlers/payment.py", "on_paid", "message.answer"): 1,
    ("app/bot/handlers/payment.py", "cmd_refund", "message.answer"): 1,
    # В сессии только чтения; читатель в WAL писателю не мешает.
    ("app/bot/handlers/post.py", "cb_make_post", "callback.answer"): 1,
    # Попытка коммитится ДО отправки — это несущий порядок функции.
    ("app/services/delivery.py", "_deliver_one", "bot.send_message"): 1,
    # Коммит отбора до отправки, дальше только чтения; замерено 5 мс.
    ("app/services/digest.py", "generate_digest", "bot.send_message"): 1,
    # Пометки ставятся в памяти и не флашатся до коммита после цикла. Хрупко:
    # любой запрос внутри цикла вызовет autoflush и пишущую блокировку на все
    # следующие отправки. Поштучный коммит — очередь C, в том же изменении,
    # что ENABLE_SUBSCRIPTIONS=True.
    ("app/services/payments.py", "notify_expired", "bot.send_message"): 1,
}


def _opens_session(node: ast.AsyncWith) -> bool:
    for item in node.items:
        call = item.context_expr
        if isinstance(call, ast.Call):
            func = call.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if "session" in name:
                return True
    return False


def _is_telegram(node) -> bool:
    return (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr in TELEGRAM)


def telegram_awaits_in_sessions(source: str) -> list[tuple[str, str]]:
    """(функция, вызов) для каждого await Telegram внутри async with сессии."""
    tree = ast.parse(source)
    # Владелец — самая внутренняя функция: ast.walk идёт вширь, и вложенная
    # функция обходится позже внешней, перезаписывая её.
    owner = {}
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(func):
                owner[id(node)] = func.name

    found = []
    for block in ast.walk(tree):
        if isinstance(block, ast.AsyncWith) and _opens_session(block):
            for node in ast.walk(block):
                if _is_telegram(node):
                    found.append((owner.get(id(node), "<module>"),
                                  ast.unparse(node.value.func)))
    return found


def test_scanner_sees_a_send_inside_a_session():
    """Прибор проверяется на заведомом нарушении, иначе зелёный ничего не значит."""
    code = (
        "async def handler(message):\n"
        "    async with async_session() as session:\n"
        "        session.add(object())\n"
        "        await session.flush()\n"
        "        await bot.send_message(chat_id=1, text='x')\n"
    )
    assert telegram_awaits_in_sessions(code) == [("handler", "bot.send_message")]


def test_scanner_ignores_a_send_after_the_session():
    code = (
        "async def handler(message):\n"
        "    async with async_session() as session:\n"
        "        await session.commit()\n"
        "    await message.answer('готово')\n"
    )
    assert telegram_awaits_in_sessions(code) == []


def test_only_known_places_talk_to_telegram_inside_a_session():
    seen = Counter()
    for path in sorted((REPO / "app").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        for func, call in telegram_awaits_in_sessions(path.read_text(encoding="utf-8")):
            seen[(rel, func, call)] += 1

    new = {k: v for k, v in seen.items() if ALLOWED.get(k, 0) < v}
    gone = {k: v for k, v in ALLOWED.items() if seen.get(k, 0) < v}
    assert not new, (
        f"Поход в Telegram внутри открытой сессии: {new}. Разберите, держит ли "
        f"сессия в этот момент незакоммиченную запись, и впишите в ALLOWED с "
        f"причиной — или вынесите отправку после коммита.")
    assert not gone, (
        f"Из списка исчезли места: {gone}. Уберите их из ALLOWED, чтобы список "
        f"не обещал разбор того, чего уже нет.")
