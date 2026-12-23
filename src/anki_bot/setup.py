"""/setup: choose the decks to manage, in one message edited step by step (PLAN.md §16.4).

The choices live in a Session in memory until Save, so nothing changes before that;
a restart drops an unfinished setup. Buttons hold indexes into the session's lists,
because Telegram allows only 64 bytes of data per button.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass, field

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from .anki import AnkiClient, AnkiError, AnkiUnavailable
from .decks import ROLES, DeckConfig, roles_for
from .languages import LANGUAGES, TARGETS
from .pipeline import Pipeline, search_text
from .store import UNFINISHED, Deck, JobStore, State
from .topics import (
    TopicsUnavailable,
    best_effort,
    ensure_inbox,
    ensure_topics,
    flag,
    inbox_thread,
    is_missing_topic,
    topic_link,
    topic_name,
)

log = logging.getLogger(__name__)
Button = InlineKeyboardButton

SESSION_KEY = "setup"
MAX_CHOICES = 80
SAMPLE_NOTES = 40  # existing notes looked at to suggest field roles
ROLE_LABELS = {
    "word": "Word", "translation": "Translation", "audio": "Audio", "picture": "Picture", "comment": "Comment",
    "definition": "Definition", "synonyms": "Synonyms",
}
ROLE_ROWS = (("word", "translation", "audio"), ("picture", "comment"), ("definition", "synonyms"))  # per field
MAX_BUTTONS = 100  # Telegram's limit per message
BEST_RATED = "Best rated"

_ROLE_NAMES = {
    "word": re.compile(r"word|front|expression|term|palabra|palavra", re.I),
    "translation": re.compile(r"translation|meaning|english|traducci|tradu[cç]", re.I),
    "audio": re.compile(r"audio|sound|pronunciation", re.I),
    "picture": re.compile(r"picture|image|photo", re.I),
    "comment": re.compile(r"comment|note|extra|info|hint|personal", re.I),
    "definition": re.compile(r"definition", re.I),
    "synonyms": re.compile(r"synonym", re.I),
}
_ONLY_SOUND = re.compile(r"\s*(?:\[sound:[^\]]*\]\s*)+")
_ONLY_IMAGE = re.compile(r"\s*(?:<[^>]*>\s*)*<img\b[^>]*>\s*(?:<[^>]*>\s*)*", re.I)


@dataclass
class Session:
    """One open /setup message."""

    chat_id: int
    message_id: int = 0
    step: str = "menu"
    deck_id: int | None = None  # the deck being edited or removed; None = a new one
    deck: str = ""
    decks: list[str] = field(default_factory=list)  # Anki decks to choose from
    note_types: list[tuple[str, int]] = field(default_factory=list)  # (name, notes in the deck)
    note_type: str = ""
    language: str = ""
    field_names: list[str] = field(default_factory=list)  # in the note type's order
    fields: dict[str, list[str]] = field(default_factory=dict)
    translate_to: str = ""
    country: str | None = None
    country_chosen: bool = False

    def has(self, role: str) -> bool:
        return any(role in roles for roles in self.fields.values())

    def steps(self) -> list[str]:
        """The steps these choices need, in order."""
        steps = [] if self.deck_id is not None else ["deck"]
        steps += ["type", "language", "fields"]
        if self.has("translation"):
            steps.append("target")
        if self.has("audio"):
            steps.append("country")
        return [*steps, "summary"]

    def allowed_fields(self) -> dict[str, list[str]]:
        """The fields with the roles the language allows. ``fields`` itself keeps the
        others, so changing the language and back loses nothing."""
        allowed = roles_for(self.language)
        fields = {name: [r for r in self.fields.get(name, []) if r in allowed] for name in self.field_names}
        return {name: roles for name, roles in fields.items() if roles}

    def config(self, other_word_fields: tuple[str, ...] = ()) -> DeckConfig:
        return DeckConfig(
            deck=self.deck,
            note_type=self.note_type,
            language=self.language,
            fields=self.allowed_fields(),
            translate_to=self.translate_to or "EN-US",
            forvo_country=self.country if self.has("audio") else None,
            other_word_fields=other_word_fields,
        )


# --- choices ---


def targets_for(language: str) -> list[tuple[str, str]]:
    return [(code, name) for code, name in TARGETS if code[:2].lower() != language]


def suggest_roles(names: list[str], samples: list[dict[str, str]]) -> dict[str, list[str]]:
    """Likely roles, at most one field each: by what existing notes hold, then by name."""
    roles: dict[str, list[str]] = {name: [] for name in names}

    def holds(name: str, pattern: re.Pattern) -> bool:
        values = [v for v in (s.get(name, "") for s in samples) if v.strip()]
        return bool(values) and sum(bool(pattern.fullmatch(v)) for v in values) * 2 > len(values)

    for role, pattern in (("audio", _ONLY_SOUND), ("picture", _ONLY_IMAGE)):
        match = next((n for n in names if holds(n, pattern)), None)
        if match:
            roles[match].append(role)
    for role in ROLES:
        if any(role in r for r in roles.values()):
            continue
        match = next((n for n in names if _ROLE_NAMES[role].search(n) and not roles[n]), None)
        if match is None and role == "word":
            match = next((n for n in names if not roles[n]), names[0])
        if match:
            roles[match].append(role)
    return roles


def toggle_role(session: Session, name: str, role: str) -> None:
    """The word goes in exactly one field, so ticking it moves it."""
    roles = set(session.fields.get(name, []))
    if role == "word":
        for other in session.fields.values():
            if "word" in other:
                other.remove("word")
        roles.add("word")
    else:
        roles ^= {role}
    session.fields[name] = [r for r in ROLES if r in roles]


def fields_problem(session: Session) -> str | None:
    if not session.has("word"):
        return "Choose the field for the word."
    first = session.field_names[0]
    if not {"word", "translation"} & set(session.fields.get(first, [])):
        return f"Anki needs the first field filled: give {first} the word or the translation."
    return None


# --- what the message shows ---


def describe_config(config: DeckConfig) -> str:
    lines = [
        f"<b>Deck:</b> {html.escape(config.deck)}",
        f"<b>Note type:</b> {html.escape(config.note_type)}",
        f"<b>Language:</b> {config.lang.flag} {config.lang.name}",
    ]
    for name, roles in config.fields.items():
        lines.append(f"• {html.escape(name)} ← {' + '.join(ROLE_LABELS[r].lower() for r in roles)}")
    if config.has("translation"):
        lines.append(f"<b>Translate to:</b> {dict(TARGETS).get(config.translate_to, config.translate_to)}")
    if config.has("audio"):
        lines.append(f"<b>Speakers:</b> {html.escape(config.forvo_country or BEST_RATED)}")
    return "\n".join(lines)


def _tick(label: str, on: bool) -> str:
    return f"✓ {label}" if on else label


def menu_view(decks: list[Deck]) -> tuple[str, InlineKeyboardMarkup]:
    rows = [
        [
            Button(f"✏️ {topic_name(d.config)}", callback_data=f"set:edit:{d.id}"),
            Button("🗑 Remove", callback_data=f"set:remove:{d.id}"),
        ]
        for d in decks
    ]
    rows.append([Button("➕ Add a deck", callback_data="set:add")])
    rows.append([Button("Close", callback_data="set:close")])
    text = "<b>Decks</b>\n" + (
        "Tap a deck to change its settings." if decks else "No decks yet. Add the first one."
    )
    return text, InlineKeyboardMarkup(rows)


def step_view(s: Session) -> tuple[str, InlineKeyboardMarkup]:
    """The text and buttons of the current step."""

    def choices(labels: list[str]) -> list[list[Button]]:
        return [
            [Button(label, callback_data=f"set:pick:{s.step}:{i}")]
            for i, label in enumerate(labels[:MAX_CHOICES])
        ]

    title = f"<b>{html.escape(s.deck)}</b>\n" if s.deck else ""
    if s.step == "deck":
        text, rows = "Which Anki deck?", choices(s.decks)
    elif s.step == "type":
        text = "Which note type should new notes get?"
        rows = choices([
            _tick(f"{name} ({count} in this deck)" if count else name, name == s.note_type)
            for name, count in s.note_types
        ])
    elif s.step == "language":
        text = "What language are this deck's words in?"
        rows = choices([_tick(f"{v.flag} {v.name}", v.code == s.language) for v in LANGUAGES.values()])
    elif s.step == "fields":
        text = (
            f"What goes in each field of {html.escape(s.note_type)}? "
            "Tap to switch on or off. A field with nothing is left alone."
        )
        rows = []
        allowed = roles_for(s.language)
        fields_shown = (MAX_BUTTONS - 3) // (1 + len(allowed))  # a label and its roles each; Next, Back, Cancel
        for i, name in enumerate(s.field_names[:fields_shown]):
            roles = s.fields.get(name, [])
            rows.append([Button(f"▾ {name}"[:60], callback_data="noop")])
            for row in ROLE_ROWS:
                if not set(row) <= set(allowed):
                    continue
                rows.append([
                    Button(_tick(ROLE_LABELS[r], r in roles), callback_data=f"set:role:{i}:{r}") for r in row
                ])
        rows.append([Button("Next →", callback_data="set:next")])
    elif s.step == "target":
        text = "Translate the words into:"
        rows = choices([_tick(name, code == s.translate_to) for code, name in targets_for(s.language)])
    elif s.step == "country":
        text = "Which speakers should come first?"
        rows = choices([
            _tick(name, s.country_chosen and s.country == country) for name, country in countries_for(s.language)
        ])
    else:
        title, text = "", describe_config(s.config()) + "\n\nSave this?"
        rows = [[Button("✅ Save", callback_data="set:save")]]
    rows.append([
        Button("← Back", callback_data="set:back"),
        Button("Cancel", callback_data="set:close"),
    ])
    return title + text, InlineKeyboardMarkup(rows)


def countries_for(language: str) -> list[tuple[str, str | None]]:
    return [(BEST_RATED, None), *((c, c) for c in LANGUAGES[language].countries)]


# --- Anki ---


async def load_note_types(anki: AnkiClient, deck: str) -> list[tuple[str, int]]:
    """Every note type with its number of notes in the deck, the used ones first."""
    names = await anki.model_names()
    query = f'deck:"{search_text(deck)}" note:"{{}}"'
    found = await asyncio.gather(*(anki.find_notes(query.format(search_text(n))) for n in names))
    counted = [(name, len(ids)) for name, ids in zip(names, found, strict=True)]
    return sorted(counted, key=lambda item: (-item[1], item[0].casefold()))


async def load_fields(anki: AnkiClient, deck: str, note_type: str) -> tuple[list[str], dict[str, list[str]]]:
    """(field names, suggested roles)."""
    names = await anki.model_field_names(note_type)
    ids = await anki.find_notes(f'deck:"{search_text(deck)}" note:"{search_text(note_type)}"')
    infos = await anki.notes_info(sorted(ids)[-SAMPLE_NOTES:]) if ids else []
    samples = [{n: v["value"] for n, v in info["fields"].items()} for info in infos]
    return names, suggest_roles(names, samples)


async def other_word_fields(anki: AnkiClient, s: Session) -> tuple[str, ...]:
    """The first field of the deck's other note types: words there count as duplicates too."""
    used = [name for name, count in s.note_types if count and name != s.note_type]
    names = [(await anki.model_field_names(n))[0] for n in used]
    return tuple(dict.fromkeys(names))


