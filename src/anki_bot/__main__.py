"""Entry point: python -m anki_bot"""

import logging
import sys

from .bot import build_application
from .config import ConfigError, Settings


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    # httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # The DeepL SDK logs two lines per request at INFO; translate.py logs the result.
    logging.getLogger("deepl").setLevel(logging.WARNING)

    try:
        settings = Settings.from_env()
        app = build_application(settings)
    except ConfigError as exc:
        logging.critical("configuration error: %s", exc)
        return 2

    app.run_polling(allowed_updates=["message", "callback_query"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
