from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import tempfile
from time import monotonic
from pathlib import Path

from compadre_assistant import __version__
import compadre_assistant.bootstrap as app_bootstrap
from compadre_assistant.bootstrap import (
    AnalyzeArticleUseCaseFactory,
    GitHubConnectionStarter,
    ProcessArticleUrlUseCaseFactory,
    create_obsidian_process_runtime,
    process_url_for_cli,
    validate_external_http_url,
    validate_github_app_config,
    AnalysisSmokeError,
    SQLiteSmokeError,
    PipelineSmokeError,
    EmbeddingConfig,
    GitHubAppConfig,
    ObsidianConfig,
    ObsidianConfigError,
    run_analysis_smoke,
    run_sqlite_smoke,
    run_pipeline_smoke,
)
from compadre_assistant.core.data.config import (
    AppConfig,
    ConfigError,
    load_config,
    load_database_path,
    load_messenger_dialogs,
    parse_channels,
)
from compadre_assistant.core.data.sqlite.connection import connect_database
from compadre_assistant.core.data.sqlite.migration_runner import MigrationError, apply_migrations
from compadre_assistant.core.data.sqlite.runtime_schema import prepare_runtime_schema
from compadre_assistant.core.presentation.operation_logging import OperationFormatter, log_attempt
from compadre_assistant.presentation.telegram.bot import TelegramBotError, run_telegram_bot
from compadre_assistant.presentation.vk.bot import VkBotError, run_vk_bot


