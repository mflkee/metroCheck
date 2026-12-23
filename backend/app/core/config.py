"""Application configuration."""

from pydantic_settings import BaseSettings

# Дефолтный ключ подписи JWT лежит в открытом репозитории — с ним токен можно
# подделать. В production его обязательно переопределять (SECRET_KEY в env-файле).
DEFAULT_SECRET_KEY = "metrocheck-jwt-secret-change-in-production"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://mkair:mkair_secret@localhost:5432/mkair"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # External APIs
    OPENROUTER_API_KEY: str = ""
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    ARSHIN_BEARER_TOKEN: str = ""
    ARSHIN_BASE_URL: str = "https://fgis.gost.ru/fundmetrology/eapi"
    # Публичный поиск записей АРШИН по заводскому номеру и типу (XCDB).
    ARSHIN_SEARCH_URL: str = "https://fgis.gost.ru/fundmetrology/cm/xcdb/vri/select"

    # Token sync via shared file (Synology Drive / Dropbox / etc.)
    # Path where token JSON file appears after sync from Zonov's PC
    TOKEN_FILE_PATH: str = "/shared/tokens/jwt-arshin-token.json"

    # Security
    FASTAPI_API_KEY: str = "CHANGE_ME_API_KEY"
    SECRET_KEY: str = DEFAULT_SECRET_KEY
    # Время жизни сессии (минуты). 5 256 000 = 10 лет — «один вход»,
    # как в metroAuth/metroLog/metroGen.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 5_256_000

    # Admin auth
    ADMIN_USERNAME: str = "admin-metrochek"
    ADMIN_PASSWORD: str = ""  # auto-generate if empty

    # Unified account registry (metroAccounts). One role: the flag is the access.
    ACCOUNTS_ENABLED: bool = False
    ACCOUNTS_URL: str = ""
    ACCOUNTS_SERVICE_NAME: str = "metrocheck"
    ACCOUNTS_SERVICE_TOKEN: str = ""
    ACCOUNTS_TIMEOUT_SECONDS: float = 10.0

    # Проверка перед загрузкой в АРШИН (вкладка «Перед АРШИНом»)
    # Шифры клейма нашей организации: чужие пачки помечаются ошибкой.
    PRECHECK_CIPHERS: str = "ЕЖБ"
    # Куда складывать отчёты (xlsx) — файлы пачек не сохраняются.
    PRECHECK_REPORTS_DIR: str = "/reports/precheck"
    # Сколько отсутствующих типов СИ дотягивать из АРШИН за один запуск.
    PRECHECK_ONLINE_LIMIT: int = 1000
    # Через сколько дней перепроверять карточку типа в АРШИН (ловить новые приказы
    # и смену методики поверки). 0 — не обновлять автоматически.
    PRECHECK_REFERENCE_TTL_DAYS: int = 3
    # any — допустим любой интервал из карточки типа; strict — отбор по году выпуска.
    PRECHECK_MPI_MODE: str = "strict"
    # Что делать, если срок действия утверждения типа истёк: error | warning | off.
    PRECHECK_OT_EXPIRED: str = "warning"
    # Отдельный уровень для случая, когда тип переутверждён (есть более поздний ОТ
    # той же основы): это явная ошибка выбора ОТ. Пусто — брать PRECHECK_OT_EXPIRED.
    PRECHECK_OT_EXPIRED_RENEWED: str = ""

    # App
    APP_ENV: str = "development"
    DEBUG: bool = True

    # Protocols path
    METROCHECK_PROTOCOLS_PATH: str = "/protocols"

    # AI Models fallback chain
    AI_MODELS: list[str] = [
        "google/gemma-4-31b-it:free",
        "qwen/qwen3-next-80b-a3b-instruct:free",
        "openai/gpt-oss-120b:free",
        "openai/gpt-4o-mini",
    ]
    AI_MAX_TOKENS: int = 1000
    AI_TEMPERATURE: float = 0.1

    # Email notifications
    SMTP_HOST: str = "mail.mkair-it.ru"
    SMTP_PORT: int = 465
    SMTP_USER: str = "robot@mkair-it.ru"
    SMTP_PASS: str = ""
    FROM_EMAIL: str = "no-reply@mkair-it.ru"
    FROM_NAME: str = "metroCheck Robot"
    REPORT_EMAIL: str = ""  # Comma-separated list of report recipients

    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()
