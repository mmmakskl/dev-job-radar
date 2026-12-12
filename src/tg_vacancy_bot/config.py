"""
Конфигурация системы агрегации вакансий из Telegram.
"""

import os
from dotenv import load_dotenv

from tg_vacancy_bot.admin.settings import SettingsStore, load_runtime_settings
from tg_vacancy_bot.llm.prompts import build_system_prompt
from tg_vacancy_bot.search.settings import SearchSettings
from tg_vacancy_bot.paths import (
    resolve_candidate_bot_db_path,
    resolve_session_path,
    resolve_state_path,
    resolve_vacancy_groups_db_path,
)

load_dotenv()


def parse_bool_env(value: str | None) -> bool:
    """Возвращает True только для явно включающих значений env."""
    return value.strip().casefold() in {"1", "true", "yes", "on"} if value else False


def resolve_mistral_model(env_model: str | None, managed_model: str | None) -> str:
    """Prefer an explicit deployment model over saved panel settings."""
    return (env_model or '').strip() or managed_model or 'ministral-3b-2512'


def parse_telegram_target(value: str | None) -> str | int:
    """Преобразует числовой Telegram ID из env в int."""
    target = (value or '').strip()
    if target.isdigit() or (target.startswith('-') and target[1:].isdigit()):
        return int(target)
    return target


def parse_telegram_user_ids(value: str | None) -> set[int]:
    """Parses a comma-separated beta allowlist without accepting usernames."""
    result: set[int] = set()
    for item in (value or '').split(','):
        item = item.strip()
        if not item:
            continue
        if not item.isdigit():
            raise ValueError('CANDIDATE_BOT_ALLOWED_USER_IDS must contain numeric IDs')
        result.add(int(item))
    return result


# Telegram API credentials
try:
    API_ID = int(os.getenv('API_ID') or os.getenv('TG_API_ID', '0'))
except ValueError:
    API_ID = 0
API_HASH = os.getenv('API_HASH') or os.getenv('TG_API_HASH', '')
DATA_DIR = os.getenv('DATA_DIR') or None
_MANAGED = load_runtime_settings(DATA_DIR)
SESSION_NAME = resolve_session_path(
    os.getenv('SESSION_NAME', 'my_account'),
    data_dir=DATA_DIR,
    session_path=os.getenv('SESSION_PATH') or None,
)
MISTRAL_API_KEY = os.getenv('MISTRAL_API_KEY', '')
CLOUDFLARE_API_TOKEN = os.getenv('CLOUDFLARE_API_TOKEN', '')
CLOUDFLARE_ACCOUNT_ID = os.getenv('CLOUDFLARE_ACCOUNT_ID', '')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '')


def router_enabled() -> bool:
    """Use the free provider pool when at least one new key is configured."""
    return bool(
        CLOUDFLARE_API_TOKEN
        or CLOUDFLARE_ACCOUNT_ID
        or GEMINI_API_KEY
        or OPENROUTER_API_KEY
    )


LANGFUSE_PUBLIC_KEY = os.getenv('LANGFUSE_PUBLIC_KEY', '')
LANGFUSE_SECRET_KEY = os.getenv('LANGFUSE_SECRET_KEY', '')
LANGFUSE_BASE_URL = os.getenv('LANGFUSE_BASE_URL', 'http://localhost:3000')
LANGFUSE_CAPTURE_CONTENT = parse_bool_env(os.getenv('LANGFUSE_CAPTURE_CONTENT'))
LANGFUSE_ENABLED = parse_bool_env(os.getenv('LANGFUSE_ENABLED'))
GOOGLE_SHEET_URL = os.getenv('GOOGLE_SHEET_URL', '')
GOOGLE_CREDENTIALS_PATH = os.getenv(
    'GOOGLE_CREDENTIALS_PATH',
    'credentials.json',
)
OUTPUT_TIMEZONE = (
    _MANAGED.sheets.output_timezone
    if _MANAGED
    else os.getenv('OUTPUT_TIMEZONE', 'Europe/Moscow')
)
GOOGLE_SHEET_FULL_TITLE = (
    _MANAGED.sheets.full_title
    if _MANAGED
    else os.getenv('GOOGLE_SHEET_FULL_TITLE', 'Вакансии — полные')
)
GOOGLE_SHEET_SHORT_TITLE = (
    _MANAGED.sheets.short_title
    if _MANAGED
    else os.getenv('GOOGLE_SHEET_SHORT_TITLE', 'Вакансии — кратко')
)