def configure_logging() -> None:
    """Настраивает единый формат логов приложения."""
    handler = logging.StreamHandler()
    handler.setFormatter(OperationFormatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(attempt_fields)s%(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # httpx пишет redirect URL целиком, а временная codeload-ссылка приватного
    # archive содержит credential в query string.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    """Читает аргументы командной строки приложения."""
    parser = argparse.ArgumentParser(prog="compadre-assistant")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--migrate",
        action="store_true",
        help="Apply pending SQLite migrations without starting bots, then exit.",
    )
    mode.add_argument(
        "--healthcheck",
        action="store_true",
        help="Validate configuration and writable data directory, then exit.",
    )
    mode.add_argument(
        "--sqlite-smoke",
        action="store_true",
        help="Run SQLite migrations and repository smoke scenario, then exit.",
    )
    mode.add_argument(
        "--pipeline-smoke",
        action="store_true",
        help="Run article pipeline smoke scenario without network, then exit.",
    )
    mode.add_argument(
        "--analysis-smoke",
        action="store_true",
        help="Run article analysis smoke scenario without LLM, then exit.",
    )
    mode.add_argument(
        "--process-url",
        metavar="URL",
        help="Run article pipeline for one URL, then exit.",
    )
    mode.add_argument(
        "--telegram-bot",
        action="store_true",
        help="Start Telegram bot polling.",
    )
    mode.add_argument(
        "--vk-bot",
        action="store_true",
        help="Start VK bot long polling.",
    )
    parser.add_argument(
        "--channels", type=parse_channels,
        help="Channels to validate: telegram, vk or telegram,vk (healthcheck/configuration).",
    )
    parser.add_argument(
        "--database-path", type=Path,
        help="SQLite file for --migrate; overrides DATABASE_PATH without reading .env.",
    )
    parser.add_argument(
        "--expected-telegram-username",
        help="Verify the configured Telegram dialog in the running container during healthcheck.",
    )
    args = parser.parse_args()
    if args.expected_telegram_username is not None and not args.healthcheck:
        parser.error("--expected-telegram-username applies only to --healthcheck")
    if args.database_path is not None and not args.migrate:
        parser.error("--database-path applies only to --migrate")
    if args.channels is not None and any((
        args.telegram_bot, args.vk_bot, args.process_url,
        args.sqlite_smoke, args.pipeline_smoke, args.analysis_smoke, args.migrate,
    )):
        parser.error("--channels applies only to --healthcheck or configuration checks")
    return args


def main() -> int:
    """Запускает выбранный режим приложения и возвращает exit code."""
    args = parse_args()
    configure_logging()
    logger = logging.getLogger("compadre_assistant")

    logger.info("Starting Compadre Assistant %s", __version__)

    if args.migrate:
        return run_migrations_command(logger, database_path=args.database_path)

    if args.sqlite_smoke:
        return run_sqlite_smoke_command(logger)

    if args.pipeline_smoke:
        return run_pipeline_smoke_command(logger)

    if args.analysis_smoke:
        return run_analysis_smoke_command(logger)

    try:
        channels = (
            ("telegram",) if args.telegram_bot else
            ("vk",) if args.vk_bot else
            () if args.process_url else args.channels
        )
        config = load_config(channels=channels)
        app_bootstrap.validate_enabled_capabilities(config.enabled_capabilities)
        obsidian_config = (
            app_bootstrap.load_obsidian_profile(config.enabled_capabilities)
            if not args.process_url
            else None
        )
    except (ConfigError, ObsidianConfigError, ValueError) as error:
        logger.error("Configuration error: %s", error)
        return 2
    configure_debug_logging(config.app_debug)

    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        logger.error("Data directory is not available: %s", error)
        return 1

    if args.healthcheck:
        return run_healthcheck(config, logger, obsidian_config=obsidian_config,
                               expected_telegram_username=args.expected_telegram_username)

    if not args.process_url and not check_runtime_configuration(config, logger, obsidian_config=obsidian_config):
        return 2

    for key, value in config.safe_summary().items():
        logger.info("Config %s: %s", key, value)
    if obsidian_config is not None:
        for key, value in obsidian_config.safe_summary().items():
            logger.info("Obsidian config %s: %s", key, value)

    logger.info("Data directory: %s", config.data_dir.resolve())

    if not initialize_database(config.database_path, logger):
        return 1

    if args.process_url:
        return run_process_url_command(
            database_path=config.database_path,
            source_url=args.process_url,
            logger=logger,
        )

    if args.telegram_bot:
        return run_telegram_bot_command(
            database_path=config.database_path,
            token=config.telegram_bot_token,
            proxy_url=config.telegram_proxy_url,
            obsidian_config=obsidian_config,
            enabled_capabilities=config.enabled_capabilities,
            logger=logger,
        )

    if args.vk_bot:
        return run_vk_bot_command(
            database_path=config.database_path,
            token=config.vk_bot_token,
            group_id=config.vk_group_id,
            obsidian_config=obsidian_config,
            enabled_capabilities=config.enabled_capabilities,
            logger=logger,
        )

    logger.info("Configuration is ready")

    return 0


def run_migrations_command(
    logger: logging.Logger, *, database_path: Path | None = None,
) -> int:
    """Применяет ожидающие миграции и завершает работу без сборки runtime.

    Args:
        logger: Logger результата без содержимого SQLite и настроек провайдеров.
        database_path: Явный путь БД; `None` читает DATABASE_PATH из окружения.

    Returns:
        Ноль при успехе, 2 при отсутствии пути БД, 1 при ошибке миграции/SQLite.
    """
    try:
        path = database_path if database_path is not None else load_database_path()
    except ConfigError as error:
        logger.error("Migration configuration error: %s", error)
        return 2
    logger.info("Migration database: %s", path.resolve())
    return 0 if initialize_database(path, logger, migrate_only=True) else 1


def configure_debug_logging(enabled: bool) -> None:
    """Выбирает детализацию приложения, сохраняя уровни сторонних SDK."""
    logging.getLogger("compadre_assistant").setLevel(logging.DEBUG if enabled else logging.INFO)


TELEGRAM_TOKEN_PATTERN = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")


def run_healthcheck(
    config: AppConfig, logger: logging.Logger, *,
    obsidian_config: ObsidianConfig | None = None,
    expected_telegram_username: str | None = None,
) -> int:
    """Проверяет runtime-конфигурацию, каталог данных и SQLite.

    Args:
        config: Загруженная конфигурация приложения.
        logger: Logger для диагностических сообщений.
        obsidian_config: Профиль включённой возможности.
        expected_telegram_username: Публичное имя из конфигурации Compose в момент
            создания контейнера. При пустом значении ссылка необязательна.

    Returns:
        Ноль при успехе, иначе единицу.
    """
    try:
        with tempfile.NamedTemporaryFile(
            dir=config.database_path.parent,
            prefix="health-",
            delete=True,
        ):
            pass
    except OSError as error:
        logger.error("Health check failed: data directory is not writable: %s", error)
        return 1

    # Выполняем независимые проверки целиком, чтобы первый сбой не скрывал другие.
    configuration_ready = check_runtime_configuration(config, logger, obsidian_config=obsidian_config)
    database_ready = check_database(config.database_path, logger)
    if expected_telegram_username and expected_telegram_username.strip():
        username = expected_telegram_username.strip().removeprefix("@")
        try:
            dialogs = load_messenger_dialogs()
        except (ConfigError, ValueError):
            logger.error("Health check failed: invalid messenger configuration")
            return 1
        if dialogs.get("telegram") != f"https://t.me/{username}":
            logger.error("Health check failed: Telegram dialog differs from the configured public username")
            return 1
    if not configuration_ready or not database_ready:
        return 1

    logger.info("Health check passed")
    return 0


def check_runtime_configuration(
    config: AppConfig, logger: logging.Logger, *,
    obsidian_config: ObsidianConfig | None = None,
) -> bool:
    """Проверяет выбранные каналы и включённые возможности без внешних API.

    Args:
        config: Настройки текущего запуска.
        logger: Logger отдельных результатов каналов и провайдеров.
        obsidian_config: Профиль включённой возможности.

    Returns:
        `True`, если запуск выбранной конфигурации разрешён.
    """
    try:
        app_bootstrap.validate_enabled_capabilities(config.enabled_capabilities)
    except ValueError as error:
        logger.error("Capability configuration is invalid: %s", error)
        return False
    results = []
    for channel in config.selected_channels:
        if channel == "telegram":
            results.append(check_telegram_config(config.telegram_bot_token, logger))
        elif channel == "vk":
            results.append(check_vk_config(token=config.vk_bot_token, group_id=config.vk_group_id, logger=logger))
        else:
            logger.error("Unknown selected channel: %s", channel)
            results.append(False)
    results.append(check_capability_configuration(
        enabled_capabilities=config.enabled_capabilities,
        obsidian_config=obsidian_config,
        logger=logger,
    ))
    return all(results)


def check_capability_configuration(
    *,
    enabled_capabilities: tuple[str, ...],
    obsidian_config: ObsidianConfig | None,
    logger: logging.Logger,
) -> bool:
    """Проверяет профили включённых возможностей и сообщает доступность функций.

    Полностью пустые группы GitHub/LLM сохраняют доступность общих команд;
    обработчик Obsidian сообщает о ненастроенном провайдере. Частичные или
    некорректные группы блокируют запуск. Отсутствие embeddings включает FTS.
    Для режима администрирования проверяет данные часовых поясов, список
    доверенных профилей и настройки Timeweb без вызова API. Пустой список
    закрывает доступ ко всем профилям.

    Args:
        enabled_capabilities: ID возможностей текущей сборки.
        obsidian_config: Настройки Obsidian либо `None` при отключении.
        logger: Logger безопасных диагностических сообщений.

    Returns:
        `True`, если профили включённых возможностей допускают запуск.
    """
    ai_ready = True
    if app_bootstrap.AI_CAPABILITY_ID in enabled_capabilities:
        try:
            app_bootstrap.load_ai_config()
            logger.info("AI configuration is ready; API availability is not checked")
        except ValueError as error:
            logger.error("AI configuration is invalid: %s", error)
            ai_ready = False
    admin_ready = True
    if "admin" in enabled_capabilities:
        try:
            trusted_ids = app_bootstrap.load_admin_profile()
            timeweb = app_bootstrap.load_admin_timeweb_config()
            if trusted_ids:
                logger.info("Admin configuration is ready")
            else:
                logger.info("Admin is enabled without trusted profiles; access is closed")
            if timeweb is None:
                logger.info("Timeweb statistics are not configured for Admin")
        except ValueError as error:
            logger.error("Admin configuration is invalid: %s", error)
            admin_ready = False
    if "obsidian" not in enabled_capabilities:
        logger.info("Obsidian is disabled; provider configuration is not checked")
        return ai_ready and admin_ready
    if obsidian_config is None:
        logger.error("Obsidian configuration is missing")
        return False
    llm_values = (
        obsidian_config.openai_base_url.strip(),
        obsidian_config.openai_api_key.strip(),
        obsidian_config.openai_model.strip(),
    )
    if not any(llm_values):
        logger.info("Obsidian LLM is not configured; article analysis/review unavailable")
        llm_ready = True
    else:
        llm_ready = check_llm_config(
            base_url=obsidian_config.openai_base_url,
            api_key=obsidian_config.openai_api_key,
            model=obsidian_config.openai_model, logger=logger,
        )
    github_ready = check_github_config(obsidian_config.github_app, logger)
    embedding_ready = check_embedding_config(obsidian_config.embedding, logger)
    return ai_ready and admin_ready and llm_ready and github_ready and embedding_ready


def check_telegram_config(token: str, logger: logging.Logger) -> bool:
    """Проверяет базовую форму Telegram Bot API token без сетевого запроса."""
    if not TELEGRAM_TOKEN_PATTERN.fullmatch(token):
        logger.error("Telegram token has unexpected format")
        return False
    logger.info("Telegram configuration is ready")
    return True


def check_llm_config(
    *,
    base_url: str,
    api_key: str,
    model: str,
    logger: logging.Logger,
) -> bool:
    """Проверяет базовую LLM-конфигурацию без реального запроса к модели."""
    if not api_key.strip():
        logger.error("LLM API key (OPENAI_API_KEY) is empty")
        return False
    if not model.strip():
        logger.error("LLM model (OPENAI_MODEL) is empty")
        return False
    error = validate_external_http_url(base_url)
    if error is not None:
        logger.error("LLM base URL (OPENAI_BASE_URL) is not safe: %s", error)
        return False
    logger.info("LLM configuration is ready")
    return True


def check_vk_config(
    *,
    token: str,
    group_id: int | None,
    logger: logging.Logger,
) -> bool:
    """Проверяет VK-конфигурацию для запуска VK adapter."""
    if not token.strip():
        logger.error("VK bot token is empty")
        return False
    if group_id is None or group_id <= 0:
        logger.error("VK group id is missing or invalid")
        return False
    logger.info("VK configuration is ready")
    return True


def check_github_config(
    config: GitHubAppConfig | None,
    logger: logging.Logger,
) -> bool:
    """Проверяет наличие PEM GitHub App без вывода ключа или пути."""
    if config is None:
        logger.info("Obsidian GitHub is not configured; vault connection/sync/write unavailable")
        return True
    error = validate_github_app_config(config)
    if error is not None:
        logger.error("GitHub App configuration is invalid: %s", error)
        return False
    logger.info("GitHub App configuration is ready")
    return True


def check_embedding_config(
    config: EmbeddingConfig | None,
    logger: logging.Logger,
) -> bool:
    """Проверяет embedding URL и наличие credentials без сетевого запроса.

    Args:
        config: Настройки provider либо `None`, если semantic search отключён.
        logger: Logger безопасного результата проверки.

    Returns:
        `True`, если группа отключена или полностью корректна.
    """
    if config is None:
        logger.info("Obsidian embeddings are not configured; FTS fallback is active")
        return True
    error = validate_external_http_url(config.base_url)
    if error is not None:
        logger.error("Embedding base URL (EMBEDDING_BASE_URL) is not safe: %s", error)
        return False
    logger.info("Embedding provider configuration is ready")
    return True


def check_database(database_path: Path, logger: logging.Logger) -> bool:
    """Проверяет возможность открыть рабочую SQLite-базу.

    Args:
        database_path: Путь к рабочему файлу SQLite.
        logger: Logger для диагностических сообщений.

    Returns:
        `True`, если соединение успешно открыто.
    """
    try:
        with connect_database(database_path):
            pass
    except (OSError, sqlite3.Error) as error:
        logger.error("Database connection failed: %s", error)
        return False

    logger.info("Database connection is ready")
    return True


def initialize_database(
    database_path: Path, logger: logging.Logger, *, migrate_only: bool = False,
) -> bool:
    """Готовит рабочую схему по строгому либо аттестованному runtime-контракту.

    Args:
        database_path: Путь к рабочему файлу SQLite.
        logger: Logger для диагностических сообщений.
        migrate_only: Применять строгие миграции, игнорируя runtime-допуск.

    Returns:
        `True`, если база готова к работе.
    """
    try:
        with connect_database(database_path) as connection:
            applied = apply_migrations(connection) if migrate_only else prepare_runtime_schema(connection)
    except (MigrationError, OSError, sqlite3.Error) as error:
        logger.error("Database initialization failed: %s", error)
        return False

    for migration in applied:
        logger.info("Applied database migration: %s", migration.name)

    if not applied:
        logger.info("Database schema is up to date")

    logger.info("Database connection is ready")
    return True


def run_sqlite_smoke_command(logger: logging.Logger) -> int:
    """Запускает SQLite smoke-сценарий как команду приложения.

    Args:
        logger: Logger для результата проверки.

    Returns:
        Ноль при успехе, иначе единицу.
    """
    try:
        run_sqlite_smoke()
    except SQLiteSmokeError as error:
        logger.error("%s", error)
        return 1

    logger.info("SQLite smoke scenario passed")
    return 0


def run_pipeline_smoke_command(logger: logging.Logger) -> int:
    """Запускает smoke-сценарий article pipeline как команду приложения.

    Args:
        logger: Logger для результата проверки.

    Returns:
        Ноль при успехе, иначе единицу.
    """
    try:
        run_pipeline_smoke()
    except PipelineSmokeError as error:
        logger.error("%s", error)
        return 1

    logger.info("Pipeline smoke scenario passed")
    return 0


def run_analysis_smoke_command(logger: logging.Logger) -> int:
    """Запускает smoke-сценарий LLM-анализа как команду приложения.

    Args:
        logger: Logger для результата проверки.

    Returns:
        Ноль при успехе, иначе единицу.
    """
    try:
        run_analysis_smoke()
    except AnalysisSmokeError as error:
        logger.error("%s", error)
        return 1

    logger.info("Analysis smoke scenario passed")
    return 0


@log_attempt("cli", "process_url")
def run_process_url_command(
    *,
    database_path: Path,
    source_url: str,
    logger: logging.Logger,
    use_case_factory: ProcessArticleUrlUseCaseFactory | None = None,
) -> int:
    """Запускает article pipeline для одного URL из CLI.

    Args:
        database_path: Путь к рабочему файлу SQLite.
        source_url: URL статьи для обработки.
        logger: Logger для результата проверки.
        use_case_factory: Factory use case, полезная для тестов CLI без сети.

    Returns:
        Ноль при успешной обработке, иначе единицу.
    """
    started = monotonic()
    logger.info("event=article_pipeline outcome=started")
    try:
        with connect_database(database_path) as connection:
            prepare_runtime_schema(connection)
            result = process_url_for_cli(connection, source_url, use_case_factory)
    except (MigrationError, OSError, sqlite3.Error) as error:
        logger.error("event=article_pipeline outcome=failed duration_ms=%.1f error_type=%s",
                     (monotonic() - started) * 1000, type(error).__name__)
        return 1
    if result.error is not None:
        logger.error("event=article_pipeline stage=processing outcome=failed duration_ms=%.1f error_type=article_processing",
                     (monotonic() - started) * 1000)
        return 1

    logger.info("event=article_pipeline stage=processing outcome=completed duration_ms=%.1f", (monotonic() - started) * 1000)
    logger.info("Article id: %s", result.article_id)
    logger.info("Article status: %s", result.status)
    logger.info("Article created: %s", result.created)
    logger.info("Article extracted: %s", result.extracted)
    logger.info(
        "Article cleaned text length: %s",
        result.cleaned_text_length,
    )

    return 0


def run_telegram_bot_command(
    *,
    database_path: Path,
    token: str,
    proxy_url: str | None = None,
    obsidian_config: ObsidianConfig | None = None,
    logger: logging.Logger,
    use_case_factory: ProcessArticleUrlUseCaseFactory | None = None,
    analysis_use_case_factory: AnalyzeArticleUseCaseFactory | None = None,
    github_connection_starter: GitHubConnectionStarter | None = None,
    enabled_capabilities: tuple[str, ...] = ("obsidian",),
) -> int:
    """Запускает Telegram adapter как CLI-команду.

    Args:
        database_path: Путь к рабочему файлу SQLite.
        token: Telegram Bot API token.
        proxy_url: Необязательный адрес прокси только для Telegram Bot API.
        obsidian_config: Профиль включённого Obsidian либо `None`.
        logger: Logger для результата запуска.
        use_case_factory: Factory use case, полезная для тестов без polling.
        analysis_use_case_factory: Factory use case анализа, полезная для тестов.
        github_connection_starter: Готовый coordinator для тестов.
        enabled_capabilities: Явно подключённые ID возможностей.

    Returns:
        Ноль при штатной остановке, иначе единицу.
    """
    if not check_telegram_config(token, logger):
        return 2
    if not check_capability_configuration(
        enabled_capabilities=enabled_capabilities,
        obsidian_config=obsidian_config, logger=logger,
    ):
        return 2
    try:
        app_bootstrap.validate_enabled_capabilities(enabled_capabilities)
        if not initialize_database(database_path, logger):
            return 1
        runtime = create_obsidian_process_runtime(
            database_path=database_path,
            github_app_config=obsidian_config.github_app,
            github_connection_starter=github_connection_starter,
            openai_base_url=obsidian_config.openai_base_url,
            openai_api_key=obsidian_config.openai_api_key,
            openai_model=obsidian_config.openai_model,
            embedding_config=obsidian_config.embedding,
            chunking_config=obsidian_config.chunking,
        ) if "obsidian" in enabled_capabilities else None
        with app_bootstrap.create_channel_message_processor(
            database_path=database_path, runtime=runtime,
            obsidian_config=obsidian_config,
            use_case_factory=use_case_factory,
            analysis_use_case_factory=analysis_use_case_factory,
            enabled_capabilities=enabled_capabilities,
        ) as processor:
            run_telegram_bot(
                token=token, proxy_url=proxy_url,
                incoming_message_processor=processor, logger=logger,
            )
    except KeyboardInterrupt:
        logger.info("Telegram bot stopped")
        return 0
    except (MigrationError, OSError, sqlite3.Error, ValueError) as error:
        logger.error("Could not prepare Telegram bot: %s", error)
        return 1
    except TelegramBotError as error:
        logger.error("%s", error)
        return 1

    return 0


def run_vk_bot_command(
    *,
    database_path: Path,
    token: str,
    group_id: int | None,
    obsidian_config: ObsidianConfig | None = None,
    logger: logging.Logger,
    use_case_factory: ProcessArticleUrlUseCaseFactory | None = None,
    analysis_use_case_factory: AnalyzeArticleUseCaseFactory | None = None,
    github_connection_starter: GitHubConnectionStarter | None = None,
    enabled_capabilities: tuple[str, ...] = ("obsidian",),
) -> int:
    """Запускает VK adapter как CLI-команду.

    Args:
        database_path: Путь к рабочему файлу SQLite.
        token: VK group access token.
        group_id: ID VK-группы для Bots Long Poll.
        obsidian_config: Профиль включённого Obsidian либо `None`.
        logger: Logger для результата запуска.
        use_case_factory: Factory use case для тестов.
        analysis_use_case_factory: Factory analysis use case для тестов.
        github_connection_starter: Готовый coordinator для тестов.
        enabled_capabilities: Явно подключённые ID возможностей.

    Returns:
        Ноль при штатной остановке, иначе единицу.
    """
    if not check_vk_config(token=token, group_id=group_id, logger=logger):
        return 2
    if not check_capability_configuration(
        enabled_capabilities=enabled_capabilities,
        obsidian_config=obsidian_config, logger=logger,
    ):
        return 2

    try:
        app_bootstrap.validate_enabled_capabilities(enabled_capabilities)
        if not initialize_database(database_path, logger):
            return 1
        runtime = create_obsidian_process_runtime(
            database_path=database_path,
            github_app_config=obsidian_config.github_app,
            github_connection_starter=github_connection_starter,
            openai_base_url=obsidian_config.openai_base_url,
            openai_api_key=obsidian_config.openai_api_key,
            openai_model=obsidian_config.openai_model,
            embedding_config=obsidian_config.embedding,
            chunking_config=obsidian_config.chunking,
        ) if "obsidian" in enabled_capabilities else None
        with app_bootstrap.create_channel_message_processor(
            database_path=database_path, runtime=runtime,
            obsidian_config=obsidian_config,
            use_case_factory=use_case_factory,
            analysis_use_case_factory=analysis_use_case_factory,
            enabled_capabilities=enabled_capabilities,
        ) as processor:
            run_vk_bot(
                token=token, group_id=group_id,
                incoming_message_processor=processor, logger=logger,
            )
    except KeyboardInterrupt:
        logger.info("VK bot stopped")
        return 0
    except (MigrationError, OSError, sqlite3.Error, ValueError) as error:
        logger.error("Could not prepare VK bot: %s", error)
        return 1
    except VkBotError as error:
        logger.error("%s", error)
        return 1

    return 0