# --- handlers ---


async def cmd_setup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The list of decks; in a deck's topic, that deck's settings directly."""
    message = update.effective_message
    pipeline: Pipeline = context.bot_data["pipeline"]
    session = Session(chat_id=message.chat_id)
    deck = pipeline.store.deck_by_thread(message.message_thread_id)
    if deck is not None:
        try:
            await start_edit(session, pipeline, deck)
        except AnkiError as exc:
            await message.reply_text(anki_problem(exc))
            return
        text, markup = step_view(session)
    else:
        text, markup = menu_view(pipeline.store.decks())
    old: Session | None = context.bot_data.get(SESSION_KEY)
    sent = await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
    session.message_id = sent.message_id
    context.bot_data[SESSION_KEY] = session
    if old is not None:
        await best_effort(
            context.bot.edit_message_reply_markup(old.chat_id, old.message_id, reply_markup=None),
            "close the earlier setup",
        )


def anki_problem(exc: AnkiError) -> str:
    if isinstance(exc, AnkiUnavailable):
        return "Anki isn't open. Open it and try again."
    return f"Anki reported a problem: {exc}"[:190]  # an alert holds 200 characters


async def start_edit(s: Session, pipeline: Pipeline, deck: Deck) -> None:
    c = deck.config
    async with AnkiClient(pipeline.settings.anki_connect_url) as anki:
        note_types = await load_note_types(anki, c.deck)
        # Gone if the note type was renamed or deleted: then nothing is preselected.
        known = any(name == c.note_type for name, _ in note_types)
        names = await anki.model_field_names(c.note_type) if known else []
    s.deck_id, s.deck, s.note_types = deck.id, c.deck, note_types
    s.note_type, s.language = c.note_type if known else "", c.language
    s.field_names = names
    s.fields = {name: list(c.fields.get(name, [])) for name in names}
    s.translate_to, s.country, s.country_chosen = c.translate_to, c.forvo_country, True
    s.step = "type"


async def on_setup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every button of the /setup message."""
    query = update.callback_query
    _, action, *args = query.data.split(":")
    pipeline: Pipeline = context.bot_data["pipeline"]
    s: Session | None = context.bot_data.get(SESSION_KEY)
    if s is None or query.message is None or s.message_id != query.message.message_id:
        await best_effort(query.answer("This setup is no longer open. Run /setup again.", show_alert=True), "answer")
        await best_effort(query.edit_message_reply_markup(None), "remove the buttons")
        return
    if action == "close":
        context.bot_data.pop(SESSION_KEY)
        await best_effort(query.answer(), "answer the tap")
        await best_effort(query.edit_message_text("Setup closed. Nothing was changed."), "close the setup")
        return
    if action in ("save", "remove_yes"):
        await best_effort(query.answer("Working…"), "answer the tap")
        done = save if action == "save" else remove
        await finish(context, query, s, done)
        return
    try:
        problem = await advance(s, pipeline, action, args)
    except AnkiError as exc:
        problem = anki_problem(exc)
    await best_effort(query.answer(problem, show_alert=bool(problem)), "answer the tap")
    if problem:
        return
    if s.step == "menu":
        text, markup = menu_view(pipeline.store.decks())
    elif s.step == "remove":
        text, markup = remove_view(pipeline.store, s)
    else:
        text, markup = step_view(s)
    await best_effort(query.edit_message_text(text, parse_mode="HTML", reply_markup=markup), "show the next step")


