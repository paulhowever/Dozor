"""
Проверка настроек перед ./start.sh.

Главное здесь — отказ стартовать с токеном боевого бота. Боевой работает на
сервере, а `.env` на маке исторически хранит тот же токен: `./start.sh`
поднимал второй экземпляр со своей старой базой, и в канал шли дубли алертов и
выпусков. flock этого не видит — машины разные.

Токены в тестах выдуманные: значение имеет только номер бота до двоеточия.
"""

from scripts import check_env

# Номер «боевого» бота выдуманный: настоящий задаётся в окружении развёртывания.
PROD_ID = "7000000001"
PROD = f"{PROD_ID}:AAFakeSecretPartNotARealTokenAtAll00"
DEV = "123456789:AAFakeSecretPartNotARealTokenAtAll00"


def _values(token):
    return {"BOT_TOKEN": token, "TELEGRAM_CHANNEL": "@test", "ADMIN_IDS": "1"}


def test_prod_token_is_refused_by_default():
    problems, _ = check_env.check(_values(PROD), allow_prod=False, prod_bot_id=PROD_ID)
    assert any("боевого бота" in p for p in problems)


def test_prod_token_passes_with_explicit_permission():
    problems, _ = check_env.check(_values(PROD), allow_prod=True, prod_bot_id=PROD_ID)
    assert problems == []


def test_other_bot_is_not_mistaken_for_prod():
    problems, _ = check_env.check(_values(DEV), allow_prod=False, prod_bot_id=PROD_ID)
    assert problems == []


def test_quotes_and_spaces_do_not_hide_the_prod_token():
    """dotenv снимает кавычки сам, но пробелы по краям остаются на нас."""
    problems, _ = check_env.check(_values(f"  {PROD} "), allow_prod=False, prod_bot_id=PROD_ID)
    assert any("боевого бота" in p for p in problems)


def test_prod_id_as_a_prefix_of_another_id_is_not_prod():
    """Сравнивается номер целиком, а не начало строки."""
    token = f"{PROD_ID}1:AAFakeSecretPartNotARealTokenAtAll00"
    problems, _ = check_env.check(_values(token), allow_prod=False, prod_bot_id=PROD_ID)
    assert problems == []


def test_existing_checks_survive_the_move():
    """Проверки, жившие в heredoc start.sh, переехали без потерь."""
    problems, warnings = check_env.check(
        {"BOT_TOKEN": "", "TELEGRAM_CHANNEL": "https://t.me/x", "ADMIN_IDS": ""},
        allow_prod=False,
        prod_bot_id=PROD_ID,
    )
    assert any("BOT_TOKEN" in p for p in problems)
    assert any("TELEGRAM_CHANNEL должен быть" in p for p in problems)
    assert any("ADMIN_IDS" in w for w in warnings)


def test_cli_exit_code_and_output(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env.x"
    env.write_text(f'BOT_TOKEN="{PROD}"\nTELEGRAM_CHANNEL=@test\nADMIN_IDS=1\n')
    monkeypatch.setenv("PROD_BOT_ID", PROD_ID)
    monkeypatch.delenv("ALLOW_PROD", raising=False)
    assert check_env.main([str(env)]) == 1
    assert "FAIL" in capsys.readouterr().out

    monkeypatch.setenv("ALLOW_PROD", "1")
    assert check_env.main([str(env)]) == 0


def test_without_a_configured_prod_id_the_guard_is_off():
    """
    Номер боевого бота — свойство развёртывания, а не движка: в коде его нет.
    Не задан — защищать нечего, и любой токен проходит.
    """
    problems, _ = check_env.check(_values(PROD), allow_prod=False, prod_bot_id="")
    assert problems == []


def test_the_prod_id_can_live_in_the_env_file_itself(tmp_path, monkeypatch, capsys):
    """Удобнее всего держать номер рядом с токеном — в том же .env."""
    env = tmp_path / ".env.x"
    env.write_text(
        f'BOT_TOKEN="{PROD}"\nPROD_BOT_ID={PROD_ID}\nTELEGRAM_CHANNEL=@test\nADMIN_IDS=1\n'
    )
    monkeypatch.delenv("PROD_BOT_ID", raising=False)
    monkeypatch.delenv("ALLOW_PROD", raising=False)
    assert check_env.main([str(env)]) == 1
