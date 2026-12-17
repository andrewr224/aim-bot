"""Telegram handlers, keyboards and the retry job (PLAN.md §4, §5).

Jobs live in SQLite, so keyboards keep working across restarts, and notes
chosen while Anki is closed are added by a retry that runs every 60 s.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Awaitable

from telegram import (
    Bot,
    BotCommand,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    ReplyParameters,
    Update,
)
from telegram.error import BadRequest, NetworkError, TelegramError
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
from .parser import HELP_TEXT, Entry, ParseError, parse_entry
from .pipeline import DuplicateFound, Match, Pipeline, format_summary, pictures_exhausted
from .store import UNFINISHED, Job, JobStore, State
from .translate import DeepLTranslator, TranslationError

log = logging.getLogger(__name__)

RETRY_INTERVAL = 60  # seconds, PLAN §5

COMMANDS = [
    BotCommand("help", "How to send a word"),
    BotCommand("queue", "Jobs that are not finished"),
    BotCommand("retry", "Add the waiting notes now"),
    BotCommand("cancel", "Cancel a job: /cancel <id>"),
]

STATE_LABELS = {
    State.RECEIVED: "fetching",
    State.ENRICHED: "fetched, picker not sent",
    State.CONFIRM_DUPLICATE: "waiting for Add anyway / Cancel",
    State.AWAITING_CHOICE: "waiting for a picture",
    State.READY: "waiting for Anki",
    State.CONFIRM_DUPLICATE_READY: "waiting for Add anyway / Cancel",
    State.ADDED: "added",
    State.CANCELLED: "cancelled",
    State.FAILED: "failed",
}


def format_entry(entry: Entry, translation: str, source: str) -> str:
    lines = [f"<b>Word:</b> {html.escape(entry.word)}"]
    for term in entry.terms:
        lines.append(f"• {html.escape(term.original)} → lookup <i>{html.escape(term.lookup)}</i>")
    lines.append(f"<b>Translation:</b> {html.escape(translation)} <i>({source})</i>")
    return "\n".join(lines)


def picker_keyboard(job_id: int, batch: int, n_candidates: int, *, more: bool) -> InlineKeyboardMarkup:
    """[1]–[4], Skip, then More pictures (unless nothing is left) and Search for…

    The picture buttons carry the batch number, so a late tap on an older
    picker cannot pick a picture from the newest batch.
    """
    rows = []
    if n_candidates:
        rows.append(
            [
                InlineKeyboardButton(str(i), callback_data=f"pick:{job_id}:{batch}:{i}")
                for i in range(1, n_candidates + 1)
            ]
        )
        rows.append([InlineKeyboardButton("Skip", callback_data=f"skip:{job_id}")])
    else:
        rows.append(
            [InlineKeyboardButton("Skip → add without picture", callback_data=f"skip:{job_id}")]
        )
    search = [InlineKeyboardButton("🔍 Search for…", callback_data=f"search:{job_id}")]
    if more:
        search.insert(0, InlineKeyboardButton("🔄 More pictures", callback_data=f"more:{job_id}"))
    rows.append(search)
    return InlineKeyboardMarkup(rows)


def duplicate_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("Add anyway", callback_data=f"dup_yes:{job_id}"),
            InlineKeyboardButton("Cancel", callback_data=f"dup_no:{job_id}"),
        ]]
    )


def format_duplicates(word: str, matches: list[Match]) -> str:
    if not matches:
        return f"⚠️ Anki already has a note for <b>{html.escape(word)}</b>.\nAdd it anyway?"
    lines = ["⚠️ Already in Anki:"]
    for m in matches:
        line = f"• <b>{html.escape(m.word)}</b>"
        if m.translation:
            line += f" — {html.escape(m.translation)}"
        lines.append(line)
    lines.append(f"\nAdd <b>{html.escape(word)}</b> anyway?")
    return "\n".join(lines)


def reply_to(job: Job) -> ReplyParameters:
    return ReplyParameters(job.message_id, allow_sending_without_reply=True)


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


HELP_COMMANDS = "\n\nCommands:\n" + "\n".join(f"/{c.command} — {c.description}" for c in COMMANDS[1:])


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT + HELP_COMMANDS)


# --- intake: RECEIVED → ENRICHED → AWAITING_CHOICE ---


async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("Unknown command.\n\n" + HELP_TEXT + HELP_COMMANDS)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    # PLAN §3: anything starting with "/" is a command. Telegram does not mark a lone
    # "/" (or "/ gato") as one, so it would otherwise become a word.
    if message.text.lstrip().startswith("/"):
        await cmd_unknown(update, context)
        return
    pipeline: Pipeline = context.bot_data["pipeline"]
    replied = message.reply_to_message
    if replied is not None:
        job = pipeline.store.find_by_message(replied.message_id)
        if job is not None:
            await on_search_reply(context.bot, pipeline, job, message)
            return
    try:
        entry = parse_entry(message.text)
    except ParseError as exc:
        log.info("message %s: could not parse", message.message_id)
        await message.reply_text(str(exc))
        return

    job = pipeline.store.create(message.chat_id, message.message_id, message.text, entry)
    log.info("job %s: parsed %r (%d terms)", job.id, entry.word, len(entry.terms))
    await process(context.bot, pipeline, job)


async def notify(bot: Bot, job: Job, text: str, **kwargs) -> bool:
    """Reply to the job's message. A Telegram failure is logged, not raised, so a
    lost reply never stops the work around it. Returns whether it was sent."""
    try:
        await bot.send_message(job.chat_id, text, reply_parameters=reply_to(job), **kwargs)
    except TelegramError as exc:
        log.warning("job %s: could not send a reply: %s", job.id, exc)
        return False
    return True


async def process(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """Take a job from RECEIVED or ENRICHED to AWAITING_CHOICE, or to CONFIRM_DUPLICATE.

    Safe to call again for the same job (the retry loop does, after a Telegram error):
    it works from the stored state and skips jobs another call is working on.
    """
    if job.id in pipeline.busy:
        return
    pipeline.busy.add(job.id)
    try:
        await _process(bot, pipeline, job.id)
    finally:
        pipeline.busy.discard(job.id)


async def _process(bot: Bot, pipeline: Pipeline, job_id: int) -> None:
    job = pipeline.store.get(job_id)
    if job.state is State.RECEIVED:
        try:
            job = await pipeline.enrich(job)
        except TranslationError as exc:
            log.warning("job %s: translation failed: %s", job.id, exc)
            await notify(bot, job, f"⚠️ {exc}\nResend it with the English, for example: {job.word} = …")
            return
        except Exception:
            log.exception("job %s: fetching failed", job.id)
            job = pipeline.store.get(job.id)
            await notify(bot, job, f"⚠️ Something went wrong fetching {job.word}: {job.error}\nPlease send it again.")
            return
    if job.state is not State.ENRICHED:  # cancelled meanwhile, or another call got there first
        return

    matches = await pipeline.check_before_picker(job)
    if matches:
        if not await notify(
            bot, job, format_duplicates(job.word, matches),
            parse_mode="HTML", reply_markup=duplicate_keyboard(job.id),
        ):
            # Ask again on the next retry rather than wait for an answer to nothing.
            pipeline.store.transition(job.id, State.CONFIRM_DUPLICATE, State.ENRICHED)
        return

    try:
        await send_picker(bot, pipeline, job)
    except BadRequest as exc:
        # Telegram will refuse it again, so retrying would only repeat the error.
        log.warning("job %s: Telegram refused the picker: %s", job.id, exc)
        pipeline.store.transition(job.id, State.ENRICHED, State.FAILED, error=f"Telegram: {exc}")
        pipeline.remove_media(job.id)
        await notify(bot, job, f"⚠️ Telegram refused the pictures for {job.word} ({exc}). Please send it again.")
    except TelegramError as exc:
        # A network problem: the job stays ENRICHED and the retry loop sends it again.
        log.warning("job %s: could not send the picker, will retry: %s", job.id, exc)


async def send_picker(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """The first picker for an ENRICHED job; then it waits in AWAITING_CHOICE."""
    candidates = job.image_candidates
    warnings = list(job.warnings)
    try:
        await send_album(bot, job, candidates, pipeline.candidate_data(job))
    except BadRequest as exc:
        # Telegram would not take the pictures (e.g. one it cannot process): offer Skip only.
        log.warning("job %s: Telegram refused the pictures: %s", job.id, exc)
        candidates = []
        warnings.append(f"Pictures: Telegram refused them ({exc})")
    picker = await bot.send_message(
        job.chat_id,
        picker_text(job, warnings, job.image_query, bool(candidates)),
        parse_mode="HTML",
        reply_markup=picker_keyboard(
            job.id, job.image_batch, len(candidates), more=not pictures_exhausted(job)
        ),
        reply_parameters=reply_to(job),
    )
    pipeline.store.transition(
        job.id, State.ENRICHED, State.AWAITING_CHOICE, picker_message_id=picker.message_id
    )


async def send_album(bot: Bot, job: Job, candidates: list[dict], data: list[bytes]) -> None:
    """The pictures, captioned 1–4. An album cannot carry buttons, so the picker follows."""
    photos = [
        InputMediaPhoto(d, caption=f"{i} · {c['source']}")
        for i, (c, d) in enumerate(zip(candidates, data, strict=True), start=1)
    ]
    if len(photos) > 1:
        await bot.send_media_group(job.chat_id, photos, reply_parameters=reply_to(job))
    elif photos:
        await bot.send_photo(
            job.chat_id, photos[0].media, caption=photos[0].caption, reply_parameters=reply_to(job)
        )


def picker_text(job: Job, warnings: list[str], query: str | None, has_pictures: bool) -> str:
    text = format_entry(job.entry, job.translation, job.translation_source)
    for warning in warnings:
        text += f"\n⚠️ {html.escape(warning)}"
    if query:
        text += f"\n\nSearched: <i>{html.escape(query)}</i>"
    text += "\n\nPick a picture:" if has_pictures else "\n\nNo pictures to show."
    return text


# --- more pictures (PLAN.md §13): AWAITING_CHOICE → AWAITING_CHOICE ---

SEARCH_PROMPT = "What should I search for?"
SEARCH_PLACEHOLDER = "e.g. kitchen cupboard"
MAX_QUERY_LENGTH = 100


async def on_more(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔄 More pictures: the next batch for the same search."""
    query = update.callback_query
    job_id = int(query.data.split(":")[1])
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_CHOICE or not job.image_query:
        await best_effort(query.answer("This one is already handled."), "answer a late tap")
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
        return
    if job.id in pipeline.busy:
        await best_effort(query.answer("Still looking for pictures…"), "answer a tap")
        return
    await best_effort(query.answer("Looking for more pictures…"), "answer the tap")
    await show_new_pictures(context.bot, pipeline, job.id, None)


