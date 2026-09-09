from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field
from typing import List

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    # Telegram
    BOT_TOKEN: str
    TELEGRAM_CHANNEL: str

    # X (Twitter)
    X_BEARER: str | None = None
    ACCOUNTS_X_STR: str = Field("", validation_alias="ACCOUNTS_X")
    X_KEYWORDS_STR: str = Field("", validation_alias="X_KEYWORDS")
    X_REQUIRE_ZENIT: bool = True
    X_LINK_MODE: str = "pretty"
    X_INTERVAL: int = 900

    @property
    def ACCOUNTS_X(self) -> List[str]:
        if not self.ACCOUNTS_X_STR: return []
        return [x.strip() for x in self.ACCOUNTS_X_STR.split(",") if x.strip()]

    @property
    def X_KEYWORDS(self) -> List[str]:
        if not self.X_KEYWORDS_STR: return []
        return [x.strip() for x in self.X_KEYWORDS_STR.split(",") if x.strip()]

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
    MORNING_DIGEST_HOUR: int = 8  # Send accumulated night digest at this hour
    MAX_DIGEST_ITEMS: int = 15  # Max items per digest (excess will be marked as sent)

    # Instant Alerts
    ENABLE_INSTANT_ALERTS: bool = True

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
