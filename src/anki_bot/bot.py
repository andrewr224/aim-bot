"""Telegram handlers (milestone 6: parse, translate, pick a picture, add to Anki).

Jobs waiting for a picture choice live in memory until the SQLite store
(milestone 7), so a restart makes their keyboards expire.
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
from dataclasses import dataclass

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ReplyParameters,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from . import net
from .anki import AnkiClient, AnkiError, AnkiUnavailable, check_setup
from .config import Settings
from .images import Candidate, compress, find_candidates, image_query
from .parser import HELP_TEXT, Entry, ParseError, parse_entry, slugify
from .translate import DeepLTranslator, TranslationError, translate_entry

log = logging.getLogger(__name__)


@dataclass
class PendingJob:
    id: str
    entry: Entry
    translation: str
    candidates: list[Candidate]
    problems: list[str]
    chat_id: int
    message_id: int  # the user's message; the summary replies to it
    busy: bool = False


def picker_keyboard(job_id: str, n_candidates: int) -> InlineKeyboardMarkup:
    rows = []
    if n_candidates:
        rows.append(
            [
                InlineKeyboardButton(str(i), callback_data=f"pick:{job_id}:{i}")
                for i in range(1, n_candidates + 1)
            ]
        )
        rows.append([InlineKeyboardButton("Skip", callback_data=f"skip:{job_id}")])
    else:
        rows.append(
            [InlineKeyboardButton("Skip → add without picture", callback_data=f"skip:{job_id}")]
        )
    return InlineKeyboardMarkup(rows)


def note_fields(settings: Settings, job: PendingJob, picture_file: str | None) -> dict[str, str]:
    """Anki fields are HTML, so the text is escaped. The last field is never written."""
    picture = f'<img src="{html.escape(picture_file)}">' if picture_file else ""
    return {
        settings.field_word: html.escape(job.entry.word, quote=False),
        settings.field_translation: html.escape(job.translation, quote=False),
        settings.field_audio: "",  # Forvo (milestone 5) is not built yet
        settings.field_picture: picture,
    }


def format_summary(job: PendingJob, has_picture: bool) -> str:
    text = (
        f"✅ Added: {job.entry.word} — {job.translation}"
        f" · 🔊 0/{len(job.entry.terms)} · 🖼 {'yes' if has_picture else 'no'}"
    )
    for problem in job.problems:
        text += f"\n⚠️ {problem}"
    return text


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

    settings: Settings = context.bot_data["settings"]
    result = await find_candidates(
        context.bot_data["http"],
        image_query(translation, entry.terms[0].lookup),
        pexafy_key=settings.pexafy_api_key,
        pixabay_key=settings.pixabay_api_key,
    )
    job = PendingJob(
        id=secrets.token_hex(4),
        entry=entry,
        translation=translation,
        candidates=result.candidates,
        problems=[f"Pictures: {p}" for p in result.problems],
        chat_id=message.chat_id,
        message_id=message.message_id,
    )

    # An album cannot carry buttons, so the keyboard follows in its own message.
    photos = [
        InputMediaPhoto(c.data, caption=f"{i} · {c.source}")
        for i, c in enumerate(job.candidates, start=1)
    ]
    if len(photos) > 1:
        await message.reply_media_group(photos, do_quote=True)
    elif photos:
        await message.reply_photo(photos[0].media, caption=photos[0].caption, do_quote=True)

    text = format_entry(entry, translation, source)
    for problem in job.problems:
        text += f"\n⚠️ {html.escape(problem)}"
    text += "\n\nPick a picture:" if photos else "\n\nNo pictures found."
    await message.reply_html(text, reply_markup=picker_keyboard(job.id, len(photos)), do_quote=True)
    context.bot_data["pending"][job.id] = job


async def add_to_anki(settings: Settings, job: PendingJob, picture: bytes | None) -> int:
    """Store the picture and add the note; returns its id. Raises AnkiUnavailable or AnkiError."""
    async with AnkiClient(settings.anki_connect_url) as anki:
        picture_file = None
        if picture is not None:
            name = f"pic_{slugify(job.entry.terms[0].lookup)}_{job.id}.jpg"
            picture_file = await anki.store_media_file(name, picture)
        note_id = await anki.add_note(
            settings.anki_deck, settings.anki_note_type, note_fields(settings, job, picture_file)
        )
    log.info("job %s: added note %s for %r", job.id, note_id, job.entry.word)
    return note_id


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on [1]–[4] or Skip: this is the approval to add the note."""
    query = update.callback_query
    action, job_id, *rest = query.data.split(":")
    pending: dict[str, PendingJob] = context.bot_data["pending"]
    job = pending.get(job_id)
    if job is None:
        await query.answer("This choice has expired. Send the word again.", show_alert=True)
        await query.edit_message_reply_markup(None)
        return
    if job.busy:
        await query.answer("Already adding it…")
        return

    job.busy = True
    try:
        await query.answer()
        settings: Settings = context.bot_data["settings"]
        picture = None
        if action == "pick":
            chosen = job.candidates[int(rest[0]) - 1]
            picture = await asyncio.to_thread(
                compress, chosen.data, settings.image_max_side, settings.image_keep_max_kb
            )
            log.info(
                "job %s: picture %s from %s, %d → %d bytes",
                job.id, rest[0], chosen.source, len(chosen.data), len(picture),
            )
        await query.edit_message_reply_markup(None)

        reply_to = ReplyParameters(job.message_id, allow_sending_without_reply=True)
        try:
            await add_to_anki(settings, job, picture)
        except AnkiUnavailable:
            log.warning("job %s: Anki is not reachable", job.id)
            await query.edit_message_reply_markup(picker_keyboard(job.id, len(job.candidates)))
            await context.bot.send_message(
                job.chat_id, "⚠️ Anki isn't open. Open it and tap your choice again.",
                reply_parameters=reply_to,
            )
            return
        except AnkiError as exc:
            log.warning("job %s: Anki refused the note: %s", job.id, exc)
            pending.pop(job.id, None)
            await context.bot.send_message(
                job.chat_id, f"⚠️ Anki refused the note: {exc}", reply_parameters=reply_to
            )
            return

        pending.pop(job.id, None)
        await context.bot.send_message(
            job.chat_id, format_summary(job, picture is not None), reply_parameters=reply_to
        )
    finally:
        job.busy = False


async def post_init(app: Application) -> None:
    settings: Settings = app.bot_data["settings"]
    me = await app.bot.get_me()
    log.info("bot @%s started; answering user %s only", me.username, settings.allowed_user_id)
    if not (settings.pexafy_api_key or settings.pixabay_api_key):
        log.warning("PEXAFY_API_KEY and PIXABAY_API_KEY are both unset; notes get no pictures")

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


async def post_shutdown(app: Application) -> None:
    await app.bot_data["http"].aclose()


def build_application(settings: Settings) -> Application:
    token = settings.require("telegram_bot_token")
    settings.require("allowed_user_id")
    translator = DeepLTranslator(settings.require("deepl_api_key"))

    app = ApplicationBuilder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data["settings"] = settings
    app.bot_data["translator"] = translator
    app.bot_data["http"] = net.new_client()
    app.bot_data["pending"] = {}

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^(pick|skip):"))
    return app