async def on_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔍 Search for…: ask for the words; the reply to the prompt is the new search."""
    query = update.callback_query
    job_id = int(query.data.split(":")[1])
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_CHOICE:
        await best_effort(query.answer("This one is already handled."), "answer a late tap")
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
        return
    await best_effort(query.answer(), "answer the tap")
    try:
        prompt = await context.bot.send_message(
            job.chat_id,
            SEARCH_PROMPT,
            reply_markup=ForceReply(input_field_placeholder=SEARCH_PLACEHOLDER),
            reply_parameters=ReplyParameters(
                job.picker_message_id or job.message_id, allow_sending_without_reply=True
            ),
        )
    except TelegramError as exc:
        log.warning("job %s: could not ask for a search: %s", job.id, exc)
        return
    pipeline.store.transition(
        job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, query_prompt_message_id=prompt.message_id
    )


async def on_search_reply(bot: Bot, pipeline: Pipeline, job: Job, message: Message) -> None:
    """A reply to the search prompt or to the picker: search for its text."""
    if job.state is not State.AWAITING_CHOICE:
        await message.reply_text(f"{job.word} is already {STATE_LABELS[job.state]}.")
        return
    words = " ".join(message.text.split())[:MAX_QUERY_LENGTH]
    if not words:
        await message.reply_text("Send the words to search for as a reply to that message.")
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still looking for pictures. Try again in a moment.")
        return
    log.info("job %s: new picture search %r", job.id, words)
    await show_new_pictures(bot, pipeline, job.id, words)


async def show_new_pictures(bot: Bot, pipeline: Pipeline, job_id: int, query: str | None) -> None:
    """Search a new batch (``query`` None = more of the same) and show it as a new
    album and picker. The old picker loses its buttons once the new one is saved."""
    pipeline.busy.add(job_id)
    try:
        await _show_new_pictures(bot, pipeline, pipeline.store.get(job_id), query)
    finally:
        pipeline.busy.discard(job_id)


async def _show_new_pictures(bot: Bot, pipeline: Pipeline, job: Job, query: str | None) -> None:
    try:
        batch = await pipeline.next_pictures(job, query)
    except Exception as exc:
        log.exception("job %s: picture search failed", job.id)
        await notify(bot, job, f"⚠️ The picture search failed: {exc}")
        return
    problems = "".join(f"\n⚠️ {p}" for p in batch.problems)
    if not batch.candidates:
        pipeline.keep_paging(job, batch)
        if batch.new_query:
            text = f"No pictures found for “{batch.query}”."
        else:
            text = f"No more pictures for “{batch.query}”."
        await notify(bot, job, text + problems)
        if batch.exhausted and not batch.new_query and job.picker_message_id:
            # Leave the other buttons, but More pictures would only say this again.
            await best_effort(
                bot.edit_message_reply_markup(
                    job.chat_id,
                    job.picker_message_id,
                    reply_markup=picker_keyboard(
                        job.id, job.image_batch, len(job.image_candidates), more=False
                    ),
                ),
                "hide More pictures",
            )
        return

    warnings = list(job.warnings)
    warnings += [w for w in (f"Pictures: {p}" for p in batch.problems) if w not in warnings]
    try:
        await send_album(bot, job, batch.candidates, pipeline.candidate_data_of(job.id, batch.candidates))
        picker = await bot.send_message(
            job.chat_id,
            picker_text(job, warnings, batch.query, True),
            parse_mode="HTML",
            reply_markup=picker_keyboard(job.id, batch.number, len(batch.candidates), more=not batch.exhausted),
            reply_parameters=reply_to(job),
        )
    except TelegramError as exc:
        log.warning("job %s: could not send the new pictures: %s", job.id, exc)
        pipeline.drop_pictures(job, batch)
        await notify(bot, job, f"⚠️ Telegram did not take the new pictures ({exc}). Try again.")
        return
    if pipeline.commit_pictures(job, batch, picker.message_id):
        old = job.picker_message_id
    else:  # cancelled while searching
        old = picker.message_id
    if old:
        await best_effort(bot.edit_message_reply_markup(job.chat_id, old, reply_markup=None), "remove old buttons")


# --- choice: AWAITING_CHOICE → READY → ADDED ---


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on [1]–[4] or Skip: this is the approval to add the note."""
    query = update.callback_query
    action, job_id, *rest = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(job_id))
    if job is not None and job.id in pipeline.busy and job.state is State.AWAITING_CHOICE:
        await best_effort(query.answer("New pictures are on their way. Pick from those."), "answer a tap")
        return

    # pick:<job>:<batch>:<n>, or pick:<job>:<n> from a picker sent before batches existed.
    number = int(rest[-1]) if action == "pick" else None
    batch = int(rest[0]) if action == "pick" and len(rest) == 2 else 0
    if job is None or not await pipeline.choose(job, number, batch):
        await best_effort(query.answer("This one is already handled."), "answer a repeat tap")
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
        return
    # The choice is saved. Telegram refuses to answer a tap that arrives more than
    # ~15 s late (for example after a network drop), but the note must still be added.
    await best_effort(query.answer(), "answer the tap")
    await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
    await add_job(context.bot, pipeline, job.id, tell_if_closed=True)


