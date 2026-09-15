"""Entry point: `uv run python -m stockping`.

One process, one event loop — see CLAUDE.md's Architecture section.
`run_polling()` owns that loop; the DB pool is opened/closed via
post_init/post_shutdown hooks so it lives on the same loop. Milestone 4's
evaluator plugs into `application.job_queue`, started the same way.
"""

from __future__ import annotations

import asyncio
import logging
import sys

import truststore
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, TypeHandler, filters

from stockping.config import Config
from stockping.db import create_pool
from stockping.handlers.basic import help_command, registration_gate, start
from stockping.handlers.ledger import confirmation_reply, restock_command, use_command
from stockping.handlers.reports import report_command, request_command

logger = logging.getLogger("stockping")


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
    application.add_handler(CommandHandler("use", use_command))
    application.add_handler(CommandHandler("restock", restock_command))
    application.add_handler(CommandHandler("request", request_command))
    application.add_handler(CommandHandler("report", report_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, confirmation_reply))

    return application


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

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    application = build_application(config)
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
