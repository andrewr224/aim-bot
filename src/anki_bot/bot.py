"""Telegram handlers, keyboards and the retry job (PLAN.md §4, §5).

Jobs live in SQLite, so keyboards keep working across restarts, and notes
chosen while Anki is closed are added by a retry that runs every 60 s.
"""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import replace

from telegram import (
    Bot,
    BotCommand,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaPhoto,
    LinkPreviewOptions,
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

from . import audio as au
from . import dictionary, media, net
from .anki import AnkiClient, AnkiError, AnkiUnavailable, check_deck
from .config import Settings
from .decks import DeckConfig
from .parser import (
    HELP_TEXT,
    MAX_WORDS,
    NOT_A_WORD,
    Entry,
    Line,
    ParsedMessage,
    ParseError,
    edit_line,
    entry_text,
    parse_entry,
    parse_message,
    utf16_length,
)
from .pipeline import (
    ALREADY_HANDLED,
    MAX_PICTURES,
    TOO_MANY_PICTURES,
    CardChanged,
    DuplicateFound,
    Match,
    Pipeline,
    card_word,
    describe,
    format_summary,
    format_waiting,
)
from .views import (
    audio_caption,
    choice_message,
    deck_question,
    format_entry,  # noqa: F401  (used by tests)
    shorten,
    speakers_view,
    term_label,
)
from .setup import cmd_setup, on_setup
from .store import UNFINISHED, Deck, Job, JobStore, State
from .topics import (
    INBOX_NAME,
    best_effort,
    inbox_thread,
    is_missing_topic,
    replied_message,
    topic_link,
    topic_name,
)
from .translate import DeepLTranslator, TranslationError

log = logging.getLogger(__name__)

RETRY_INTERVAL = 60  # seconds, PLAN §5

COMMANDS = [
    BotCommand("help", "How to send a word"),
    BotCommand("setup", "Choose decks and what their cards get"),
    BotCommand("queue", "Jobs that are not finished"),
    BotCommand("retry", "Add the waiting notes now"),
    BotCommand("cancel", "Cancel a job: /cancel <id>"),
    BotCommand("speakers", "Forvo speaker ratings"),
]

STATE_LABELS = {
    State.AWAITING_DECK: "waiting for its deck",
    State.RECEIVED: "waiting its turn",
    State.ENRICHED: "fetched, waiting its turn",
    State.CONFIRM_DUPLICATE: "waiting for Add anyway / Cancel",
    State.AWAITING_CHOICE: "waiting for your choice",
    State.READY: "waiting for Anki",
    State.CONFIRM_DUPLICATE_READY: "waiting for Add anyway / Cancel",
    State.ADDED: "added",
    State.CANCELLED: "cancelled",
    State.FAILED: "failed",
}


def duplicate_keyboard(job_id: int, matches: list[Match] = ()) -> InlineKeyboardMarkup:
    """Add anyway / Cancel, below an ✏️ button per card that can be updated (PLAN.md §28)."""
    updates = [
        InlineKeyboardButton(
            "✏️ Update card" if len(matches) == 1 else f"✏️ Update {n}", callback_data=f"dup_upd:{job_id}:{m.note_id}"
        )
        for n, m in enumerate(matches, start=1) if m.note_id is not None
    ]
    return InlineKeyboardMarkup(
        [updates[i:i + 3] for i in range(0, len(updates), 3)] + [[
            InlineKeyboardButton("Add anyway", callback_data=f"dup_yes:{job_id}"),
            InlineKeyboardButton("Cancel", callback_data=f"dup_no:{job_id}"),
        ]]
    )


def format_duplicates(word: str, matches: list[Match]) -> str:
    if not matches:
        return f"⚠️ Anki already has a note for <b>{html.escape(word)}</b>.\nAdd it anyway?"
    lines = ["⚠️ Already in Anki:"]
    for n, m in enumerate(matches, start=1):
        line = f"{f'{n}.' if len(matches) > 1 else '•'} <b>{html.escape(m.word)}</b>"
        if m.translation:
            line += f" — {html.escape(m.translation)}"
        lines.append(line)
    update = "Update the card, or add" if any(m.note_id is not None for m in matches) else "Add"
    lines.append(f"\n{update} <b>{html.escape(word)}</b> anyway?")
    return "\n".join(lines)


MAX_QUOTE = 1024  # Telegram's limit for a quote, in UTF-16 units


def reply_to(job: Job) -> ReplyParameters:
    """A reply to the user's message; for a word from a list, quoting its line (§19.1)."""
    if job.quote_position is None:
        return ReplyParameters(job.message_id, allow_sending_without_reply=True)
    return ReplyParameters(
        job.message_id, quote=job.raw_text, quote_position=job.quote_position, allow_sending_without_reply=True
    )


def quote_refused(exc: TelegramError) -> bool:
    """Telegram did not find the quote in the user's message (QUOTE_TEXT_INVALID and the like)."""
    return isinstance(exc, BadRequest) and "quote" in str(exc).lower()


def place(job: Job) -> dict:
    """Where a job's messages go: its topic, as a reply to the user's message."""
    return {"message_thread_id": job.thread_id, "reply_parameters": reply_to(job)}


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler. Silently drops updates from anyone else."""
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    if user is not None and user.id == context.bot.id:
        raise ApplicationHandlerStop  # Telegram's notice of a topic or pin the bot made itself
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
    replied = replied_message(message)
    if replied is not None:
        prompt = pipeline.store.find_prompt(replied.message_id)
        if prompt is not None:
            job, kind, index = prompt
            if kind == OWN_PROMPT_KIND:
                await message.reply_text("Reply to that message with a GIF, photo or video.")
                return
            if kind == MEANING_PROMPT_KIND:
                await on_meaning_reply(context.bot, pipeline, job, message)
                return
            if kind == EDIT_PROMPT_KIND:
                await on_edit_reply(context.bot, pipeline, job, message)
                return
            await on_word_reply(context.bot, pipeline, job, index, message)
            return
        job = pipeline.store.find_by_message(replied.message_id)
        if job is not None:
            await on_search_reply(context.bot, pipeline, job, message)
            return
    deck, problem = deck_for_word(pipeline.store, message.message_thread_id)
    if problem:
        await message.reply_text(problem)
        return
    if deck is None:
        await on_inbox_word(context.bot, pipeline, message)
        return
    parsed = parse_message(message.text, deck.config.language)
    if not parsed.several:
        try:
            entry = parse_entry(message.text, deck.config.language)
        except ParseError as exc:
            log.info("message %s: could not parse", message.message_id)
            await message.reply_text(str(exc))
            return
        job = pipeline.store.create(
            message.chat_id, message.message_id, message.text, entry, deck, message.message_thread_id
        )
        log.info("job %s: parsed %r (%d terms)", job.id, entry.word, len(entry.terms))
        await queue_word(context.bot, pipeline, job)
        return

    # A list (PLAN.md §19.1): one job per line, each quoting its line in replies.
    quotable = not message.entities  # a quote must match the formatting too: keep it simple
    jobs = [
        pipeline.store.create(
            message.chat_id, message.message_id, line.text, line.entry, deck, message.message_thread_id,
            **line_place(line, quotable),
        )
        for line in parsed.lines
    ]
    log.info(
        "message %s: %d words queued, %d unreadable lines%s", message.message_id, len(jobs),
        len(parsed.unreadable), f", stopped at line {parsed.rest.number}" if parsed.rest else "",
    )
    await reply_to_list(message.reply_text, message.message_id, parsed, quotable)
    for job in jobs:
        await queue_word(context.bot, pipeline, job)


def line_place(line: Line, quotable: bool) -> dict[str, int | None]:
    """Where a list's line is in its message, for the store."""
    fits = quotable and utf16_length(line.text) <= MAX_QUOTE
    return {"line_number": line.number, "quote_position": line.position if fits else None}


UNREADABLE_SHOWN = 10  # lines listed in the reply; it must stay under Telegram's 4096 characters
MAX_LINE_SHOWN = 200


def list_reply(parsed: ParsedMessage) -> str:
    """The one reply to a list of words: how many were queued, which lines could not be
    read, and where the rest starts if there were more than MAX_WORDS."""
    count = len(parsed.lines)
    lines = [f"📥 {count} word{'' if count == 1 else 's'} queued."]
    for n, text in parsed.unreadable[:UNREADABLE_SHOWN]:
        lines.append(f"⚠️ Couldn't read line {n}: {html.escape(text[:MAX_LINE_SHOWN])}")
    if len(parsed.unreadable) > UNREADABLE_SHOWN:
        lines.append(f"⚠️ …and {len(parsed.unreadable) - UNREADABLE_SHOWN} more lines I couldn't read.")
    if parsed.rest is not None:
        lines += [
            f"⚠️ Only the first {MAX_WORDS} words were queued. The rest starts at line {parsed.rest.number}:",
            f"<b>{html.escape(parsed.rest.text[:MAX_LINE_SHOWN])}</b>",
            "Send the rest again from there.",
        ]
    if not count:
        lines += ["", html.escape(HELP_TEXT)]
    return "\n".join(lines)


async def reply_to_list(
    send: Callable[..., Awaitable], message_id: int, parsed: ParsedMessage, quotable: bool
) -> None:
    """Send list_reply, quoting the break-off line so a tap on the quote finds it.
    ``send`` sends a text to the topic of the list, which is message ``message_id``."""
    text = list_reply(parsed)
    rest = parsed.rest
    if rest is not None and quotable and utf16_length(rest.text) <= MAX_QUOTE:
        quote = ReplyParameters(
            message_id, quote=rest.text, quote_position=rest.position, allow_sending_without_reply=True
        )
        try:
            await send(text, parse_mode="HTML", reply_parameters=quote)
            return
        except TelegramError as exc:  # a refused quote, or the network: try once plainly
            log.info("message %s: could not send the quoted reply: %s", message_id, exc)
    await best_effort(send(text, parse_mode="HTML"), "answer the list")


def deck_for_word(store: JobStore, thread_id: int | None) -> tuple[Deck | None, str]:
    """(the deck a new word is for, what to tell the user instead). Neither means the
    word was sent in the Inbox (PLAN.md §16.5)."""
    deck = store.deck_by_thread(thread_id)
    if deck is not None:
        return deck, ""
    decks = store.decks()
    if not decks:
        return None, "No deck is set up yet. Run /setup first."
    if len(decks) == 1 and decks[0].thread_id is None:
        return decks[0], ""  # the deck from version 1, before it gets its topic
    if thread_id is not None and thread_id != inbox_thread(store):
        return None, "This topic isn't linked to a deck. Run /setup to add one."
    if not decks_with_topic(store):
        return None, "No deck has a topic. Run /setup, edit a deck and save it to create one."
    return None, ""


# --- the Inbox (PLAN.md §16.5): AWAITING_DECK → RECEIVED in the deck's topic ---

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
MAX_NAME_SHOWN = 100  # characters of a word in the question


def decks_with_topic(store: JobStore) -> list[Deck]:
    return [deck for deck in store.decks() if deck.thread_id is not None]


async def on_inbox_word(bot: Bot, pipeline: Pipeline, message: Message) -> None:
    """A word sent in the Inbox: ask for its deck. A list gets a question per word. With
    only one deck there is nothing to ask, and the message moves there as a whole."""
    parsed = parse_message(message.text, "es")  # what can be read does not depend on the language
    if not parsed.lines:
        if parsed.several:
            await message.reply_text(list_reply(parsed), parse_mode="HTML")
        else:
            await message.reply_text(NOT_A_WORD)
        return
    store = pipeline.store
    log.info("message %s: %d word(s) in the Inbox", message.message_id, len(parsed.lines))

    def create(text: str, word: str, **line) -> Job:
        return store.create_without_deck(
            message.chat_id, message.message_id, text, word, message.message_thread_id, **line
        )

    decks = store.decks()
    if len(decks) == 1:
        word = shorten(parsed.lines[0].entry.word, MAX_NAME_SHOWN)
        if len(parsed.lines) > 1:
            word += f" + {len(parsed.lines) - 1} more"
        job = create(message.text.strip(), word)  # stripped, as Telegram will keep it
        if await move_to_deck(bot, pipeline, job, decks[0]) is not None:
            await ask_deck(bot, pipeline, job.id)
        return

    quotable = not message.entities
    jobs = [
        create(
            line.text, shorten(line.entry.word, MAX_NAME_SHOWN),
            **(line_place(line, quotable) if parsed.several else {}),
        )
        for line in parsed.lines
    ]
    if parsed.several:
        await reply_to_list(message.reply_text, message.message_id, parsed, quotable)
    await ask_decks(bot, pipeline, jobs)


async def ask_decks(bot: Bot, pipeline: Pipeline, jobs: list[Job]) -> None:
    """Ask for each word in turn, stopping at the first Telegram does not take (a long
    list can reach its limit on messages): the retry loop asks the rest."""
    for job in jobs:
        if not await ask_deck(bot, pipeline, job.id):
            break


async def ask_deck(bot: Bot, pipeline: Pipeline, job_id: int) -> bool:
    """Send the question, unless it is out already. False if Telegram did not take it."""
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_DECK or job.status_message_id or job.id in pipeline.busy:
        return True
    pipeline.busy.add(job.id)  # so the retry loop does not ask at the same time
    try:
        text, markup = deck_question(job, decks_with_topic(pipeline.store))
        question = await notify(bot, job, text, parse_mode="HTML", reply_markup=markup)
        if question is not None:
            pipeline.store.update(job.id, status_message_id=question.message_id)
        return question is not None
    finally:
        pipeline.busy.discard(job.id)


async def on_deck(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The answer to "Which deck is … for?"."""
    query = update.callback_query
    _, job_id, deck_id = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    store = pipeline.store
    job = store.get(int(job_id))
    if job is None or job.state is not State.AWAITING_DECK:
        await already_handled(query)
        return
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return
    deck = store.deck(int(deck_id))
    if deck is None or deck.thread_id is None:
        problem = "That deck is no longer set up, or has no topic. See /setup."
    else:
        problem = await move_to_deck(context.bot, pipeline, job, deck)
    if problem is None:
        await best_effort(query.answer(), "answer the tap")
        return
    await best_effort(query.answer(problem, show_alert=True), "answer the tap")
    text, markup = deck_question(job, decks_with_topic(store))  # the decks may have changed
    await best_effort(query.edit_message_text(text, parse_mode="HTML", reply_markup=markup), "ask again")


async def move_to_deck(bot: Bot, pipeline: Pipeline, job: Job, deck: Deck) -> str | None:
    """Post the message in the deck's topic and queue its words there, leaving a link in
    the Inbox. Returns None, or, if nothing was moved, a problem to tell the user."""
    store = pipeline.store
    pipeline.busy.add(job.id)
    try:
        posted = await bot.send_message(
            job.chat_id, job.raw_text, message_thread_id=deck.thread_id, link_preview_options=NO_PREVIEW
        )
    except TelegramError as exc:
        log.warning("job %s: could not move it to %r: %s", job.id, deck.config.deck, exc)
        if is_missing_topic(exc):
            store.update_deck(deck.id, deck.config, None)
            return "That deck's topic was deleted. Run /setup, edit the deck and save it to create it again."
        return "Telegram did not take the word. Try again in a moment."
    finally:
        pipeline.busy.discard(job.id)

    parsed = parse_message(job.raw_text, deck.config.language)
    first, *others = parsed.lines
    # No await from here until every word is stored, so nothing sees half a list.
    if not store.give_deck(
        job.id, posted.message_id, first.text if parsed.several else job.raw_text, first.entry, deck,
        **(line_place(first, True) if parsed.several else {}),
    ):  # cancelled while it was being posted
        await best_effort(bot.delete_message(job.chat_id, posted.message_id), "delete the moved word")
        return ALREADY_HANDLED
    jobs = [store.get(job.id)] + [
        store.create(
            job.chat_id, posted.message_id, line.text, line.entry, deck, deck.thread_id, **line_place(line, True)
        )
        for line in others
    ]
    log.info("job %s: moved to %r with %d word(s)", job.id, deck.config.deck, len(jobs))

    link = f'<a href="{topic_link(bot.username, deck.thread_id)}">{html.escape(topic_name(deck.config))}</a>'
    await show_status(  # in the Inbox: ``job`` still has its place and question
        bot, pipeline, job, f"{html.escape(job.word)} → {link}", keep=False,
        parse_mode="HTML", link_preview_options=NO_PREVIEW,
    )
    if parsed.several:
        def send(text: str, **kwargs) -> Awaitable:
            return bot.send_message(job.chat_id, text, message_thread_id=deck.thread_id, **kwargs)

        await reply_to_list(send, posted.message_id, parsed, True)
    for moved in jobs:
        await queue_word(bot, pipeline, moved)
    return None


async def notify(bot: Bot, job: Job, text: str, **kwargs) -> Message | None:
    """Reply to the job's message. A Telegram failure is logged, not raised, so a
    lost reply never stops the work around it. Returns the message, or None."""
    try:
        return await bot.send_message(job.chat_id, text, **place(job), **kwargs)
    except TelegramError as exc:
        if quote_refused(exc) and job.quote_position is not None:
            return await notify(bot, without_quote(job), text, **kwargs)
        log.warning("job %s: could not send a reply: %s", job.id, exc)
        return None


def without_quote(job: Job) -> Job:
    log.info("job %s: Telegram refused the quote of its line; replying without it", job.id)
    return replace(job, quote_position=None)


async def say(bot: Bot, pipeline: Pipeline, job: Job, text: str, **kwargs) -> Message | None:
    """A notice that belongs to the word's turn: deleted with its other messages once
    the word is done (PLAN.md §18.3)."""
    message = await notify(bot, job, text, **kwargs)
    if message is not None:
        pipeline.store.add_messages(job.id, [message.message_id])
    return message


async def clear_messages(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """Delete everything the bot sent for the word's turn: albums, the choice message,
    notices and prompts. The user's message and the status line stay (PLAN.md §18.3).

    Bots can only delete messages from the last 48 hours: if Telegram refuses, the
    choice message at least loses its buttons.
    """
    await drop_prompts(bot, pipeline.store, job)
    current = pipeline.store.get(job.id)
    if current is None:
        return
    ids = set(current.message_ids)
    for term in current.audio:
        ids.update(term.get("album_ids", []))
    if current.picker_message_id:
        ids.add(current.picker_message_id)
    pipeline.store.update(job.id, message_ids=[])
    ids = sorted(ids)
    for start in range(0, len(ids), DELETE_AT_ONCE):
        try:
            await bot.delete_messages(job.chat_id, ids[start:start + DELETE_AT_ONCE])
        except TelegramError as exc:
            log.info("job %s: could not delete its messages: %s", job.id, exc)
            if current.picker_message_id:
                await best_effort(
                    bot.edit_message_reply_markup(job.chat_id, current.picker_message_id, reply_markup=None),
                    "remove the buttons",
                )


async def show_status(bot: Bot, pipeline: Pipeline, job: Job, text: str, *, keep: bool = True, **kwargs) -> None:
    """The one line a finished word leaves: it replaces the "⏳ waiting for Anki" line (or
    the Inbox's question) if there is one, otherwise it is a new reply. ``keep``
    remembers the new one, to edit it later."""
    if job.status_message_id is not None:
        if await best_effort(
            bot.edit_message_text(text, job.chat_id, job.status_message_id, **kwargs), "update the status line"
        ):
            return
    message = await notify(bot, job, text, **kwargs)
    if message is not None and keep:
        pipeline.store.update(job.id, status_message_id=message.message_id)


# --- one word at a time (PLAN.md §17) ---

FETCH_AHEAD = 3  # words fetched ahead of the current one in a topic
DELETE_AT_ONCE = 100  # Telegram's limit for deleteMessages
CURRENT = (State.AWAITING_CHOICE, State.CONFIRM_DUPLICATE)  # out, waiting for the user
QUEUED = (State.RECEIVED, State.ENRICHED)  # their turn has not come yet


async def process(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """Fetch a RECEIVED job now, then let its topic's queue move on.

    Safe to call again for the same job: it works from the stored state and skips
    jobs another call is working on. The job is shown only when its turn comes.
    """
    if job.state is State.RECEIVED and job.id not in pipeline.busy:
        pipeline.busy.add(job.id)
        try:
            await fetch(bot, pipeline, job.id)
        finally:
            pipeline.busy.discard(job.id)
    await advance(bot, pipeline, job.chat_id, job.thread_id)


async def queue_word(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """A new word joins the end of its topic's queue."""
    await advance(bot, pipeline, job.chat_id, job.thread_id)


async def fetch(bot: Bot, pipeline: Pipeline, job_id: int) -> None:
    """RECEIVED → ENRICHED. A failure is told to the user straight away; the job is then FAILED."""
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.RECEIVED:
        return
    try:
        await pipeline.enrich(job)
    except TranslationError as exc:
        log.warning("job %s: translation failed: %s", job.id, exc)
        await notify(bot, job, f"⚠️ {exc}\nResend it with the translation, for example: {job.word} = …")
    except Exception:
        log.exception("job %s: fetching failed", job.id)
        job = pipeline.store.get(job.id)
        await notify(bot, job, f"⚠️ Something went wrong fetching {job.word}: {job.error}\nPlease send it again.")


def start_fetch(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """Fetch a job in the background, then move its topic on."""
    pipeline.busy.add(job.id)  # before the task runs, so no other call starts it too

    async def run() -> None:
        try:
            await fetch(bot, pipeline, job.id)
        except Exception as exc:
            # A bug, not a fetch error (those are handled in fetch). Fail the word rather
            # than start it again and again, so the words behind it still get their turn.
            log.exception("job %s: fetch task failed", job.id)
            pipeline.store.transition(job.id, State.RECEIVED, State.FAILED, error=describe(exc))
        finally:
            pipeline.busy.discard(job.id)
        try:
            await advance(bot, pipeline, job.chat_id, job.thread_id)
        except Exception:
            log.exception("job %s: could not move the queue on", job.id)

    task = asyncio.create_task(run())
    pipeline.tasks.add(task)
    task.add_done_callback(pipeline.tasks.discard)


async def advance(bot: Bot, pipeline: Pipeline, chat_id: int, thread_id: int | None) -> None:
    """Move a topic's queue on: fetch up to FETCH_AHEAD words ahead, show the next
    word if none is current, and keep the current choice message's count right.

    Called after anything that changes a topic's queue. A word with nothing to
    approve is added without taking a turn, so the next one follows straight away.
    """
    store = pipeline.store
    async with pipeline.topic_locks[(chat_id, thread_id)]:
        while True:
            current = store.topic_jobs(chat_id, thread_id, CURRENT)
            queued = store.topic_jobs(chat_id, thread_id, QUEUED)
            # The head becomes current once fetched, so with none current it fetches one more.
            for job in queued[: FETCH_AHEAD + (0 if current else 1)]:
                if job.state is State.RECEIVED and job.id not in pipeline.busy:
                    start_fetch(bot, pipeline, job)
            if current or not queued:
                break
            head = queued[0]
            if head.state is not State.ENRICHED or head.id in pipeline.busy:
                break  # still fetching: its task calls advance again when done
            pipeline.busy.add(head.id)
            try:
                await present(bot, pipeline, head)
            except Exception as exc:
                # A bug or broken media, not Telegram: trying again would fail again and
                # hold up every word behind it, so this word fails and the queue moves on.
                log.exception("job %s: could not show it", head.id)
                if store.transition(head.id, State.ENRICHED, State.FAILED, error=describe(exc)):
                    pipeline.remove_media(head.id)
                    await clear_messages(bot, pipeline, head)
                    await notify(bot, head, f"⚠️ Something went wrong showing {head.word}: {describe(exc)}\nPlease send it again.")
            finally:
                pipeline.busy.discard(head.id)
            if store.get(head.id).state is State.ENRICHED:
                break  # Telegram did not take it: the retry loop tries again
        await update_waiting(bot, pipeline, chat_id, thread_id)


async def present(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """An ENRICHED job's turn: the duplicate question, the choice message, or, with
    nothing to approve, the add itself."""
    matches = await pipeline.check_before_picker(job)
    if matches:
        if not await say(
            bot, pipeline,
            job, format_duplicates(job.word, matches),
            parse_mode="HTML", reply_markup=duplicate_keyboard(job.id, matches),
        ):
            # Ask again on the next retry rather than wait for an answer to nothing.
            pipeline.store.transition(job.id, State.CONFIRM_DUPLICATE, State.ENRICHED)
        return

    if pipeline.approve_without_asking(job):
        await add_job(bot, pipeline, job.id, tell_if_closed=True)
        return

    try:
        try:
            await send_picker(bot, pipeline, job)
        except BadRequest as exc:
            if not (quote_refused(exc) and job.quote_position is not None):
                raise
            job = pipeline.store.update(job.id, quote_position=None)
            log.info("job %s: Telegram refused the quote of its line; sending without it", job.id)
            await send_picker(bot, pipeline, job)
    except BadRequest as exc:
        # Telegram will refuse it again, so retrying would only repeat the error.
        log.warning("job %s: Telegram refused the picker: %s", job.id, exc)
        pipeline.store.transition(job.id, State.ENRICHED, State.FAILED, error=f"Telegram: {exc}")
        pipeline.remove_media(job.id)
        await clear_messages(bot, pipeline, job)
        await notify(bot, job, f"⚠️ Telegram refused the pictures for {job.word} ({exc}). Please send it again.")
    except TelegramError as exc:
        # A network problem: the job stays ENRICHED and the retry loop sends it again.
        log.warning("job %s: could not send the picker, will retry: %s", job.id, exc)


def choice_of(pipeline: Pipeline, job: Job) -> tuple[str, InlineKeyboardMarkup]:
    """The job's choice message, with the count of words waiting behind it."""
    waiting = pipeline.store.count_waiting(job.chat_id, job.thread_id, besides=job.id)
    pipeline.shown_waiting[job.id] = waiting
    return choice_message(job, waiting)


async def update_waiting(bot: Bot, pipeline: Pipeline, chat_id: int, thread_id: int | None) -> None:
    """Edit the current choice message if the number of words behind it changed."""
    for job in pipeline.store.topic_jobs(chat_id, thread_id, [State.AWAITING_CHOICE]):
        waiting = pipeline.store.count_waiting(chat_id, thread_id, besides=job.id)
        if not job.picker_message_id or pipeline.shown_waiting.get(job.id) == waiting:
            continue
        text, markup = choice_of(pipeline, job)
        await best_effort(
            bot.edit_message_text(text, chat_id, job.picker_message_id, parse_mode="HTML", reply_markup=markup),
            "update the waiting count",
        )


async def after_choice(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """The word left its turn (saved, cancelled or failed): show the next one."""
    pipeline.shown_waiting.pop(job.id, None)
    await advance(bot, pipeline, job.chat_id, job.thread_id)


async def send_picker(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """The first messages for an ENRICHED job: an audio album per term, the
    picture album, then the choice message. The job then waits in AWAITING_CHOICE."""
    if job.card:
        pipeline.store.add_messages(job.id, await send_card_media(bot, pipeline, job))
    terms = [dict(term) for term in job.audio]
    for index, term in enumerate(terms):
        if term["batches"]:
            try:
                term["album_ids"] = await send_audio_album(
                    bot, pipeline, job, index, term, term["batches"][0], 1
                )
            except BadRequest as exc:
                if quote_refused(exc):
                    raise
                log.warning("job %s: Telegram refused the recordings: %s", job.id, exc)
    pipeline.store.add_messages(job.id, [i for term in terms for i in term["album_ids"]])
    candidates = job.image_candidates
    warnings = list(job.warnings)
    try:
        pipeline.store.add_messages(job.id, await send_album(bot, job, candidates, pipeline.candidate_data(job)))
    except BadRequest as exc:
        if quote_refused(exc):
            raise
        # Telegram would not take the pictures (e.g. one it cannot process): offer No picture only.
        log.warning("job %s: Telegram refused the pictures: %s", job.id, exc)
        candidates = []
        warnings.append(f"Pictures: Telegram refused them ({exc})")
    shown = replace(job, audio=terms, image_candidates=candidates, warnings=warnings)
    text, markup = choice_of(pipeline, shown)
    picker = await bot.send_message(
        job.chat_id, text, parse_mode="HTML", reply_markup=markup, **place(job)
    )
    pipeline.store.transition(
        job.id, State.ENRICHED, State.AWAITING_CHOICE,
        picker_message_id=picker.message_id, audio=terms, image_candidates=candidates, warnings=warnings,
    )


ALBUM_SIZE = 10  # Telegram's limit


async def send_card_media(bot: Bot, pipeline: Pipeline, job: Job) -> list[int]:
    """What the card being updated has now, numbered like its buttons. An animation is
    shown as a still, since an album does not take GIFs. Returns the message ids."""
    folder = pipeline.media_dir(job.id)
    recordings = [
        InputMediaAudio(
            (folder / s["file"]).read_bytes(), caption=f"Card {n}", title=job.word, performer="On the card",
            filename=s["file"],
        )
        for n, s in enumerate(job.card["sounds"], start=1)
    ]
    photos = [
        InputMediaPhoto((folder / p["file"]).read_bytes(), caption=f"Card {n}")
        for n, p in enumerate(job.card["pictures"], start=1)
    ]
    ids: list[int] = []
    for items in (recordings, photos):
        for start in range(0, len(items), ALBUM_SIZE):
            album = items[start:start + ALBUM_SIZE]
            try:
                if len(album) > 1:
                    ids += [m.message_id for m in await bot.send_media_group(job.chat_id, album, **place(job))]
                elif items is photos:
                    message = await bot.send_photo(job.chat_id, album[0].media, caption=album[0].caption, **place(job))
                    ids.append(message.message_id)
                else:
                    message = await bot.send_audio(
                        job.chat_id, album[0].media, caption=album[0].caption, title=job.word, performer="On the card",
                        **place(job),
                    )
                    ids.append(message.message_id)
            except BadRequest as exc:
                if quote_refused(exc):
                    raise
                log.warning("job %s: Telegram refused the card's media: %s", job.id, exc)
    return ids


async def send_album(bot: Bot, job: Job, candidates: list[dict], data: list[bytes]) -> list[int]:
    """The pictures, captioned 1–4. An album cannot carry buttons, so the picker follows.
    Returns the message ids."""
    photos = [
        InputMediaPhoto(d, caption=f"{i} · {c['source']}")
        for i, (c, d) in enumerate(zip(candidates, data, strict=True), start=1)
    ]
    if len(photos) > 1:
        messages = await bot.send_media_group(job.chat_id, photos, **place(job))
        return [m.message_id for m in messages]
    if photos:
        message = await bot.send_photo(
            job.chat_id, photos[0].media, caption=photos[0].caption, **place(job)
        )
        return [message.message_id]
    return []


async def send_audio_album(
    bot: Bot, pipeline: Pipeline, job: Job, index: int, term: dict, ids: list[int], first: int
) -> list[int]:
    """Recordings ``ids`` of term ``index`` as one album (a single one as plain audio),
    numbered from ``first``. Returns the message ids."""
    folder = pipeline.media_dir(job.id)
    title = term_label(job, index)
    tracks = []
    for number, recording_id in enumerate(ids, start=first):
        option = au.option(term, recording_id)
        tracks.append(
            InputMediaAudio(
                (folder / term["files"][str(recording_id)]).read_bytes(),
                caption=audio_caption(number, option),
                title=title,
                performer=option["username"],
                filename=f"{number}-{option['username']}.mp3",
            )
        )
    if len(tracks) > 1:
        messages = await bot.send_media_group(job.chat_id, tracks, **place(job))
        return [m.message_id for m in messages]
    t = tracks[0]
    message = await bot.send_audio(
        job.chat_id, t.media, caption=t.caption, title=t.title, performer=t.performer,
        filename=t.media.filename, **place(job),
    )
    return [message.message_id]


async def replace_choice(bot: Bot, pipeline: Pipeline, job: Job) -> None:
    """Send the choice message again at the bottom, below the newest album, and
    delete the old one (or, if Telegram won't delete it, take its buttons away)."""
    text, markup = choice_of(pipeline, job)
    old = job.picker_message_id
    try:
        message = await bot.send_message(
            job.chat_id, text, parse_mode="HTML", reply_markup=markup, **place(job)
        )
    except TelegramError as exc:
        log.warning("job %s: could not send the choice message again: %s", job.id, exc)
        if old:  # keep the old one, brought up to date
            await best_effort(
                bot.edit_message_text(text, job.chat_id, old, parse_mode="HTML", reply_markup=markup),
                "update the choice message",
            )
        return
    pipeline.store.update(job.id, picker_message_id=message.message_id)
    if old:
        await drop_message(bot, job.chat_id, old)


async def drop_message(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramError as exc:
        log.info("could not delete message %s (%s); removing its buttons", message_id, exc)
        await best_effort(bot.edit_message_reply_markup(chat_id, message_id, reply_markup=None), "remove old buttons")


async def refresh_choice(query, pipeline: Pipeline, job: Job) -> None:
    """Show a tick or No audio in place."""
    text, markup = choice_of(pipeline, job)
    await best_effort(query.edit_message_text(text, parse_mode="HTML", reply_markup=markup), "update the choice")


# --- more pictures (PLAN.md §13): AWAITING_CHOICE → AWAITING_CHOICE ---

SEARCH_PROMPT = "What should I search for?"
SEARCH_PLACEHOLDER = "e.g. kitchen cupboard"
WORD_PROMPT = "Which word should I look up on Forvo instead of “{word}”?"
WORD_PLACEHOLDER = "e.g. extrañar"
MAX_QUERY_LENGTH = 100
NO_PICTURES = "This deck's notes have no picture."
BUSY = "Just a moment, still fetching…"


async def on_more(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔄 More pictures: the next batch for the same search."""
    query = update.callback_query
    job_id = int(query.data.split(":")[1])
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_CHOICE or not job.image_query:
        await already_handled(query)
        return
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return
    await best_effort(query.answer("Looking for more pictures…"), "answer the tap")
    await show_new_pictures(context.bot, pipeline, job.id, None)


async def already_handled(query) -> None:
    await best_effort(query.answer("This one is already handled."), "answer a late tap")
    await best_effort(query.edit_message_reply_markup(None), "remove the buttons")


async def drop_prompts(bot: Bot, store: JobStore, job: Job) -> None:
    """Delete the job's ForceReply prompts. While one is in the chat, Telegram can open
    the chat as a reply to it every time, even after it was answered."""
    for message_id in store.open_prompts(job.id):
        try:
            await bot.delete_message(job.chat_id, message_id)
        except BadRequest as exc:  # already gone, or too old to delete: trying again won't help
            log.info("job %s: could not delete prompt %s: %s", job.id, message_id, exc)
        except TelegramError as exc:  # retry_ready tries again once the job is past its choice
            log.warning("job %s: could not delete prompt %s: %s", job.id, message_id, exc)
            continue
        store.forget_prompt(message_id)


async def ask_for_text(
    bot: Bot, store: JobStore, job: Job, prompt: str, placeholder: str, parse_mode: str | None = None
) -> Message | None:
    """A ForceReply prompt under the choice message, in place of the job's earlier one."""
    try:
        message = await bot.send_message(
            job.chat_id,
            prompt,
            parse_mode=parse_mode,
            reply_markup=ForceReply(input_field_placeholder=placeholder),
            message_thread_id=job.thread_id,
            reply_parameters=ReplyParameters(
                job.picker_message_id or job.message_id, allow_sending_without_reply=True
            ),
        )
    except TelegramError as exc:
        log.warning("job %s: could not ask for text: %s", job.id, exc)
        return None
    await drop_prompts(bot, store, job)
    return message


async def on_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔍 Search for…: ask for the words; the reply to the prompt is the new search."""
    query = update.callback_query
    job_id = int(query.data.split(":")[1])
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_CHOICE:
        await already_handled(query)
        return
    await best_effort(query.answer(), "answer the tap")
    prompt = await ask_for_text(context.bot, pipeline.store, job, SEARCH_PROMPT, SEARCH_PLACEHOLDER)
    if prompt is not None:
        pipeline.store.transition(
            job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, query_prompt_message_id=prompt.message_id
        )


def reply_words(message: Message) -> str:
    return " ".join(message.text.split())[:MAX_QUERY_LENGTH]


async def on_search_reply(bot: Bot, pipeline: Pipeline, job: Job, message: Message) -> None:
    """A reply to the search prompt or to the picker: search for its text."""
    if job.state is not State.AWAITING_CHOICE:
        await message.reply_text(f"{job.word} is already {STATE_LABELS[job.state]}.")
        return
    if not job.deck.has("picture"):
        await message.reply_text(NO_PICTURES)
        return
    words = reply_words(message)
    if not words:
        await message.reply_text("Send the words to search for as a reply to that message.")
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still fetching. Try again in a moment.")
        return
    log.info("job %s: new picture search %r", job.id, words)
    await drop_prompts(bot, pipeline.store, job)
    await show_new_pictures(bot, pipeline, job.id, words)


async def show_new_pictures(bot: Bot, pipeline: Pipeline, job_id: int, query: str | None) -> None:
    """Search a new batch (``query`` None = more of the same) and show it as a new
    album and choice message. The old choice message goes once the new one is saved."""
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
        await say(bot, pipeline, job, f"⚠️ The picture search failed: {exc}")
        return
    problems = "".join(f"\n⚠️ {p}" for p in batch.problems)
    if not batch.candidates:
        pipeline.keep_paging(job, batch)
        if batch.new_query:
            text = f"No pictures found for “{batch.query}”."
        else:
            text = f"No more pictures for “{batch.query}”."
        await say(bot, pipeline, job, text + problems)
        if batch.exhausted and not batch.new_query and job.picker_message_id:
            # Leave the other buttons, but More pictures would only say this again.
            _, markup = choice_of(pipeline, replace(job, image_paging=batch.paging))
            await best_effort(
                bot.edit_message_reply_markup(job.chat_id, job.picker_message_id, reply_markup=markup),
                "hide More pictures",
            )
        return

    warnings = list(job.warnings)
    warnings += [w for w in (f"Pictures: {p}" for p in batch.problems) if w not in warnings]
    shown = replace(
        job, image_candidates=batch.candidates, image_batch=batch.number, image_query=batch.query,
        image_paging=batch.paging, warnings=warnings,
    )
    text, markup = choice_of(pipeline, shown)
    try:
        album = await send_album(bot, job, batch.candidates, pipeline.candidate_data_of(job.id, batch.candidates))
        pipeline.store.add_messages(job.id, album)
        picker = await bot.send_message(
            job.chat_id, text, parse_mode="HTML", reply_markup=markup, **place(job)
        )
    except TelegramError as exc:
        log.warning("job %s: could not send the new pictures: %s", job.id, exc)
        pipeline.drop_pictures(job, batch)
        await say(bot, pipeline, job, f"⚠️ Telegram did not take the new pictures ({exc}). Try again.")
        return
    if pipeline.commit_pictures(job, batch, picker.message_id):
        if job.picker_message_id:
            await drop_message(bot, job.chat_id, job.picker_message_id)
    else:  # cancelled while searching
        await best_effort(
            bot.edit_message_reply_markup(job.chat_id, picker.message_id, reply_markup=None), "remove buttons"
        )


# --- the user's own picture (PLAN.md §15.1, §18.2): selected, AWAITING_CHOICE stays ---

OWN_PROMPT_KIND = "own_picture"
OWN_PROMPT = "Send me a GIF, photo or video for “{word}”."
OWN_PLACEHOLDER = "Attach a GIF, photo or video"
MAX_DOWNLOAD = 20 * 1024 * 1024  # Telegram's limit for bots


async def on_own(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """📎 Use my own: ask for the file; a reply to the prompt belongs to this word."""
    query = update.callback_query
    job_id = int(query.data.split(":")[1])
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(job_id)
    if job is None or job.state is not State.AWAITING_CHOICE:
        await already_handled(query)
        return
    if len(job.picture_choice) >= MAX_PICTURES:
        await best_effort(query.answer(TOO_MANY_PICTURES), "answer the tap")
        return
    await best_effort(query.answer(), "answer the tap")
    prompt = await ask_for_text(
        context.bot, pipeline.store, job, OWN_PROMPT.format(word=job.word), OWN_PLACEHOLDER
    )
    if prompt is not None:
        pipeline.store.add_prompt(prompt.message_id, job.id, OWN_PROMPT_KIND, 0)


def attached_file(message: Message):
    """The GIF, video or picture in a message, or None for anything else."""
    # Telegram also fills in ``document`` for a GIF, so look at ``animation`` first.
    if message.animation or message.video:
        return message.animation or message.video
    if message.photo:
        return message.photo[-1]  # the largest size
    document = message.document
    if document and (document.mime_type or "").startswith(("image/", "video/")):
        return document
    return None


def job_for_file(pipeline: Pipeline, message: Message) -> tuple[Job | None, str]:
    """(the job a file is for, or None; what to tell the user if None).

    A reply names its word. Otherwise the file is used only if one word could be meant.
    """
    store = pipeline.store
    replied = replied_message(message)
    if replied is not None:
        prompt = store.find_prompt(replied.message_id)
        job = (
            prompt[0] if prompt
            else store.find_by_message(replied.message_id) or store.find_by_word_message(replied.message_id)
        )
        if job is None:
            return None, "I can't tell which word this is for. Reply to the word, or to its message with the buttons."
        if job.state is not State.AWAITING_CHOICE:
            return None, f"{job.word} is not waiting for a picture ({STATE_LABELS[job.state]})."
        if not job.deck.has("picture"):
            return None, NO_PICTURES
        return job, ""
    # One word at a time per topic (PLAN.md §17): the topic's current word, if it takes pictures.
    chat_id, thread_id = message.chat_id, message.message_thread_id
    current = [j for j in store.topic_jobs(chat_id, thread_id, [State.AWAITING_CHOICE]) if j.deck.has("picture")]
    if len(current) > 1:  # only jobs from before the queue
        return None, "Which word is this for? Reply to its message with the picture."
    if current:
        return current[0], ""
    queued = [j for j in store.topic_jobs(chat_id, thread_id, QUEUED) if j.deck.has("picture")]
    if queued:
        return None, f"Still fetching {queued[0].word}. Send the picture again once its buttons appear."
    return None, "No word is waiting for a picture. Send the word first."


async def on_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A GIF, photo or video: add it to the waiting word's selected pictures (PLAN.md §27)."""
    message = update.effective_message
    pipeline: Pipeline = context.bot_data["pipeline"]
    # An album arrives as one message per item: use the first and ignore the others.
    group = message.media_group_id
    if group is not None:
        if context.bot_data.get("last_album") == group:
            return
        context.bot_data["last_album"] = group

    attached = attached_file(message)
    if attached is None:
        await message.reply_text("I can only use a GIF, photo or video as a picture.")
        return
    job, problem = job_for_file(pipeline, message)
    if job is None:
        await message.reply_text(problem)
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still fetching. Try again in a moment.")
        return
    if len(job.picture_choice) >= MAX_PICTURES:
        await message.reply_text(TOO_MANY_PICTURES)
        return
    if (attached.file_size or 0) > MAX_DOWNLOAD:
        await message.reply_text("That file is too big: Telegram lets bots download at most 20 MB.")
        return

    pipeline.busy.add(job.id)
    try:
        file = await context.bot.get_file(attached.file_id)
        data = bytes(await file.download_as_bytearray())
        chosen = await pipeline.select_own(job, data, is_gif=bool(message.animation))
    except TelegramError as exc:
        log.warning("job %s: could not download the user's file: %s", job.id, exc)
        await message.reply_text("⚠️ I could not download that file from Telegram. Try again.")
        return
    except media.MediaError as exc:
        await message.reply_text(f"⚠️ {exc}\n{job.word} is still waiting for a picture.")
        return
    finally:
        pipeline.busy.discard(job.id)
    if not chosen:  # cancelled while converting
        return
    await drop_prompts(context.bot, pipeline.store, job)
    job = pipeline.store.get(job.id)
    if job.picker_message_id:
        text, markup = choice_of(pipeline, job)
        await best_effort(
            context.bot.edit_message_text(
                text, job.chat_id, job.picker_message_id, parse_mode="HTML", reply_markup=markup
            ),
            "show the selected picture",
        )


# --- choosing the audio (PLAN.md §14): AWAITING_CHOICE → AWAITING_CHOICE ---


def audio_tap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """(query, pipeline, job, term index, rest of the data) for an audio button."""
    query = update.callback_query
    _, job_id, index, *rest = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    return query, pipeline, pipeline.store.get(int(job_id)), int(index), rest


async def check_audio_tap(query, pipeline: Pipeline, job: Job | None, index: int) -> bool:
    if job is None or job.state is not State.AWAITING_CHOICE or not 0 <= index < len(job.audio):
        await already_handled(query)
        return False
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return False
    return True


async def on_track(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A track button: move the tick. ✅ Add approves the note."""
    query, pipeline, job, index, rest = audio_tap(update, context)
    if not await check_audio_tap(query, pipeline, job, index):
        return
    if au.ticked_track(job.audio[index]) == int(rest[0]):  # already ticked: nothing to redraw
        await best_effort(query.answer(), "answer the tap")
        return
    updated = pipeline.audio_tick(job, index, int(rest[0]))
    if updated is None:
        await already_handled(query)
        return
    await best_effort(query.answer(), "answer the tap")
    await refresh_choice(query, pipeline, updated)


async def on_no_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, pipeline, job, index, _ = audio_tap(update, context)
    if not await check_audio_tap(query, pipeline, job, index):
        return
    updated = pipeline.audio_none(job, index)
    if updated is None:
        await already_handled(query)
        return
    await best_effort(query.answer(), "answer the tap")
    await refresh_choice(query, pipeline, updated)


async def on_more_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔄 More audio, or 👁 Show hidden: the next batch as a new album below the others."""
    query, pipeline, job, index, _ = audio_tap(update, context)
    if not await check_audio_tap(query, pipeline, job, index):
        return
    hidden = query.data.startswith("ahidden:")
    await best_effort(query.answer("Fetching more recordings…"), "answer the tap")
    await run_audio_step(
        context.bot, pipeline, job.id, index, lambda j: pipeline.audio_more(j, index, hidden=hidden)
    )


async def on_other_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🔍 Other word…: ask which word to look up; the reply to the prompt is it."""
    query, pipeline, job, index, _ = audio_tap(update, context)
    if not await check_audio_tap(query, pipeline, job, index):
        return
    await best_effort(query.answer(), "answer the tap")
    prompt = await ask_for_text(
        context.bot, pipeline.store, job,
        WORD_PROMPT.format(word=job.audio[index]["word"]), WORD_PLACEHOLDER,
    )
    if prompt is not None:
        pipeline.store.add_prompt(prompt.message_id, job.id, "audio_word", index)


async def on_word_reply(bot: Bot, pipeline: Pipeline, job: Job, index: int, message: Message) -> None:
    if job.state is not State.AWAITING_CHOICE or not 0 <= index < len(job.audio):
        await message.reply_text(f"{job.word} is already {STATE_LABELS[job.state]}.")
        return
    word = reply_words(message)
    if not word:
        await message.reply_text("Send the word as a reply to that message.")
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still fetching. Try again in a moment.")
        return
    log.info("job %s: other Forvo word %r for term %s", job.id, word, index)
    await drop_prompts(bot, pipeline.store, job)
    await run_audio_step(bot, pipeline, job.id, index, lambda j: pipeline.audio_other_word(j, index, word))


async def run_audio_step(bot: Bot, pipeline: Pipeline, job_id: int, index: int, make_step) -> None:
    """Fetch a batch of recordings, send it as an album, save it, and move the
    choice message below it. Nothing is saved if Telegram does not take the album."""
    pipeline.busy.add(job_id)
    try:
        job = pipeline.store.get(job_id)
        if job is None or job.state is not State.AWAITING_CHOICE:
            return
        try:
            step = await make_step(job)
        except Exception as exc:
            log.exception("job %s: fetching recordings failed", job.id)
            await say(bot, pipeline, job, f"⚠️ Fetching the recordings failed: {exc}")
            return
        warnings = "".join(f"\n⚠️ {w}" for w in step.warnings)
        word = step.term["word"]
        if not step.new_ids:
            if not step.new_word:
                text = f"No more recordings of “{word}”."
            elif step.term["error"]:
                text = f"Forvo could not look up “{word}”."
            else:
                text = f"No Forvo recording of “{word}”."
            await say(bot, pipeline, job, text + warnings)
            return
        first = 1 if step.new_word else len(au.shown(job.audio[index])) + 1
        try:
            album_ids = await send_audio_album(bot, pipeline, job, index, step.term, step.new_ids, first)
        except TelegramError as exc:
            log.warning("job %s: could not send the recordings: %s", job.id, exc)
            pipeline.drop_audio(job, step)
            await say(bot, pipeline, job, f"⚠️ Telegram did not take the recordings ({exc}). Try again.")
            return
        pipeline.store.add_messages(job.id, album_ids)
        updated = pipeline.commit_audio(job, step, album_ids)
        if updated is not None:
            await replace_choice(bot, pipeline, updated)
    finally:
        pipeline.busy.discard(job_id)


# --- choosing the meanings (PLAN.md §20.3): AWAITING_CHOICE → AWAITING_CHOICE ---

MEANING_PROMPT_KIND = "meaning_word"
MEANING_PROMPT = "Which word should I look up in the dictionary instead of “{word}”?"
MEANING_PLACEHOLDER = "e.g. to give up"


async def meaning_tap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """(query, pipeline, job) for a 📖 button; the job is None if the tap no longer
    applies, and the tap is then already answered."""
    query = update.callback_query
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(query.data.split(":")[1]))
    if job is None or job.state is not State.AWAITING_CHOICE or not job.meanings:
        await already_handled(query)
        return query, pipeline, None
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return query, pipeline, None
    return query, pipeline, job


async def on_meaning(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """[1]–[n] tick or untick a meaning, 🔄 More meanings, and 🚫 No synonyms."""
    query, pipeline, job = await meaning_tap(update, context)
    if job is None:
        return
    action, _, *rest = query.data.split(":")
    if action == "mean":
        changed = dictionary.tick(job.meanings, int(rest[0]))
    elif action == "mmore":
        changed = dictionary.more(job.meanings)
    else:
        changed = dictionary.toggle_synonyms(job.meanings)
    # None: a button that is out of date (e.g. More meanings tapped twice); redraw the message.
    updated = pipeline.set_meanings(job, changed)
    await best_effort(query.answer(), "answer the tap")
    await refresh_choice(query, pipeline, updated or job)


async def on_meaning_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """📖 Other word…: ask which word to look up; the reply to the prompt is it."""
    query, pipeline, job = await meaning_tap(update, context)
    if job is None:
        return
    await best_effort(query.answer(), "answer the tap")
    prompt = await ask_for_text(
        context.bot, pipeline.store, job, MEANING_PROMPT.format(word=job.meanings["word"]), MEANING_PLACEHOLDER
    )
    if prompt is not None:
        pipeline.store.add_prompt(prompt.message_id, job.id, MEANING_PROMPT_KIND, 0)


async def on_meaning_reply(bot: Bot, pipeline: Pipeline, job: Job, message: Message) -> None:
    if job.state is not State.AWAITING_CHOICE:
        await message.reply_text(f"{job.word} is already {STATE_LABELS[job.state]}.")
        return
    word = reply_words(message)
    if not word:
        await message.reply_text("Send the word as a reply to that message.")
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still fetching. Try again in a moment.")
        return
    log.info("job %s: other dictionary word %r", job.id, word)
    await drop_prompts(bot, pipeline.store, job)
    pipeline.busy.add(job.id)
    try:
        updated, found = await pipeline.meanings_other_word(job, word)
    finally:
        pipeline.busy.discard(job.id)
    if updated is not None:
        await replace_choice(bot, pipeline, updated)
    elif found["error"]:
        await say(bot, pipeline, job, f"⚠️ Could not look up “{found['word']}”: {found['error']}.")
    elif not found["senses"]:
        await say(bot, pipeline, job, f"“{found['word']}” was not found in Wiktionary.")


# --- more translations (PLAN.md §24): AWAITING_CHOICE → AWAITING_CHOICE ---


async def on_more_translations(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🌐 More translations: one per meaning of the word, to tick."""
    query, pipeline, job = await edit_tap(update, context)
    if job is None:
        return
    if (job.translations and not job.translations.get("more")) or not (job.translation or job.translations):  # a second tap
        await best_effort(query.answer(), "answer the tap")
        await refresh_choice(query, pipeline, job)
        return
    await best_effort(query.answer("Looking for more translations…"), "answer the tap")
    pipeline.busy.add(job.id)
    try:
        updated, problem = await pipeline.more_translations(job)
    except Exception as exc:
        log.exception("job %s: more translations failed", job.id)
        updated, problem = None, f"More translations failed: {describe(exc)}"
    finally:
        pipeline.busy.discard(job.id)
    if updated is not None:
        await refresh_choice(query, pipeline, updated)
    if problem:
        await say(context.bot, pipeline, job, f"⚠️ {problem}")


async def on_translation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tick or untick a translation. The pictures stay as they are."""
    query, pipeline, job = await edit_tap(update, context)
    if job is None:
        return
    index = int(query.data.split(":")[2])
    updated = pipeline.tick_translation(job, index)
    if updated is None and job.translations.get("ticked") == [index]:
        await best_effort(query.answer("Tick another one first: the card needs a translation."), "answer the tap")
        return
    await best_effort(query.answer(), "answer the tap")
    await refresh_choice(query, pipeline, updated or job)


# --- another word (PLAN.md §23, §26): AWAITING_CHOICE → RECEIVED, or the same state for the same word ---

EDIT_PROMPT_KIND = "edit_word"
# Tapping text in <code> copies it. A button cannot both copy and tell the bot about the tap.
EDIT_PROMPT = "Reply with the corrected line; it replaces everything. Tap to copy:\n<code>{line}</code>"
EDIT_PROMPT_LONG = "Reply with the corrected line; it replaces everything."
EDIT_PLACEHOLDER = "word: translation: comment"
MAX_EDIT_LINE = 3500  # characters; with the text around it, below Telegram's limit of 4096


async def edit_tap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """(query, pipeline, job) for ✏️, → or 🌐; the job is None if the tap no longer applies,
    and the tap is then already answered."""
    query = update.callback_query
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(query.data.split(":")[1]))
    if job is None or job.state is not State.AWAITING_CHOICE:
        await already_handled(query)
        return query, pipeline, None
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return query, pipeline, None
    return query, pipeline, job


async def on_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✏️ Edit: ask for the right line; the reply to the prompt replaces the whole of it."""
    query, pipeline, job = await edit_tap(update, context)
    if job is None:
        return
    await best_effort(query.answer(), "answer the tap")
    line = edit_line(job.word, job.translation, job.entry.comment)
    text = EDIT_PROMPT.format(line=html.escape(line)) if len(line) <= MAX_EDIT_LINE else EDIT_PROMPT_LONG
    prompt = await ask_for_text(context.bot, pipeline.store, job, text, EDIT_PLACEHOLDER, parse_mode="HTML")
    if prompt is not None:
        pipeline.store.add_prompt(prompt.message_id, job.id, EDIT_PROMPT_KIND, 0)


async def on_base_form(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """→ llevar: the word becomes its base form."""
    query, pipeline, job = await edit_tap(update, context)
    if job is None:
        return
    if not job.base_form:  # an old message: the word was edited since
        await already_handled(query)
        return
    await best_effort(query.answer(f"Fetching {shorten(job.base_form, MAX_QUERY_LENGTH)}…"), "answer the tap")
    # Only the word changes: a translation or comment the user gave stays.
    await change_word(
        context.bot, pipeline, job, entry_text(job.base_form, job.entry.translation, job.entry.comment)
    )


async def on_edit_reply(bot: Bot, pipeline: Pipeline, job: Job, message: Message) -> None:
    if job.state is not State.AWAITING_CHOICE:
        await message.reply_text(f"{job.word} is already {STATE_LABELS[job.state]}.")
        return
    if len(message.text.strip().splitlines()) > 1:
        await message.reply_text("Send just one word as a reply to that message.")
        return
    if job.id in pipeline.busy:
        await message.reply_text("Still fetching. Try again in a moment.")
        return
    try:
        entry = parse_entry(message.text, job.deck.language)
    except ParseError as exc:
        await message.reply_text(str(exc))
        return
    if entry.word == job.word:
        await change_details(bot, pipeline, job, entry)
    elif job.card:
        await message.reply_text(
            f"This updates the card for {card_word(job)}; its word can only be changed in Anki. "
            f"Keep {job.word} at the start, or tap Cancel and send the other word."
        )
    else:
        await change_word(bot, pipeline, job, message.text)


async def change_details(bot: Bot, pipeline: Pipeline, job: Job, entry: Entry) -> None:
    """The same word with another translation or comment: only the pictures are searched
    again, and only if they depend on what changed."""
    await drop_prompts(bot, pipeline.store, job)
    pipeline.busy.add(job.id)
    try:
        updated, query = await pipeline.edit_details(job, entry)
    except TranslationError as exc:
        await say(bot, pipeline, job, f"⚠️ {job.word} was not changed: {exc}")
        return
    finally:
        pipeline.busy.discard(job.id)
    if updated is None:  # cancelled meanwhile
        return
    await replace_choice(bot, pipeline, updated)
    if query:
        await show_new_pictures(bot, pipeline, job.id, query)


async def change_word(bot: Bot, pipeline: Pipeline, job: Job, text: str) -> None:
    """Start the current word again as ``text``: its messages go, and it is fetched and
    checked for duplicates like a new one. It is still the first in its queue."""
    if pipeline.edit_word(job, text) is None:
        return
    pipeline.shown_waiting.pop(job.id, None)
    pipeline.busy.add(job.id)  # the retry loop must not fetch it before its old messages are gone
    try:
        await clear_messages(bot, pipeline, job)
    finally:
        pipeline.busy.discard(job.id)
    await advance(bot, pipeline, job.chat_id, job.thread_id)


async def on_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A label button on a choice message from before milestone 18 (🔊 term, 🖼 Pictures)."""
    await best_effort(update.callback_query.answer(), "answer a label tap")


# --- choice: AWAITING_CHOICE → READY → ADDED ---


async def on_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on [1]–[4], on a picture selected earlier, or on No picture: change the ✓s.
    Nothing is added until ✅ Add (PLAN.md §18.2, §27)."""
    query = update.callback_query
    action, job_id, *rest = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(job_id))
    if job is None or job.state is not State.AWAITING_CHOICE:
        await already_handled(query)
        return
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return
    if action == "unpick":
        pipeline.drop_picture(job, rest[0])  # False on a second tap: show the choice as it is
        await best_effort(query.answer(), "answer the tap")
        await refresh_choice(query, pipeline, pipeline.store.get(job.id))
        return
    # pick:<job>:<batch>:<n>, or pick:<job>:<n> from a picker sent before batches existed.
    number = int(rest[-1]) if action == "pick" else None
    batch = int(rest[0]) if action == "pick" and len(rest) == 2 else 0
    if number is None and not job.picture_choice:
        await best_effort(query.answer(), "answer the tap")  # already selected
        return
    pipeline.busy.add(job.id)  # an Add during the compression waits for it
    try:
        problem = await pipeline.select_picture(job, number, batch)
    finally:
        pipeline.busy.discard(job.id)
    if problem is not None:
        await best_effort(query.answer(problem), "answer the tap")
        return
    await best_effort(query.answer(), "answer the tap")
    await refresh_choice(query, pipeline, pipeline.store.get(job.id))


async def on_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✅ Add: the approval. The word's messages go, and the next word comes."""
    query = update.callback_query
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(query.data.split(":")[1]))
    if job is not None and job.id in pipeline.busy and job.state is State.AWAITING_CHOICE:
        await best_effort(query.answer(BUSY), "answer a tap")
        return
    if job is None or not pipeline.approve(job):
        await already_handled(query)
        return
    # The choice is saved. Telegram refuses to answer a tap that arrives more than
    # ~15 s late (for example after a network drop), but the note must still be added.
    await best_effort(query.answer(), "answer the tap")
    await clear_messages(context.bot, pipeline, job)
    await add_job(context.bot, pipeline, job.id, tell_if_closed=True)
    await after_choice(context.bot, pipeline, job)


async def on_cancel_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✖️ Cancel, next to ✅ Add, and under the Inbox's question."""
    query = update.callback_query
    pipeline: Pipeline = context.bot_data["pipeline"]
    cancelled, job = await pipeline.cancel(int(query.data.split(":")[1]))
    if not cancelled:
        await already_handled(query)
        return
    await best_effort(query.answer(), "answer the tap")
    await clear_messages(context.bot, pipeline, job)
    await show_status(context.bot, pipeline, job, f"🚫 Cancelled: {job.word}")
    await after_choice(context.bot, pipeline, job)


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
    if not await best_effort(query.delete_message(), "delete the duplicate question"):
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")

    job = pipeline.store.get(int(job_id))
    if new_state is State.CANCELLED:
        await clear_messages(context.bot, pipeline, job)
        await show_status(context.bot, pipeline, job, f"🚫 Cancelled: {job.word}")
        await after_choice(context.bot, pipeline, job)
    elif new_state is State.ENRICHED:
        # allow_duplicate is set: it is still the topic's next word, so its picker comes now.
        await advance(context.bot, pipeline, job.chat_id, job.thread_id)
    else:  # READY: the picture was chosen before the duplicate turned up
        await add_job(context.bot, pipeline, job.id, tell_if_closed=True)


async def add_job(bot: Bot, pipeline: Pipeline, job_id: int, *, tell_if_closed: bool) -> bool:
    """Try to add a READY job and reply with the outcome. Returns False if Anki is closed."""
    try:
        job = await pipeline.try_add(job_id)
    except DuplicateFound as exc:
        job = pipeline.store.get(job_id)
        if not await say(
            bot, pipeline, job, format_duplicates(job.word, exc.matches),
            parse_mode="HTML", reply_markup=duplicate_keyboard(job.id, exc.matches),
        ):
            # Ask again on the next retry rather than wait for an answer to nothing.
            pipeline.store.transition(job_id, State.CONFIRM_DUPLICATE_READY, State.READY)
        return True
    except CardChanged:
        job = pipeline.store.get(job_id)
        if not await say(
            bot, pipeline, job, CARD_CHANGED.format(word=job.word),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Load it again", callback_data=f"dup_upd:{job.id}:{job.card['note_id']}"),
                InlineKeyboardButton("Cancel", callback_data=f"dup_no:{job.id}"),
            ]]),
        ):
            pipeline.store.transition(job_id, State.CONFIRM_DUPLICATE_READY, State.READY)
        return True
    except AnkiUnavailable:
        job = pipeline.store.get(job_id)
        if tell_if_closed and job.status_message_id is None:
            await show_status(bot, pipeline, job, format_waiting(job))
        return False
    except AnkiError as exc:  # the job is FAILED; AddFailed included
        log.warning("job %s: not added: %s", job_id, exc)
        job = pipeline.store.get(job_id)
        await clear_messages(bot, pipeline, job)
        await show_status(bot, pipeline, job, f"⚠️ {job.word}: the {'card was not updated' if job.card else 'note was not added'}: {exc}")
        return True
    if job is not None:
        undo = {"reply_markup": undo_keyboard(job.id)} if job.card.get("written") else {}
        await show_status(bot, pipeline, job, format_summary(job), **undo)
    return True


# --- updating a card (PLAN.md §28) ---

CARD_CHANGED = "⚠️ The card for {word} was changed in Anki after you chose, so I have not saved over it."


def undo_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"undo:{job_id}")]])


async def on_update_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✏️ Update card, under the duplicate question: load the card and show its choice."""
    query = update.callback_query
    _, job_id, note_id = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    job = pipeline.store.get(int(job_id))
    if job is None or job.state not in (State.CONFIRM_DUPLICATE, State.CONFIRM_DUPLICATE_READY):
        await already_handled(query)
        return
    if job.id in pipeline.busy:
        await best_effort(query.answer(BUSY), "answer a tap")
        return
    await best_effort(query.answer("Loading the card…"), "answer the tap")
    pipeline.busy.add(job.id)
    problem = None
    try:
        loaded = await pipeline.load_card(job, int(note_id))
    except AnkiUnavailable:
        problem = "Open Anki first, then tap Update again."
    except AnkiError as exc:
        problem = f"I could not load the card: {exc}."
    except Exception as exc:
        log.exception("job %s: could not load note %s", job.id, note_id)
        problem = f"I could not load the card: {describe(exc)}."
    finally:
        pipeline.busy.discard(job.id)
    if problem:
        await say(context.bot, pipeline, job, f"⚠️ {problem}")
        return
    if loaded is None:  # answered or cancelled meanwhile
        pipeline.remove_media_if_done(job.id)
        return
    await clear_messages(context.bot, pipeline, loaded)  # the question, and any "Open Anki first"
    await advance(context.bot, pipeline, job.chat_id, job.thread_id)


async def on_card_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on a picture or recording the card already has: keep it or take it off."""
    query, pipeline, job = await edit_tap(update, context)
    if job is None:
        return
    action, _, number = query.data.split(":")
    toggle = pipeline.toggle_card_picture if action == "cardpic" else pipeline.toggle_card_sound
    problem = toggle(job, int(number))
    await best_effort(query.answer(problem), "answer the tap")
    if problem is None:
        await refresh_choice(query, pipeline, pipeline.store.get(job.id))


async def on_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """↩️ Undo, under ✅ Updated."""
    query = update.callback_query
    pipeline: Pipeline = context.bot_data["pipeline"]
    job_id = int(query.data.split(":")[1])
    problem = await pipeline.undo_update(job_id)
    if problem:
        await best_effort(query.answer(problem, show_alert=True), "answer the tap")
        return
    await best_effort(query.answer("Undone"), "answer the tap")
    word = card_word(pipeline.store.get(job_id))
    await best_effort(query.edit_message_text(f"↩️ Undone: {word} is as it was before"), "show the undo")


async def retry_ready(context: ContextTypes.DEFAULT_TYPE) -> tuple[int, bool]:
    """Every 60 s, and on /retry: delete prompts left by finished jobs, resend pickers
    that Telegram did not take, then add the READY jobs, stopping once Anki proves closed.

    Returns (READY jobs tried, whether Anki was reachable).
    """
    pipeline: Pipeline = context.bot_data["pipeline"]
    for job in pipeline.store.jobs_with_stale_prompts():
        await drop_prompts(context.bot, pipeline.store, job)
    # Only those whose question was never sent.
    await ask_decks(context.bot, pipeline, pipeline.store.list([State.AWAITING_DECK]))
    for chat_id, thread_id in pipeline.store.topics_with(QUEUED):
        try:
            await advance(context.bot, pipeline, chat_id, thread_id)
        except Exception:  # one broken topic must not stop the notes waiting for Anki
            log.exception("topic %s/%s: could not move the queue on", chat_id, thread_id)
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


def format_queue(jobs: list[Job], inbox: int | None = None) -> str:
    """Jobs by topic: the current word, the words waiting their turn in order
    (numbered), then the rest (waiting for Anki, failed). PLAN.md §17.4.
    ``inbox`` is the Inbox's thread."""
    if not jobs:
        return "Nothing in the queue."
    lines = ["<b>Queue</b>"]
    topics: dict[tuple[int, int | None], list[Job]] = {}
    for job in jobs:
        topics.setdefault((job.chat_id, job.thread_id), []).append(job)
    rank = {**dict.fromkeys(CURRENT, 0), **dict.fromkeys(QUEUED, 1)}
    for topic_jobs in topics.values():
        if len(topics) > 1:
            first = topic_jobs[0]
            in_inbox = first.deck is None or (inbox is not None and first.thread_id == inbox)
            lines.append(f"\n<b>{html.escape(INBOX_NAME if in_inbox else topic_name(first.deck))}</b>")
        ordered = sorted(topic_jobs, key=lambda j: (rank.get(j.state, 2), j.id))
        place_in_line = 0
        for job in ordered:
            line = f"#{job.id} {html.escape(job.word)} — {STATE_LABELS[job.state]}"
            if job.state in QUEUED:
                place_in_line += 1
                line = f"{place_in_line}. {line}"
            if job.state is State.FAILED and job.error:
                line += f": {html.escape(job.error)}"
            lines.append(line)
    lines.append("\n/cancel &lt;id&gt; removes one.")
    return "\n".join(lines)


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """In a deck's topic, that topic's jobs; anywhere else, all of them."""
    message = update.effective_message
    store = context.bot_data["pipeline"].store
    jobs = store.list([*UNFINISHED, State.FAILED])
    if store.deck_by_thread(message.message_thread_id) is not None:
        jobs = [job for job in jobs if job.thread_id == message.message_thread_id]
    await message.reply_text(format_queue(jobs, inbox_thread(store)), parse_mode="HTML")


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
        await clear_messages(context.bot, pipeline, job)
        if job.status_message_id is not None:  # the "⏳ waiting for Anki" line
            await show_status(context.bot, pipeline, job, f"🚫 Cancelled: {job.word}")
        await after_choice(context.bot, pipeline, job)
        text = f"🚫 Cancelled #{job_id}: {job.word}"
    else:
        text = f"Job #{job_id} ({job.word}) is already {STATE_LABELS[job.state]}."
    await message.reply_text(text)


SPEAKER_SCORES = {"p": 24, "b": -24, "r": 0}  # ⭐ Promote, ⛔ Block, ↺ Reset
SPEAKER_DONE = {"p": "promoted to ⭐⭐", "b": "blocked", "r": "reset to 0"}


async def cmd_speakers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pipeline: Pipeline = context.bot_data["pipeline"]
    text, markup = speakers_view(pipeline.store.speakers())
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def on_speaker_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """⭐ / ⛔ / ↺ in /speakers. The picks and passes counts are kept."""
    query = update.callback_query
    _, action, speaker_id = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    before = pipeline.store.speaker(int(speaker_id))
    if before is None:
        await best_effort(query.answer("That speaker is gone."), "answer a tap")
        return
    after = pipeline.store.set_speaker_score(before["id"], SPEAKER_SCORES[action])
    log.info(
        "speaker %s (%s): score %+d → %+d by hand",
        after["username"], after["language"], before["score"], after["score"],
    )
    await best_effort(query.answer(f"{after['username']} {SPEAKER_DONE[action]}"), "answer the tap")
    text, markup = speakers_view(pipeline.store.speakers())
    await best_effort(query.edit_message_text(text, parse_mode="HTML", reply_markup=markup), "update /speakers")


# --- startup and shutdown ---


async def resume(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs once at startup: pick up jobs that a stop interrupted.

    READY jobs are left to the retry job.
    """
    app = context.application
    pipeline: Pipeline = app.bot_data["pipeline"]
    for chat_id, thread_id in pipeline.store.topics_with(QUEUED):
        log.info("topic %s/%s: resuming its queue", chat_id, thread_id)
        try:
            await advance(app.bot, pipeline, chat_id, thread_id)
        except Exception:
            log.exception("topic %s/%s: could not resume", chat_id, thread_id)
    waiting = pipeline.store.list(
        [State.AWAITING_DECK, State.CONFIRM_DUPLICATE, State.AWAITING_CHOICE, State.READY, State.CONFIRM_DUPLICATE_READY]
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
    if shutil.which(media.FFMPEG) is None:
        log.warning("ffmpeg is not installed; the user's own GIFs and videos cannot be used")

    store: JobStore = app.bot_data["pipeline"].store
    decks = store.decks()
    if not decks:
        log.warning("no deck is set up; run /setup in Telegram")
    async with AnkiClient(settings.anki_connect_url) as anki:
        try:
            for deck in decks:
                problems = await check_deck(anki, deck.config)
                for problem in problems:
                    log.error("Anki setup: %s", problem)
                if problems:
                    text = f"⚠️ {topic_name(deck.config)} has a problem: {'; '.join(problems)}. Check it with /setup."
                    await best_effort(
                        app.bot.send_message(settings.allowed_user_id, text, message_thread_id=inbox_thread(store)),
                        "report a deck problem",
                    )
                else:
                    log.info("Anki setup OK: deck %r, note type %r", deck.config.deck, deck.config.note_type)
        except AnkiUnavailable:
            log.warning("Anki is not reachable at %s; notes will wait in the queue", settings.anki_connect_url)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Network drops are routine (polling retries by itself): one line. Anything else: traceback."""
    error = context.error
    # BadRequest subclasses NetworkError but is a real mistake, so it keeps its traceback.
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        log.warning("Telegram network problem: %s", error)
    else:
        log.error("unhandled error", exc_info=error)


async def post_shutdown(app: Application) -> None:
    # Stop the background fetches before their HTTP client closes; otherwise each would
    # fail its word. Cancelled, the words stay RECEIVED and resume() fetches them again.
    tasks = list(app.bot_data["pipeline"].tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await app.bot_data["http"].aclose()
    app.bot_data["pipeline"].store.close()


def build_application(settings: Settings) -> Application:
    token = settings.require("telegram_bot_token")
    settings.require("allowed_user_id")
    translator = DeepLTranslator(settings.require("deepl_api_key"))

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    store = JobStore(settings.db_path)
    store.seed_deck(DeckConfig.from_settings(settings))
    http = net.new_client()

    app = ApplicationBuilder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data["settings"] = settings
    app.bot_data["http"] = http
    app.bot_data["pipeline"] = Pipeline(settings, store, translator, http)

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("setup", cmd_setup))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("speakers", cmd_speakers))
    app.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    files = (
        filters.ANIMATION | filters.PHOTO | filters.VIDEO | filters.VIDEO_NOTE
        | filters.Document.ALL | filters.Sticker.ALL
    )
    # New messages only: editing an old caption must not send its picture again.
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & files, on_file))
    app.add_handler(CallbackQueryHandler(on_select, pattern=r"^(pick|skip|unpick):\d+"))
    app.add_handler(CallbackQueryHandler(on_add, pattern=r"^add:\d+$"))
    app.add_handler(CallbackQueryHandler(on_deck, pattern=r"^deck:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_cancel_choice, pattern=r"^no:\d+$"))
    app.add_handler(CallbackQueryHandler(on_more, pattern=r"^more:\d+$"))
    app.add_handler(CallbackQueryHandler(on_search, pattern=r"^search:\d+$"))
    app.add_handler(CallbackQueryHandler(on_own, pattern=r"^own:\d+$"))
    app.add_handler(CallbackQueryHandler(on_track, pattern=r"^aud:\d+:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_more_audio, pattern=r"^a(more|hidden):\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_no_audio, pattern=r"^anone:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_other_word, pattern=r"^aword:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_meaning, pattern=r"^(mean:\d+:\d+|mmore:\d+|msyn:\d+)$"))
    app.add_handler(CallbackQueryHandler(on_meaning_word, pattern=r"^mword:\d+$"))
    app.add_handler(CallbackQueryHandler(on_more_translations, pattern=r"^trmore:\d+$"))
    app.add_handler(CallbackQueryHandler(on_translation, pattern=r"^tr:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_edit, pattern=r"^edit:\d+$"))
    app.add_handler(CallbackQueryHandler(on_base_form, pattern=r"^base:\d+$"))
    app.add_handler(CallbackQueryHandler(on_speaker_button, pattern=r"^spk:[pbr]:\d+$"))
    app.add_handler(CallbackQueryHandler(on_setup, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(on_update_card, pattern=r"^dup_upd:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_card_media, pattern=r"^card(pic|snd):\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_undo, pattern=r"^undo:\d+$"))
    app.add_handler(CallbackQueryHandler(on_noop, pattern=r"^noop$"))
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
