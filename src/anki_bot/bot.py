"""Telegram handlers (milestone 4: allowed-user filter, parse, translate)."""

from __future__ import annotations

import html
import logging

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from .anki import AnkiClient, AnkiUnavailable, check_setup
from .config import Settings
from .parser import HELP_TEXT, Entry, ParseError, parse_entry
from .translate import DeepLTranslator, TranslationError, translate_entry

log = logging.getLogger(__name__)


def format_entry(entry: Entry, translation: str, source: str) -> str:
    lines = [f"<b>Word:</b> {html.escape(entry.word)}"]
    for term in entry.terms:
        lines.append(f"• {html.escape(term.original)} → lookup <i>{html.escape(term.lookup)}</i>")
    lines.append(f"<b>Translation:</b> {html.escape(translation)} <i>({source})</i>")
    return "\n".join(lines)


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler. Silently drops updates from anyone else."""
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    if user is None or user.id != settings.allowed_user_id:
        log.warning(
            "ignored update from user %s (@%s)",
            user.id if user else None,
            user.username if user else None,
        )
        raise ApplicationHandlerStop


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    try:
        entry = parse_entry(message.text)
    except ParseError as exc:
        log.info("message %s: could not parse", message.message_id)
        await message.reply_text(str(exc))
        return
    log.info("message %s: parsed %r (%d terms)", message.message_id, entry.word, len(entry.terms))

    try:
        translation, source = await translate_entry(entry, context.bot_data["translator"])
    except TranslationError as exc:
        log.warning("message %s: translation failed: %s", message.message_id, exc)
        await message.reply_text(
            f"⚠️ {exc}\nResend it with the English, for example: {entry.word} = …",
            do_quote=True,
        )
        return
    await message.reply_html(format_entry(entry, translation, source), do_quote=True)


async def post_init(app: Application) -> None:
    settings: Settings = app.bot_data["settings"]
    me = await app.bot.get_me()
    log.info("bot @%s started; answering user %s only", me.username, settings.allowed_user_id)

    async with AnkiClient(settings.anki_connect_url) as anki:
        try:
            problems = await check_setup(anki, settings)
        except AnkiUnavailable:
            log.warning("Anki is not reachable at %s; notes will wait in the queue", settings.anki_connect_url)
            return
    if problems:
        for problem in problems:
            log.error("Anki setup: %s", problem)
    else:
        log.info("Anki setup OK: deck %r, note type %r", settings.anki_deck, settings.anki_note_type)


def build_application(settings: Settings) -> Application:
    token = settings.require("telegram_bot_token")
    settings.require("allowed_user_id")
    translator = DeepLTranslator(settings.require("deepl_api_key"))

    app = ApplicationBuilder().token(token).post_init(post_init).build()
    app.bot_data["settings"] = settings
    app.bot_data["translator"] = translator

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app