async def advance(s: Session, pipeline: Pipeline, action: str, args: list[str]) -> str | None:
    """Apply one tap to the session. Returns a problem to show the user, if any."""
    store = pipeline.store
    url = pipeline.settings.anki_connect_url
    if action == "add" and s.step == "menu":
        managed = {d.config.deck for d in store.decks()}
        async with AnkiClient(url) as anki:
            names = [n for n in await anki.deck_names() if n not in managed]
        if not names:
            return "Every deck in Anki is already set up."
        s.decks, s.step = names, "deck"
    elif action in ("edit", "remove") and s.step == "menu":
        deck = store.deck(int(args[0]))
        if deck is None:
            return "That deck is no longer set up. Run /setup again."
        if action == "edit":
            await start_edit(s, pipeline, deck)
        else:
            s.deck_id, s.deck, s.step = deck.id, deck.config.deck, "remove"
    elif action == "back":
        steps = s.steps()
        if s.step not in steps or s.step == steps[0]:
            chat_id, message_id = s.chat_id, s.message_id
            s.__init__(chat_id=chat_id, message_id=message_id)  # back to the menu, choices dropped
        else:
            s.step = steps[steps.index(s.step) - 1]
    elif action == "role" and s.step == "fields":
        toggle_role(s, s.field_names[int(args[0])], args[1])
    elif action == "next" and s.step == "fields":
        problem = fields_problem(s)
        if problem:
            return problem
        _next(s)
    elif action == "pick" and args[0] == s.step:  # not a second tap on the step before
        async with AnkiClient(url) as anki:
            await _pick(s, anki, int(args[1]))
        _next(s)
    return None


