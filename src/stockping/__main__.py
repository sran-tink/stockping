"""Entry point: `uv run python -m stockping`.

One process, one event loop — see CLAUDE.md's Architecture section.
`run_polling()` owns that loop; the DB pool is opened/closed via
post_init/post_shutdown hooks so it lives on the same loop. The evaluator
(stockping.evaluator) runs on `application.job_queue`, which wraps
APScheduler and shares this same loop.
"""

from __future__ import annotations

import asyncio
import logging
import sys

import truststore
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, TypeHandler, filters

from stockping.config import Config
from stockping.db import create_pool
from stockping.evaluator import evaluator_tick
from stockping.handlers.alerts import ack_callback, plain_text_reply
from stockping.handlers.basic import help_command, registration_gate, start
from stockping.handlers.catalog import list_command
from stockping.handlers.confirm import confirm_callback
from stockping.handlers.guided import (
    guided_callback,
    menu_callback,
    menu_command,
    report_command_entry,
    request_command_entry,
    restock_command_entry,
    stock_command_entry,
    use_command_entry,
)
from stockping.handlers.pic import (
    additem_command,
    adduser_command,
    count_command,
    digest_command,
    low_command,
    setthreshold_command,
)

logger = logging.getLogger("stockping")

# bot-spec.md §4: "checked on the same 60-second evaluator tick as
# low-stock — one scheduled job, not two."
EVALUATOR_INTERVAL_SECONDS = 60


def build_application(config: Config) -> Application:
    pool = create_pool(config.database_url)

    application = Application.builder().token(config.telegram_bot_token).build()
    application.bot_data["pool"] = pool
    application.bot_data["config"] = config

    async def post_init(app: Application) -> None:
        await pool.open()
        logger.info("DB pool opened")

    async def post_shutdown(app: Application) -> None:
        await pool.close()
        logger.info("DB pool closed")

    application.post_init = post_init
    application.post_shutdown = post_shutdown

    # group=-1 so the gate runs before every CommandHandler below (group 0).
    application.add_handler(TypeHandler(Update, registration_gate), group=-1)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("use", use_command_entry))
    application.add_handler(CommandHandler("restock", restock_command_entry))
    application.add_handler(CommandHandler("request", request_command_entry))
    application.add_handler(CommandHandler("report", report_command_entry))
    application.add_handler(CommandHandler("list", list_command))
    application.add_handler(CommandHandler("low", low_command))
    application.add_handler(CommandHandler("stock", stock_command_entry))
    application.add_handler(CommandHandler("digest", digest_command))
    application.add_handler(CommandHandler("additem", additem_command))
    application.add_handler(CommandHandler("setthreshold", setthreshold_command))
    application.add_handler(CommandHandler("adduser", adduser_command))
    application.add_handler(CommandHandler("count", count_command))
    application.add_handler(CallbackQueryHandler(confirm_callback, pattern=r"^(confirm|pick):"))
    application.add_handler(CallbackQueryHandler(ack_callback, pattern=r"^ack:\d+$"))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu:"))
    application.add_handler(CallbackQueryHandler(guided_callback, pattern=r"^(use|request|report|restock|stock|search):"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, plain_text_reply))

    application.job_queue.run_repeating(evaluator_tick, interval=EVALUATOR_INTERVAL_SECONDS, first=EVALUATOR_INTERVAL_SECONDS)

    return application


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request at INFO as "HTTP Request: POST
    # https://api.telegram.org/bot<TOKEN>/getUpdates ...", so under the root
    # INFO level above the bot token would land in stdout/journald every few
    # seconds of long polling (docs/audit-mile9.md S1). WARNING still shows
    # its real errors.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> None:
    # Async psycopg refuses to run on Windows' default ProactorEventLoop —
    # it needs SelectorEventLoop. Must be set before run_polling() opens
    # the DB pool and creates its event loop.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    # Some local networks intercept outbound TLS (e.g. antivirus HTTPS
    # scanning) with a certificate the OS trusts but httpx's bundled
    # certifi list doesn't. Delegate to the OS trust store instead so
    # verification matches what the system already trusts.
    truststore.inject_into_ssl()

    load_dotenv()

    configure_logging()
    config = Config.from_env()
    application = build_application(config)
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
