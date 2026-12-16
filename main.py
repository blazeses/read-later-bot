import asyncio
import hashlib
import signal
import sys
import os
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.bot.handlers import base, bookmarks, inline, manage, search
from app.bot.middlewares import DbSessionMiddleware, WhitelistMiddleware
from app.core.config import settings
from app.core.logger import log
from app.db.models import Base
from app.db.session import engine
from app.providers.registry import get_embedding_provider, get_vector_store
from sqlalchemy import text
from app.services.digest import DigestScheduler
from app.services.ingest import IngestionQueueService
from app.services.reminder import ReminderScheduler


async def start_dummy_healthcheck():
    """Запускает минимальный HTTP healthcheck сервер на порту $PORT для Render Web Service."""
    port_str = os.environ.get("PORT")
    if not port_str:
        return
    try:
        from aiohttp import web
        app = web.Application()

        async def handle_ping(request):
            return web.Response(text="OK - Read Later Bot is running")

        app.router.add_get("/", handle_ping)
        app.router.add_get("/health", handle_ping)
        app.router.add_get("/ping", handle_ping)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(port_str))
        await site.start()
        log.info(f"Healthcheck HTTP server listening on port {port_str} for cloud hosting.")
    except Exception as e:
        log.warning(f"Could not start dummy healthcheck server: {e}")


async def init_databases():
    log.info("Checking database tables...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Add optional columns safely and independently across PostgreSQL and SQLite
    migration_statements = [
        # PostgreSQL syntax:
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS image_url TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS telegram_photo_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS telegram_video_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS telegram_document_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS photos_json TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN DEFAULT FALSE;",
        "ALTER TABLE bookmarks ADD COLUMN IF NOT EXISTS category VARCHAR(100);",
        # SQLite fallback syntax (without IF NOT EXISTS):
        "ALTER TABLE bookmarks ADD COLUMN image_url TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN telegram_photo_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN telegram_video_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN telegram_document_id TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN photos_json TEXT;",
        "ALTER TABLE bookmarks ADD COLUMN is_pinned BOOLEAN DEFAULT 0;",
        "ALTER TABLE bookmarks ADD COLUMN category VARCHAR(100);",
    ]

    for stmt in migration_statements:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(stmt))
        except Exception as e:
            # Column already exists or syntax error for other DB dialect - completely normal
            log.debug(f"Migration check notice for '{stmt}': {e}")
    log.info("Database schema initialized.")

    if settings.EMBEDDING_PROVIDER not in ("none", "disabled", "deepseek", "deepseek_search"):
        try:
            log.info("Initializing vector store collection...")
            vector_store = get_vector_store()
            embedding_provider = get_embedding_provider()
            await vector_store.init_store(dimension=embedding_provider.dimension)
            log.info("Vector store initialized.")
        except Exception as vs_err:
            log.warning(f"Vector store initialization skipped: {vs_err}")
    else:
        log.info("Embedding provider set to 'none'. Running in high-speed DeepSeek + PostgreSQL search mode.")