def _next(s: Session) -> None:
    steps = s.steps()
    s.step = steps[steps.index(s.step) + 1]


async def _pick(s: Session, anki: AnkiClient, index: int) -> None:
    if s.step == "deck":
        deck = s.decks[index]
        s.note_types = await load_note_types(anki, deck)
        if deck != s.deck:
            s.note_type = ""
        s.deck = deck
    elif s.step == "type":
        chosen = s.note_types[index][0]
        if chosen != s.note_type:
            s.field_names, s.fields = await load_fields(anki, s.deck, chosen)
            s.note_type = chosen
    elif s.step == "language":
        chosen = list(LANGUAGES)[index]
        if chosen != s.language:
            s.country, s.country_chosen = None, False
            if s.translate_to[:2].lower() == chosen:
                s.translate_to = ""
        s.language = chosen
    elif s.step == "target":
        s.translate_to = targets_for(s.language)[index][0]
    elif s.step == "country":
        s.country, s.country_chosen = countries_for(s.language)[index][1], True


async def finish(context: ContextTypes.DEFAULT_TYPE, query, s: Session, work) -> None:
    """Run Save or Remove and show the outcome. On a problem the setup stays open."""
    pipeline: Pipeline = context.bot_data["pipeline"]
    try:
        text = await work(context.bot, pipeline, s)
    except (AnkiError, TopicsUnavailable, TelegramError) as exc:
        log.warning("setup of %r not finished: %s", s.deck, exc)
        reason = anki_problem(exc) if isinstance(exc, AnkiError) else str(exc)
        text, markup = step_view(s) if work is save else remove_view(pipeline.store, s)
        await best_effort(
            query.edit_message_text(f"{text}\n\n⚠️ {html.escape(reason)}", parse_mode="HTML", reply_markup=markup),
            "show the problem",
        )
        return
    context.bot_data.pop(SESSION_KEY, None)
    if not await best_effort(query.edit_message_text(text, parse_mode="HTML"), "show the result"):
        # The message was in the topic that has just been deleted.
        await best_effort(
            context.bot.send_message(
                s.chat_id, text, parse_mode="HTML", message_thread_id=inbox_thread(pipeline.store)
            ),
            "show the result in the Inbox",
        )