# TARGET_CHANNELS is a one-time migration input. SQLite is the live source of
# truth after the control plane has initialized.
TARGET_CHANNELS = SettingsStore(DATA_DIR).active_targets()

# Название папки Telegram, чьи чаты синхронизируются с admin SQLite.
TELEGRAM_CHANNELS_FOLDER = (
    _MANAGED.telegram.folder_name
    if _MANAGED
    else os.getenv('TELEGRAM_CHANNELS_FOLDER', 'Вакансии')
)
MONITORING_ENABLED = _MANAGED.telegram.monitoring_enabled if _MANAGED else True
HISTORY_DAYS = _MANAGED.telegram.history_days if _MANAGED else 7

# Префильтр для экономии токенов
KEYWORD_FILTER = _MANAGED.filters.keywords if _MANAGED else ['go', 'golang']
EXCLUDE_KEYWORDS = _MANAGED.filters.exclude_keywords if _MANAGED else []
LEGACY_GO_ANALYSIS = parse_bool_env(os.getenv('LEGACY_GO_ANALYSIS'))
MISTRAL_DAILY_LIMIT = max(1, int(os.getenv('MISTRAL_DAILY_LIMIT', '1000')))

# Долговременная дедупликация успешно экспортированных вакансий
STATE_FILE_PATH = resolve_state_path(
    data_dir=DATA_DIR,
    state_path=os.getenv('STATE_FILE_PATH') or None,
)
TEXT_HASH_TTL_DAYS = (
    _MANAGED.filters.text_hash_ttl_days
    if _MANAGED
    else int(os.getenv('TEXT_HASH_TTL_DAYS', '30'))
)

# Очередь live listener. Три ограниченных worker уменьшают ожидание анализа.
LIVE_QUEUE_MAXSIZE = (
    _MANAGED.filters.queue_maxsize
    if _MANAGED
    else int(os.getenv('LIVE_QUEUE_MAXSIZE', '1000'))
)
LIVE_WORKERS = (
    _MANAGED.filters.workers if _MANAGED else int(os.getenv('LIVE_WORKERS', '3'))
)

# Уведомления о сохранённых вакансиях в Telegram-канал.
TELEGRAM_NOTIFY_ENABLED = (
    _MANAGED.telegram.notify_enabled
    if _MANAGED
    else parse_bool_env(os.getenv('TELEGRAM_NOTIFY_ENABLED'))
)
TELEGRAM_NOTIFY_TARGET = parse_telegram_target(
    _MANAGED.telegram.notify_target if _MANAGED else os.getenv('TELEGRAM_NOTIFY_TARGET')
)

# The Bot API integration is intentionally independent from the Telethon
# userbot. It is disabled by default and only stores actions for explicit beta
# testers; its token is read solely from .env/environment.
CANDIDATE_BOT_ENABLED = parse_bool_env(os.getenv('CANDIDATE_BOT_ENABLED'))
CANDIDATE_BOT_TOKEN = os.getenv('CANDIDATE_BOT_TOKEN', '')
CANDIDATE_BOT_CHANNEL = parse_telegram_target(os.getenv('CANDIDATE_BOT_CHANNEL'))
CANDIDATE_BOT_ALLOWED_USER_IDS = parse_telegram_user_ids(
    os.getenv('CANDIDATE_BOT_ALLOWED_USER_IDS')
)
CANDIDATE_PROFILE_DELIVERY_ENABLED = parse_bool_env(
    os.getenv('CANDIDATE_PROFILE_DELIVERY_ENABLED')
)
CANDIDATE_CATALOG_SEARCH_ENABLED = parse_bool_env(
    os.getenv('CANDIDATE_CATALOG_SEARCH_ENABLED')
)
try:
    PREMIUM_SEARCH_WEB_ADMIN_TELEGRAM_ID = (
        int(os.getenv('PREMIUM_SEARCH_WEB_ADMIN_TELEGRAM_ID') or '0') or None
    )
except ValueError:
    PREMIUM_SEARCH_WEB_ADMIN_TELEGRAM_ID = None
CANDIDATE_BOT_DB_PATH = resolve_candidate_bot_db_path(
    data_dir=DATA_DIR,
    db_path=os.getenv('CANDIDATE_BOT_DB_PATH') or None,
)

# Conservative cross-post grouping runs after the existing exact dedupe and
# never invokes the LLM. It starts with new exports only; historic JSONL and
# Sheets rows are deliberately not backfilled automatically.
VACANCY_GROUP_WINDOW_DAYS = int(os.getenv('VACANCY_GROUP_WINDOW_DAYS', '14'))
VACANCY_GROUPS_DB_PATH = resolve_vacancy_groups_db_path(
    data_dir=DATA_DIR,
    db_path=os.getenv('VACANCY_GROUPS_DB_PATH') or None,
)

