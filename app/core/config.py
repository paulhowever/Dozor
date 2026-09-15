import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field
from typing import List

# Какой файл настроек читать. По умолчанию боевой — переменная нужна затем,
# чтобы поднять ВТОРОЙ экземпляр рядом с работающим:
#
#     ENV_FILE=.env.dev python -m app.main
#
# Без неё имя было зашито в код, и тестовый бот читал бы боевой .env — то есть
# поднялся бы с боевым токеном и боевой базой. Экспортировать переменные
# вручную вместо этого недостаточно: незаданные в .env.dev значения подтянулись
# бы из .env, и изоляция оказалась бы дырявой ровно там, где про неё забыли.
ENV_FILE = os.getenv("ENV_FILE", ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding='utf-8', extra='ignore')

    # Telegram
    BOT_TOKEN: str
    TELEGRAM_CHANNEL: str

    # X (Twitter)



    # Sources
    ENABLE_CHAMPIONAT: bool = True
    ENABLE_SPORTEXPRESS: bool = True
    ENABLE_SPORTSDAILY: bool = True
    ENABLE_SOVSPORT: bool = True
    ENABLE_SPORTSRU: bool = True
    ENABLE_SPORT24: bool = True
    CHAMPIONAT_INTERVAL: int = 60
    SPORTEXPRESS_INTERVAL: int = 60
    SPORTSDAILY_INTERVAL: int = 60
    SOVSPORT_INTERVAL: int = 60
    SPORTSRU_INTERVAL: int = 60
    SPORT24_INTERVAL: int = 60

    # Digest
    DIGEST_WINDOW_MINUTES: int = 30

    # Нижний порог выпуска. Джоба просыпается раз в DIGEST_WINDOW_MINUTES и
    # раньше отправляла всё, что накопилось, сколько бы его ни было: 29%
    # выпусков за историю содержали ровно одну новость — это не дайджест, а
    # медленный алерт с лишней шапкой.
    #
    # Замер на потоке за четверо суток (378 новостей): порог 1 давал 91 выпуск
    # с медианой 2 новости, порог 3 — 55 выпусков с медианой 4, и выпуски из
    # одной новости исчезали (36% -> 1%).
    #
    # Придержать неважное безопасно: важное (уровень >= ALERT_MIN_LEVEL) уходит
    # мгновенным алертом отдельно и дайджеста не ждёт.
    DIGEST_MIN_ITEMS: int = 3

    # Страховка от «две новости висят до утра»: провисевшее дольше уходит
    # любого размера. В том же замере варианты «до 3 ч» и «до 6 ч» дали
    # одинаковые 55 выпусков — порог в три новости почти всегда набирается
    # раньше, так что это именно страховка, а не рабочий режим.
    DIGEST_MAX_HOLD_HOURS: int = 3
    MORNING_DIGEST_HOUR: int = 8  # Send accumulated night digest at this hour

    # Когда спрашивать владельца об итогах дня. Не в полночь: ночной режим
    # начинается в 01:00, и вопрос, заданный впритык, остался бы без ответа до
    # утра — а к утру впечатление о дне уже не то.
    DAILY_REVIEW_HOUR: int = 22

    # Как часто проверять, не пора ли подвести итог дня. Это не «когда
    # спросить», а «как часто смотреть, спрошено ли»: на спящем хосте момент
    # поймать нельзя, состояние — можно.
    DAILY_REVIEW_CHECK_MINUTES: int = 20
    # Сколько сообщений подряд готовы вывалить в канал за один выпуск. Одно
    # сообщение Telegram режет на 4096 символах, поэтому длинный дайджест
    # делится на части. Всё, что не поместилось, НЕ теряется — уедет следующим
    # выпуском через DIGEST_WINDOW_MINUTES.
    MAX_DIGEST_PARTS: int = 2

    # Instant Alerts
    ENABLE_INSTANT_ALERTS: bool = True

    # Персональная лента подписчикам. Выключено по умолчанию: код может приехать
    # в main раньше, чем функция готова к бою, и мерж не должен ничего менять на
    # работающем боте. Тот же приём, что у рубильников источников.
    ENABLE_SUBSCRIPTIONS: bool = False

    # Как часто разгребать очередь рассылки. Не «когда слать»: у рассылки нет
    # момента, в который надо попасть, — есть накопившееся, которое надо
    # разобрать. Две минуты при пяти алертах в сутки означают, что подписчик
    # получает новость почти тогда же, когда она появляется в канале, а сам
    # интервал держит число пробуждений низким.
    SUBSCRIPTION_DELIVERY_MINUTES: int = 2

    # С какого уровня важности слать мгновенный алерт. Уровни считает
    # relevance.calculate_importance: 4 — «Зенит» подлежащее + ключевик,
    # 3 — игрок + ключевик, 2 — ключевик и «Зенит» упомянут, 1 — только
    # упоминание.
    #
    # Замер на всех трёх слепых корпусах (labeled-2026-09-09/11/12, 650 строк,
    # суммарный вес 2331 заголовок за трое суток, 28 важных по весу):
    #   порог  алертов  precision  recall   ложных в сутки
    #     4      35.0      0.714    0.893        ~3.3
    #     3      40.0      0.625    0.893        ~5.0
    #     2      50.0      0.540    0.964        ~7.7
    #     1     165.5      0.169    1.000       ~38
    #
    # Выбрано 3. Оговорка, без которой цифра врёт: все пять заголовков,
    # попавших ровно на уровень 3, — цитаты экспертов про игроков, ни одного
    # события. То есть на ЭТИХ данных 3 не ловит ничего сверх 4. Но уровень 3
    # — это «игрок + событие без названия клуба» («Латышенок получил травму»),
    # а за трое суток таких не случилось. Держим 3 как страховку под эту
    # категорию, а не потому, что она себя показала.
    #
    # Поставить 4, если шум всё ещё мешает: на замере это бесплатно.
    # Поставить 2, если важнее не пропустить: вернётся ~2.7 ложных в сутки.
    ALERT_MIN_LEVEL: int = 3

    # Сколько минут после обнаружения имеет смысл досылать сорвавшийся алерт.
    # Сорвавшийся — это упавшая отправка: сеть моргнула, Telegram ответил 429,
    # процесс убили между коммитом и send_message. Позже этого срока новость
    # уже не «мгновенная», и досылать её значит шуметь задним числом — такие
    # долги списываются с записью в лог, а не отправляются.
    ALERT_RETRY_WINDOW_MINUTES: int = 60

    # Как часто проверять долги. Заметно чаще окна повтора: проверка, идущая
    # реже, застала бы долг уже просроченным и досылать было бы нечего.
    ALERT_RETRY_INTERVAL_MINUTES: int = 5

    # Записывать увиденные заголовки в data/corpus/auto-<дата>.jsonl.
    # Нужно для замеров: по БД recall не посчитать, туда попадает только то,
    # что прошло фильтр.
    ENABLE_CORPUS_RECORDING: bool = True

    # Markers
    MARKERS_MEN_FILE: str = "data/players_men.txt"
    MARKERS_WOMEN_FILE: str = "data/players_women.txt"
    MARKERS_EXTRA_FILE: str = "data/markers_extra.txt"

    # Paths (relative to CWD; set in env for deployment)
    DATA_DIR: str = "data"
    LOG_DIR: str = "logs"

    # Admin (set ADMIN_IDS in .env, e.g. "123,456"; no default for security)
    ADMIN_IDS_STR: str = Field("", validation_alias="ADMIN_IDS")

    @property
    def ADMIN_IDS(self) -> List[int]:
        if not self.ADMIN_IDS_STR:
            return []
        out = []
        for x in self.ADMIN_IDS_STR.split(","):
            x = x.strip()
            if not x:
                continue
            try:
                out.append(int(x))
            except ValueError:
                continue
        return out

    # Misc
    TZ: str = "Europe/Moscow"
    LOG_LEVEL: str = "INFO"

settings = Settings()