# --- Save ---


async def save(bot: Bot, pipeline: Pipeline, s: Session) -> str:
    """Create or rename the topic, store the settings and pin their summary.

    Raises before anything is stored if Anki or Telegram fails.
    """
    store = pipeline.store
    async with AnkiClient(pipeline.settings.anki_connect_url) as anki:
        config = s.config(await other_word_fields(anki, s))
    await ensure_topics(bot)
    await ensure_inbox(bot, store, s.chat_id)

    old = store.deck(s.deck_id) if s.deck_id is not None else None
    thread = old.thread_id if old else None
    if thread is not None and topic_name(old.config) != topic_name(config):
        try:
            await bot.edit_forum_topic(s.chat_id, thread, name=topic_name(config))
        except BadRequest as exc:
            if is_missing_topic(exc):
                thread = None
            else:
                log.warning("could not rename topic %s: %s", thread, exc)
    new_topic = thread is None
    if new_topic:
        thread = (await bot.create_forum_topic(s.chat_id, topic_name(config))).message_thread_id
    if old:
        store.update_deck(old.id, config, thread)
        deck_id = old.id
    else:
        deck_id = store.add_deck(config, thread)
    log.info("deck %r saved with topic %s", config.deck, thread)
    await show_summary(bot, store, s.chat_id, store.deck(deck_id), fresh=new_topic)
    username = (await bot.get_me()).username
    return (
        f"✅ Saved <b>{html.escape(topic_name(config))}</b>.\n"
        f"Send its words in its topic: {topic_link(username, thread)}"
    )