# --- duplicate answer: CONFIRM_DUPLICATE(_READY) → ENRICHED / READY / CANCELLED ---


async def on_duplicate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on Add anyway / Cancel."""
    query = update.callback_query
    action, job_id = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    new_state = pipeline.decide_duplicate(int(job_id), add_anyway=action == "dup_yes")
    if new_state is None:
        await best_effort(query.answer("This one is already handled."), "answer a repeat tap")
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
        return
    await best_effort(query.answer(), "answer the tap")
    await best_effort(query.edit_message_reply_markup(None), "remove the buttons")

    job = pipeline.store.get(int(job_id))
    if new_state is State.CANCELLED:
        await notify(context.bot, job, f"🚫 Cancelled: {job.word}")
    elif new_state is State.ENRICHED:
        await process(context.bot, pipeline, job)  # allow_duplicate is set: straight to the picker
    else:  # READY: the picture was chosen before the duplicate turned up
        await add_job(context.bot, pipeline, job.id, tell_if_closed=True)


async def best_effort(call: Awaitable, what: str) -> None:
    """Await a cosmetic Telegram call; log a refusal in one line instead of failing."""
    try:
        await call
    except TelegramError as exc:
        log.warning("could not %s: %s", what, exc)


async def add_job(bot: Bot, pipeline: Pipeline, job_id: int, *, tell_if_closed: bool) -> bool:
    """Try to add a READY job and reply with the outcome. Returns False if Anki is closed."""
    try:
        job = await pipeline.try_add(job_id)
    except DuplicateFound as exc:
        job = pipeline.store.get(job_id)
        if not await notify(
            bot, job, format_duplicates(job.word, exc.matches),
            parse_mode="HTML", reply_markup=duplicate_keyboard(job.id),
        ):
            # Ask again on the next retry rather than wait for an answer to nothing.
            pipeline.store.transition(job_id, State.CONFIRM_DUPLICATE_READY, State.READY)
        return True
    except AnkiUnavailable:
        if tell_if_closed:
            await notify(bot, pipeline.store.get(job_id), "⏳ Anki isn't open. The note will be added as soon as it is.")
        return False
    except AnkiError as exc:  # the job is FAILED; AddFailed included
        log.warning("job %s: not added: %s", job_id, exc)
        await notify(bot, pipeline.store.get(job_id), f"⚠️ The note was not added: {exc}")
        return True
    if job is not None:
        await notify(bot, job, format_summary(job))
    return True


async def retry_ready(context: ContextTypes.DEFAULT_TYPE) -> tuple[int, bool]:
    """Every 60 s, and on /retry: resend pickers that Telegram did not take, then add
    the READY jobs, stopping once Anki proves closed.

    Returns (READY jobs tried, whether Anki was reachable).
    """
    pipeline: Pipeline = context.bot_data["pipeline"]
    for job in pipeline.store.list([State.ENRICHED]):
        if job.id not in pipeline.busy:
            log.info("job %s: sending the picker again", job.id)
            await process(context.bot, pipeline, job)
    ready = pipeline.store.list([State.READY])
    for job in ready:
        if not await add_job(context.bot, pipeline, job.id, tell_if_closed=False):
            if not context.bot_data.get("anki_down"):
                log.warning("Anki is not reachable; %d note(s) waiting", len(ready))
            context.bot_data["anki_down"] = True
            return len(ready), False
    if ready and context.bot_data.pop("anki_down", False):
        log.info("Anki is back; queued notes added")
    return len(ready), True


# --- commands (PLAN.md §8) ---


def format_queue(jobs: list[Job]) -> str:
    if not jobs:
        return "Nothing in the queue."
    lines = ["<b>Queue</b>"]
    for job in jobs:
        line = f"#{job.id} {html.escape(job.word)} — {STATE_LABELS[job.state]}"
        if job.state is State.FAILED and job.error:
            line += f": {html.escape(job.error)}"
        lines.append(line)
    lines.append("\n/cancel &lt;id&gt; removes one.")
    return "\n".join(lines)


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pipeline: Pipeline = context.bot_data["pipeline"]
    jobs = pipeline.store.list([*UNFINISHED, State.FAILED])
    await update.effective_message.reply_text(format_queue(jobs), parse_mode="HTML")


async def cmd_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tried, reachable = await retry_ready(context)
    if tried == 0:
        text = "No notes are waiting for Anki."
    elif reachable:
        text = f"Tried {tried} waiting note(s); see the replies above."
    else:
        text = f"⏳ Anki isn't open. {tried} note(s) still waiting."
    await update.effective_message.reply_text(text)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    args = context.args or []
    if len(args) != 1 or not args[0].lstrip("#").isdigit():
        await message.reply_text("Usage: /cancel <id>. /queue shows the ids.")
        return
    job_id = int(args[0].lstrip("#"))
    pipeline: Pipeline = context.bot_data["pipeline"]
    cancelled, job = await pipeline.cancel(job_id)
    if job is None:
        text = f"There is no job #{job_id}."
    elif cancelled:
        text = f"🚫 Cancelled #{job_id}: {job.word}"
    else:
        text = f"Job #{job_id} ({job.word}) is already {STATE_LABELS[job.state]}."
    await message.reply_text(text)


# --- startup and shutdown ---


async def resume(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs once at startup: pick up jobs that a stop interrupted.

    READY jobs are left to the retry job.
    """
    app = context.application
    pipeline: Pipeline = app.bot_data["pipeline"]
    for job in pipeline.store.list([State.RECEIVED, State.ENRICHED]):
        log.info("job %s: resuming from %s", job.id, job.state)
        try:
            await process(app.bot, pipeline, job)
        except Exception:
            log.exception("job %s: could not resume", job.id)
    waiting = pipeline.store.list(
        [State.CONFIRM_DUPLICATE, State.AWAITING_CHOICE, State.READY, State.CONFIRM_DUPLICATE_READY]
    )
    if waiting:
        log.info("%d job(s) waiting for an answer or for Anki", len(waiting))