async def main():
    log.info("Starting Read Later Telegram Bot...")

    if not settings.BOT_TOKEN:
        log.critical("BOT_TOKEN is not configured! Please provide BOT_TOKEN in .env or environment variables.")
        return

    webhook_base = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    port_str = os.environ.get("PORT")
    use_webhook = bool(webhook_base and port_str)

    # 0. Start healthcheck server in polling mode if PORT is provided
    if not use_webhook:
        await start_dummy_healthcheck()

    # 1. Initialize DB and Vector Collections
    try:
        await init_databases()
    except Exception as db_err:
        log.error(f"Initial database setup error: {db_err}. The bot will continue running and retry upon incoming requests.")

    # 2. Setup Bot & Dispatcher
    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    # 3. Setup Middlewares
    dp.message.middleware(WhitelistMiddleware())
    dp.callback_query.middleware(WhitelistMiddleware())
    dp.inline_query.middleware(WhitelistMiddleware())
    dp.message.middleware(DbSessionMiddleware())
    dp.callback_query.middleware(DbSessionMiddleware())
    dp.inline_query.middleware(DbSessionMiddleware())

    # 4. Setup Services
    ingest_service = IngestionQueueService(bot=bot)
    ingest_service.start(num_workers=settings.CONCURRENT_WORKERS)
    bookmarks.set_ingest_service(ingest_service)

    digest_scheduler = DigestScheduler(bot=bot)
    digest_scheduler.start()

    reminder_scheduler = ReminderScheduler(bot=bot)
    reminder_scheduler.start()

    # 5. Register Routers (Order matters: catch-all bookmarks router is last)
    dp.include_router(base.router)
    dp.include_router(inline.router)
    dp.include_router(search.router)
    dp.include_router(manage.router)
    dp.include_router(bookmarks.router)

    # 6. Set Bot Command Menu in Telegram UI
    try:
        from aiogram.types import BotCommand
        await bot.set_my_commands([
            BotCommand(command="menu", description="📱 Открыть главное меню"),
            BotCommand(command="bookmarks", description="📥 Мои закладки"),
            BotCommand(command="categories", description="📁 Рубрики и категории"),
            BotCommand(command="favorites", description="⭐ Избранные закладки"),
            BotCommand(command="pinned", description="📌 Закреплённые заметки"),
            BotCommand(command="yoink", description="🎬 Скачать видео / медиа"),
            BotCommand(command="search", description="🔍 Поиск по смыслу"),
            BotCommand(command="add", description="➕ Загрузить заметку"),
            BotCommand(command="random", description="🎲 Случайная статья"),
            BotCommand(command="tags", description="🏷 Поиск по тегам"),
            BotCommand(command="digest", description="📊 Еженедельный дайджест"),
            BotCommand(command="hide", description="🔽 Скрыть панель меню"),
            BotCommand(command="export", description="💾 Экспорт базы"),
            BotCommand(command="stats", description="📈 Статистика базы"),
            BotCommand(command="help", description="❓ Справка по боту"),
        ])
    except Exception as cmd_err:
        log.warning(f"Failed to set bot commands: {cmd_err}")

    allowed_updates = dp.resolve_used_update_types()
    runner = None

    try:
        if use_webhook:
            from aiohttp import web
            from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

            webhook_path = "/webhook"
            webhook_url = f"{webhook_base}{webhook_path}"
            webhook_secret = hashlib.sha256(settings.BOT_TOKEN.encode()).hexdigest()[:32]

            app = web.Application()

            async def handle_ping(request):
                return web.Response(text="OK - Read Later Bot is running (webhook)")

            app.router.add_get("/", handle_ping)
            app.router.add_get("/health", handle_ping)
            app.router.add_get("/ping", handle_ping)

            SimpleRequestHandler(
                dispatcher=dp,
                bot=bot,
                secret_token=webhook_secret,
            ).register(app, path=webhook_path)
            setup_application(app, dp, bot=bot)

            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "0.0.0.0", int(port_str))
            await site.start()

            await bot.set_webhook(
                url=webhook_url,
                secret_token=webhook_secret,
                allowed_updates=allowed_updates,
                drop_pending_updates=False,
            )
            log.info(f"Bot started in WEBHOOK mode on port {port_str}: {webhook_url}")

            stop_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop_event.set)
                except NotImplementedError:
                    pass
            await stop_event.wait()
        else:
            log.info("Bot started in POLLING mode. Waiting for messages...")
            await bot.delete_webhook(drop_pending_updates=False)
            await dp.start_polling(bot, allowed_updates=allowed_updates)
    finally:
        log.info("Shutting down bot and background services...")
        if runner is not None:
            await runner.cleanup()
        await ingest_service.stop()
        digest_scheduler.stop()
        reminder_scheduler.stop()
        await bot.session.close()
        await engine.dispose()
        log.info("Bot stopped cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot execution terminated by user.")