# Mistral behaviour is non-secret and may be changed through the panel.
MISTRAL_MODEL = resolve_mistral_model(
    os.getenv('MISTRAL_MODEL'), _MANAGED.mistral.model if _MANAGED else None
)
MISTRAL_TEMPERATURE = _MANAGED.mistral.temperature if _MANAGED else 0.1
MISTRAL_MAX_ATTEMPTS = _MANAGED.mistral.max_attempts if _MANAGED else 2
MISTRAL_SYSTEM_PROMPT = build_system_prompt(
    _MANAGED.mistral.vacancy_instructions if _MANAGED else None
)
SETTINGS_REVISION = _MANAGED.revision if _MANAGED else 0

# Alert delivery uses the existing Telegram notification target and has no
# independent credentials. It is disabled until explicitly enabled in managed
# settings.
ALERTS_ENABLED = _MANAGED.alerts.enabled if _MANAGED else False
ALERT_HEARTBEAT_STALE_SECONDS = (
    _MANAGED.alerts.heartbeat_stale_seconds if _MANAGED else 120
)
ALERT_QUEUE_WARNING_PERCENT = _MANAGED.alerts.queue_warning_percent if _MANAGED else 80
ALERT_ERROR_STREAK_THRESHOLD = _MANAGED.alerts.error_streak_threshold if _MANAGED else 3
ALERT_ERROR_WINDOW_SECONDS = _MANAGED.alerts.error_window_seconds if _MANAGED else 900
ALERT_NO_EXPORT_SECONDS = _MANAGED.alerts.no_export_seconds if _MANAGED else 21600
ALERT_COOLDOWN_SECONDS = _MANAGED.alerts.cooldown_seconds if _MANAGED else 3600


def validate_required_settings(
    *,
    require_mistral: bool = True,
    require_google_sheets: bool = True,
    require_sources: bool = False,
) -> None:
    """Проверяет обязательные настройки, не раскрывая их значения."""
    missing = []
    if API_ID <= 0:
        missing.append('API_ID')
    if not API_HASH:
        missing.append('API_HASH')
    if require_mistral and not (MISTRAL_API_KEY or router_enabled()):
        missing.append(
            'MISTRAL_API_KEY or Cloudflare credentials or GEMINI_API_KEY or OPENROUTER_API_KEY'
        )
    if require_google_sheets and not GOOGLE_SHEET_URL:
        missing.append('GOOGLE_SHEET_URL')
    if TELEGRAM_NOTIFY_ENABLED and not TELEGRAM_NOTIFY_TARGET:
        missing.append('TELEGRAM_NOTIFY_TARGET')
    if CANDIDATE_BOT_ENABLED:
        if not CANDIDATE_BOT_TOKEN:
            missing.append('CANDIDATE_BOT_TOKEN')
        if not CANDIDATE_BOT_CHANNEL:
            missing.append('CANDIDATE_BOT_CHANNEL')
        if not CANDIDATE_BOT_ALLOWED_USER_IDS:
            missing.append('CANDIDATE_BOT_ALLOWED_USER_IDS')
    if VACANCY_GROUP_WINDOW_DAYS <= 0:
        missing.append('VACANCY_GROUP_WINDOW_DAYS (> 0)')
    if require_sources and not TARGET_CHANNELS:
        missing.append('at least one enabled Telegram source')

    if missing:
        names = ', '.join(missing)
        raise RuntimeError(
            f"Не настроены обязательные переменные: {names}. "
            "Добавьте их в .env и повторите запуск."
        )


def validate_candidate_bot_settings() -> None:
    """Validates only the isolated Bot API worker configuration."""
    missing = []
    if not CANDIDATE_BOT_ENABLED:
        missing.append('CANDIDATE_BOT_ENABLED=true')
    if not CANDIDATE_BOT_TOKEN:
        missing.append('CANDIDATE_BOT_TOKEN')
    if not CANDIDATE_BOT_CHANNEL:
        missing.append('CANDIDATE_BOT_CHANNEL')
    if not CANDIDATE_BOT_ALLOWED_USER_IDS:
        missing.append('CANDIDATE_BOT_ALLOWED_USER_IDS')
    if missing:
        raise RuntimeError(
            'Не настроен пользовательский Bot API: ' + ', '.join(missing)
        )


# Isolated optional source settings; invalid Threads settings never stop Telegram.

THREADS_SETTINGS = SearchSettings.from_env()