async def post_init(app: Application) -> None:
    settings: Settings = app.bot_data["settings"]
    me = await app.bot.get_me()
    await app.bot.set_my_commands(COMMANDS)
    log.info("bot @%s started; answering user %s only", me.username, settings.allowed_user_id)
    if not (settings.pexafy_api_key or settings.pixabay_api_key):
        log.warning("PEXAFY_API_KEY and PIXABAY_API_KEY are both unset; notes get no pictures")

    async with AnkiClient(settings.anki_connect_url) as anki:
        try:
            problems = await check_setup(anki, settings)
        except AnkiUnavailable:
            log.warning("Anki is not reachable at %s; notes will wait in the queue", settings.anki_connect_url)
            problems = None
    if problems:
        for problem in problems:
            log.error("Anki setup: %s", problem)
    elif problems is not None:
        log.info("Anki setup OK: deck %r, note type %r", settings.anki_deck, settings.anki_note_type)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Network drops are routine (polling retries by itself): one line. Anything else: traceback."""
    error = context.error
    # BadRequest subclasses NetworkError but is a real mistake, so it keeps its traceback.
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        log.warning("Telegram network problem: %s", error)
    else:
        log.error("unhandled error", exc_info=error)


async def post_shutdown(app: Application) -> None:
    await app.bot_data["http"].aclose()
    app.bot_data["pipeline"].store.close()


def build_application(settings: Settings) -> Application:
    token = settings.require("telegram_bot_token")
    settings.require("allowed_user_id")
    translator = DeepLTranslator(settings.require("deepl_api_key"))

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    store = JobStore(settings.db_path)
    http = net.new_client()

    app = ApplicationBuilder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data["settings"] = settings
    app.bot_data["http"] = http
    app.bot_data["pipeline"] = Pipeline(settings, store, translator, http)

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^(pick|skip):\d+"))
    app.add_handler(CallbackQueryHandler(on_more, pattern=r"^more:\d+$"))
    app.add_handler(CallbackQueryHandler(on_search, pattern=r"^search:\d+$"))
    app.add_handler(CallbackQueryHandler(on_duplicate, pattern=r"^dup_(yes|no):\d+$"))
    app.add_error_handler(on_error)
    # APScheduler skips a job that starts more than 1 s late by default, and startup
    # (Telegram and Anki checks) can take longer than that: run them however late.
    late_ok = {"misfire_grace_time": None}
    app.job_queue.run_once(resume, when=1, job_kwargs=late_ok)
    app.job_queue.run_repeating(
        retry_ready, interval=RETRY_INTERVAL, first=10, job_kwargs=late_ok
    )
    return app