async def show_summary(bot: Bot, store: JobStore, chat_id: int, deck: Deck, *, fresh: bool) -> None:
    """Bring the topic's pinned summary up to date, or send and pin a new one."""
    text = describe_config(deck.config) + "\n\nSend words for this deck here. /setup changes these settings."
    if not fresh and deck.summary_message_id is not None:
        try:
            await bot.edit_message_text(text, chat_id, deck.summary_message_id, parse_mode="HTML")
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            log.info("summary of %r could not be edited (%s); sending a new one", deck.config.deck, exc)
        except TelegramError as exc:
            log.warning("could not update the summary of %r: %s", deck.config.deck, exc)
            return
    try:
        message = await bot.send_message(chat_id, text, parse_mode="HTML", message_thread_id=deck.thread_id)
    except TelegramError as exc:
        log.warning("could not send the summary of %r: %s", deck.config.deck, exc)
        return
    store.set_deck_summary(deck.id, message.message_id)
    await best_effort(
        bot.pin_chat_message(chat_id, message.message_id, disable_notification=True), "pin the summary"
    )


# --- Remove ---

# Words whose picture (or Add) was already tapped are still added to Anki.
_WAITING = [state for state in UNFINISHED if state is not State.READY]


def remove_view(store: JobStore, s: Session) -> tuple[str, InlineKeyboardMarkup]:
    waiting = sum(job.deck_id == s.deck_id for job in store.list(_WAITING))
    text = (
        f"Remove <b>{html.escape(s.deck)}</b> from the bot?\n"
        "Its topic and every message in it will be deleted. Your Anki deck and its notes stay as they are."
    )
    if waiting:
        text += f"\n⚠️ {waiting} unfinished word{'s' if waiting > 1 else ''} will be cancelled."
    return text, InlineKeyboardMarkup([
        [Button("🗑 Remove and delete the topic", callback_data="set:remove_yes")],
        [Button("← Back", callback_data="set:back")],
    ])


async def remove(bot: Bot, pipeline: Pipeline, s: Session) -> str:
    store = pipeline.store
    deck = store.deck(s.deck_id)
    if deck is not None:
        if deck.thread_id is not None:
            try:
                await bot.delete_forum_topic(s.chat_id, deck.thread_id)
            except BadRequest as exc:
                if not is_missing_topic(exc):
                    raise
        for job in store.list(_WAITING):
            if job.deck_id == deck.id:
                await pipeline.cancel(job.id)
        # Their outcome is reported in the Inbox, now that the topic is gone.
        store.move_jobs(deck.id, deck.thread_id, inbox_thread(store))
        store.remove_deck(deck.id)
        log.info("deck %r removed", deck.config.deck)
    return f"🗑 Removed <b>{html.escape(s.deck)}</b>. Its notes are still in Anki."
