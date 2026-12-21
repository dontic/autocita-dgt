"""Run the Telegram bot: python -m autocita"""

import logging

from telegram import Update

from autocita import db
from autocita.config import DATABASE_PATH, load_config, setup_logging
from autocita.telegram_bot import build_application


def main():
    config = load_config()
    setup_logging(config.debug)
    logger = logging.getLogger("autocita")

    db.init_db()
    logger.info("Database ready at %s", DATABASE_PATH)
    if config.telegram_allowed_ids:
        logger.info("Allowed Telegram users: %s", sorted(config.telegram_allowed_ids))
    else:
        logger.warning("TELEGRAM_ALLOWED_IDS is empty: anyone can use the bot")

    application = build_application(config)
    logger.info("Bot started")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
