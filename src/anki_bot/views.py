"""How jobs look in Telegram: the choice message, audio captions and /speakers.

Pure functions: text and keyboards from a job, no sending. The choice message
holds every button for one entry: a 🔊 block per term, the 📖 meanings, the pictures, the
translations, then ✏️ Edit and ✅ Add / ✖️ Cancel (PLAN.md §13–14, §18, §20, §23–24). It is rebuilt from the job after every change.
"""

from __future__ import annotations

import html
import sqlite3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from . import audio as au
from . import dictionary
from .languages import LANGUAGES
from .parser import Entry
from .pipeline import card_word, picture_token, pictures_exhausted
from .store import Deck, Job
from .topics import topic_name

Button = InlineKeyboardButton
MAX_NAME = 14  # characters of a username on a track button
SPEAKERS_SHOWN = 10  # at each end of /speakers
TIER_TITLES = {2: "⭐⭐ Top", 1: "⭐ Liked", 0: "Neutral", -1: "▾ Disliked", -2: "⛔ Hidden"}


def format_entry(entry: Entry, translation: str | None, source: str | None) -> str:
    """The word in bold, → its translation and where that came from; then a lookup
    line for each term whose article is left out of the lookups."""
    lines = [f"<b>{html.escape(entry.word)}</b>"]
    if translation:
        lines[0] += f" → {html.escape(translation)} <i>({source})</i>"
    for term in entry.terms:
        if term.lookup != term.original:
            lines.append(f"• {html.escape(term.original)} → lookup <i>{html.escape(term.lookup)}</i>")
    return "\n".join(lines)


# --- pictures (PLAN.md §18.2, §27) ---


def selected_numbers(job: Job) -> set[int]:
    """The selected pictures' buttons, for those among the pictures shown now."""
    return {c["n"] for c in job.picture_choice if "n" in c and c["batch"] == job.image_batch}


def picture_name(job: Job, choice: dict) -> str:
    if "card" in choice:
        return f"card {choice['card'] + 1}"
    if choice.get("own"):
        return "your picture"
    return f"{choice['n']}" if choice["batch"] == job.image_batch else f"{choice['n']} (earlier batch)"


def picture_line(job: Job) -> str:
    """The selected pictures, in the card's order."""
    names = ", ".join(picture_name(job, c) for c in job.picture_choice) or "No picture"
    return f"🖼 {names[0].upper()}{names[1:]}"


def tick(label: str, ticked: bool) -> str:
    return f"✓ {label}" if ticked else label


def picture_rows(job: Job, *, more: bool) -> list[list[Button]]:
    """[1]–[4] and No picture, ✓ on the selected ones; a button to untick each selected
    picture that is not shown now; then More, Search and My own.

    The picture buttons carry the batch number, so a late tap on an older
    choice message cannot select a picture from the newest batch.
    """
    selected = selected_numbers(job)
    row = [
        Button(tick(str(i), i in selected), callback_data=f"pick:{job.id}:{job.image_batch}:{i}")
        for i in range(1, len(job.image_candidates) + 1)
    ]
    row.append(Button(tick("No picture", not job.picture_choice), callback_data=f"skip:{job.id}"))
    others = [
        Button(
            "✓ Yours" if c.get("own") else f"✓ {c['n']} (earlier)",
            callback_data=f"unpick:{job.id}:{picture_token(c)}",
        )
        for c in job.picture_choice if "card" not in c and (c.get("own") or c["batch"] != job.image_batch)
    ]
    kept = {c.get("card") for c in job.picture_choice}
    card = [
        Button(tick(f"Card {n + 1}", n in kept), callback_data=f"cardpic:{job.id}:{n}")
        for n in range(len(job.card.get("pictures", [])))
    ]
    card_rows = [card[i:i + CARD_PER_ROW] for i in range(0, len(card), CARD_PER_ROW)]
    actions = [Button("🔍 Search", callback_data=f"search:{job.id}")]
    if more:
        actions.insert(0, Button("🔄 More", callback_data=f"more:{job.id}"))
    actions.append(Button("📎 My own", callback_data=f"own:{job.id}"))
    return [r for r in (*card_rows, row, others, actions) if r]


# --- a card being updated (PLAN.md §28) ---

CARD_PER_ROW = 4


def shrink_lines(job: Job) -> list[str]:
    """The card's pictures that are replaced by smaller copies."""
    kept = {c.get("card") for c in job.picture_choice}
    return [
        f"🗜 Card {n + 1}: {p['kb']} → {p['small_kb']} KB"
        for n, p in enumerate(job.card.get("pictures", [])) if "small" in p and n in kept
    ]


def card_sound_line(job: Job) -> str:
    kept = [str(n) for n, s in enumerate(job.card["sounds"], start=1) if s["keep"]]
    return f"🔊 <b>On the card</b>: {'✓ ' + ', '.join(kept) if kept else 'will be removed'}"


def card_sound_rows(job: Job) -> list[list[Button]]:
    buttons = [
        Button(tick(f"🔊 Card {n + 1}", s["keep"]), callback_data=f"cardsnd:{job.id}:{n}")
        for n, s in enumerate(job.card.get("sounds", []))
    ]
    return [buttons[i:i + CARD_PER_ROW] for i in range(0, len(buttons), CARD_PER_ROW)]


MAX_BASE_FORM = 24  # characters on its button


def add_rows(job: Job) -> list[list[Button]]:
    """The end of every choice message: ✏️ Edit, with the base form if there is one
    (PLAN.md §23, §26); then ✅ Add, the one approval, and ✖️ Cancel."""
    edit = [Button("✏️ Edit", callback_data=f"edit:{job.id}")]
    if job.base_form and not job.card:
        edit.append(Button(f"→ {shorten(job.base_form, MAX_BASE_FORM)}", callback_data=f"base:{job.id}"))
    return [edit, [
        Button("✅ Save" if job.card else "✅ Add", callback_data=f"add:{job.id}"),
        Button("✖️ Cancel", callback_data=f"no:{job.id}"),
    ]]


# --- audio ---


def track_label(term: dict, number: int, recording_id: int) -> str:
    option = au.option(term, recording_id)
    tick = "✓ " if not term["no_audio"] and term["ticked"] == recording_id else ""
    parts = [f"{tick}{number}", au.TIER_MARKERS[option["tier"]], option["username"][:MAX_NAME], au.flag(option["country"])]
    return " ".join(p for p in parts if p)


def audio_caption(number: int, option: dict) -> str:
    """1 · ⭐ Orphneus · 🇦🇷 Argentina · ♂"""
    marker = au.TIER_MARKERS[option["tier"]]
    name = f"{marker} {option['username']}" if marker else option["username"]
    place = " ".join(p for p in (au.flag(option["country"]), option["country"]) if p)
    return " · ".join(p for p in (str(number), name, place, au.sex_sign(option["sex"])) if p)


def term_label(job: Job, index: int) -> str:
    return job.terms[index][0]


def audio_line(job: Job, index: int) -> str:
    term = job.audio[index]
    head = f"🔊 <b>{html.escape(term_label(job, index))}</b>"
    if term["word"] != job.terms[index][1]:
        head += f" → <i>{html.escape(term['word'])}</i>"
    if not term["options"]:
        if term["error"]:
            return f"{head}: no recordings ({html.escape(term['error'])})"
        return f"{head}: No Forvo recording of “{html.escape(term['word'])}”"
    track = au.ticked_track(term)
    if track is None:
        return f"{head}: no audio"
    option = au.option(term, term["ticked"])
    who = " ".join(p for p in (html.escape(option["username"]), au.flag(option["country"])) if p)
    return f"{head}: ✓ {track} · {who}"


def audio_rows(job: Job) -> list[list[Button]]:
    rows: list[list[Button]] = []
    several = len(job.audio) > 1
    for index, term in enumerate(job.audio):
        if several:  # the term's name heads its rows, and asks for another word
            rows.append([Button(f"🔍 {term_label(job, index)}: other word…", callback_data=f"aword:{job.id}:{index}")])
        ids = au.shown(term)
        number = 1
        for batch in term["batches"]:
            rows.append([
                Button(track_label(term, number + k, i), callback_data=f"aud:{job.id}:{index}:{number + k}")
                for k, i in enumerate(batch)
            ])
            number += len(batch)
        actions = []
        kind, n_hidden = au.more_kind(term)
        if kind == "more":
            actions.append(Button("🔄 More audio", callback_data=f"amore:{job.id}:{index}"))
        elif kind == "hidden":
            actions.append(Button(f"👁 Show {n_hidden} hidden", callback_data=f"ahidden:{job.id}:{index}"))
        if ids:
            actions.append(Button("🚫 No audio", callback_data=f"anone:{job.id}:{index}"))
        if not several:
            actions.append(Button("🔍 Other word…", callback_data=f"aword:{job.id}:{index}"))
        if actions:
            rows.append(actions)
    return rows


# --- meanings (PLAN.md §20.3) ---

MEANINGS_LENGTH = 2400  # characters for all the meanings; a message holds 4096
SYNONYMS_LENGTH = 300
COMMENT_LENGTH = 500


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip(" ,;.") + "…"


def meanings_text(job: Job) -> str:
    """📖 the word, its numbered meanings (✓ = ticked) and the synonyms the note would get."""
    state = job.meanings
    head = f"📖 <b>{html.escape(state['word'])}</b>"
    if state["error"]:
        return f"{head}\n⚠️ No meanings: {html.escape(state['error'])}"
    if not state["senses"]:
        return f"{head}\n⚠️ Not found in Wiktionary"
    if state["found_as"].casefold() != state["word"].casefold():
        head += f" → <i>{html.escape(state['found_as'])}</i>"
    lines = [head]
    senses = dictionary.shown(state)
    limit = max(30, min(110, MEANINGS_LENGTH // len(senses) - 20))  # less room each as more are shown
    for i, sense in enumerate(senses):
        parts = [str(i + 1), sense["pos"], shorten(sense["text"], limit)]
        lines.append(tick(html.escape(" · ".join(p for p in parts if p)), i in state["ticked"]))
    if job.deck.has("synonyms"):
        lines.append(f"Synonyms: {html.escape(shorten(synonyms_text(state), SYNONYMS_LENGTH))}")
    return "\n".join(lines)


def synonyms_text(state: dict) -> str:
    """In one line, with the numbers shown above rather than the note's."""
    if state["no_synonyms"]:
        return "left out"
    numbered = len(state["ticked"]) > 1
    return "; ".join(
        (f"{state['ticked'][n] + 1}: " if numbered and n is not None else "") + ", ".join(words)
        for n, words in dictionary.synonym_groups(state)
    ) or "none"


def meaning_rows(job: Job) -> list[list[Button]]:
    state = job.meanings
    ticks = [
        Button(tick(str(n), n - 1 in state["ticked"]), callback_data=f"mean:{job.id}:{n}")
        for n in range(1, len(dictionary.shown(state)) + 1)
    ]
    rows = [ticks[i:i + dictionary.BATCH] for i in range(0, len(ticks), dictionary.BATCH)]
    actions = []
    if dictionary.has_more(state):
        actions.append(Button("🔄 More meanings", callback_data=f"mmore:{job.id}"))
    # 📖 rather than 🔍, to tell it from the audio's Other word… in the same message.
    actions.append(Button("📖 Other word…", callback_data=f"mword:{job.id}"))
    rows.append(actions)
    if job.deck.has("synonyms") and (state["no_synonyms"] or dictionary.synonym_groups(state)):
        rows.append([Button(tick("🚫 No synonyms", state["no_synonyms"]), callback_data=f"msyn:{job.id}")])
    return rows


# --- more translations (PLAN.md §24) ---

TRANSLATION_LENGTH = 30  # characters, on a button and in its line
GLOSS_LENGTH = 40
TRANSLATIONS_PER_ROW = 2


def translations_text(job: Job) -> str:
    """🌐 what each answer was a translation of, for the user to judge it."""
    lines = []
    for i, option in enumerate(job.translations["options"]):
        parts = [shorten(option["text"], TRANSLATION_LENGTH), option["pos"], shorten(option["meaning"], GLOSS_LENGTH)]
        lines.append(tick(html.escape(" · ".join(p for p in parts if p)), i in job.translations["ticked"]))
    return "🌐 <b>Translations</b>\n" + "\n".join(lines)


def translation_rows(job: Job) -> list[list[Button]]:
    if not job.translations:
        return [[Button("🌐 More translations", callback_data=f"trmore:{job.id}")]]
    options = job.translations["options"]
    more = [[Button("🌐 More translations", callback_data=f"trmore:{job.id}")]] if job.translations.get("more") else []
    if len(options) < 2 and not job.card:  # asked, and nothing else was found
        return []
    buttons = [
        Button(tick(shorten(o["text"], TRANSLATION_LENGTH), i in job.translations["ticked"]), callback_data=f"tr:{job.id}:{i}")
        for i, o in enumerate(options)
    ]
    return [buttons[i:i + TRANSLATIONS_PER_ROW] for i in range(0, len(buttons), TRANSLATIONS_PER_ROW)] + more


# --- the choice message ---


def waiting_line(waiting: int) -> str:
    """How many words wait behind this one in its topic (PLAN.md §17.4)."""
    if not waiting:
        return ""
    return f"\n\n📥 {waiting} more waiting"


def choice_message(job: Job, waiting: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """The entry, warnings, a 🔊 line per term, the meanings, the selected pictures and the
    count of words waiting, with every button (PLAN.md §18.1). Nothing is added until ✅ Add.

    ``waiting`` is the number of words queued behind this one in its topic.
    """
    deck = job.deck
    translation = job.translation if deck.has("translation") else None
    text = format_entry(job.entry, translation, job.translation_source)
    if job.card:
        text = f"✏️ Updating the card <b>{html.escape(card_word(job))}</b>\n" + text
    if job.entry.comment and deck.has("comment"):
        text += f"\n💬 {html.escape(shorten(job.entry.comment, COMMENT_LENGTH))}"
    for warning in job.warnings:
        text += f"\n⚠️ {html.escape(warning)}"
    lines = [card_sound_line(job)] if job.card.get("sounds") else []
    lines += [audio_line(job, i) for i in range(len(job.audio))]
    if lines:
        text += "\n\n" + "\n".join(lines)
    rows = card_sound_rows(job) + audio_rows(job)
    if job.meanings:
        text += "\n\n" + meanings_text(job)
        rows += meaning_rows(job)
    if deck.has("picture"):
        text += "\n\n" + "\n".join([picture_line(job), *shrink_lines(job)])
        if not job.image_candidates:
            text += "\nNo pictures to show."
        if job.image_query:
            text += f"\nSearched: <i>{html.escape(job.image_query)}</i>"
        rows += picture_rows(job, more=not pictures_exhausted(job))
    if translation or job.translations:
        if len(job.translations.get("options", [])) > 1:
            text += "\n\n" + translations_text(job)
        rows += translation_rows(job)
    text += waiting_line(waiting)
    return text, InlineKeyboardMarkup(rows + add_rows(job))


# --- the Inbox (PLAN.md §16.5) ---

DECKS_PER_ROW = 2


def deck_question(job: Job, decks: list[Deck]) -> tuple[str, InlineKeyboardMarkup]:
    """Which deck a message sent in the Inbox is for: a button per deck, and Cancel."""
    buttons = [Button(topic_name(d.config), callback_data=f"deck:{job.id}:{d.id}") for d in decks]
    rows = [buttons[i:i + DECKS_PER_ROW] for i in range(0, len(buttons), DECKS_PER_ROW)]
    rows.append([Button("✖️ Cancel", callback_data=f"no:{job.id}")])
    return f"Which deck is <b>{html.escape(job.word)}</b> for?", InlineKeyboardMarkup(rows)


# --- /speakers ---


def speakers_view(rows: list[sqlite3.Row]) -> tuple[str, InlineKeyboardMarkup | None]:
    """Speakers per language, grouped by tier: the top and bottom ones, with buttons."""
    if not rows:
        return "No speaker ratings yet. They are learned from the recordings you pick.", None
    lines: list[str] = []
    buttons: list[list[Button]] = []
    for language in sorted({r["language"] for r in rows}):
        ranked = [r for r in rows if r["language"] == language]  # score, high first
        shown = ranked
        hidden_middle = 0
        if len(ranked) > 2 * SPEAKERS_SHOWN:
            shown = ranked[:SPEAKERS_SHOWN] + ranked[-SPEAKERS_SHOWN:]
            hidden_middle = len(ranked) - 2 * SPEAKERS_SHOWN
        lines.append(f"<b>{LANGUAGES[language].name if language in LANGUAGES else language}</b>")
        current = None
        for position, r in enumerate(shown):
            if hidden_middle and position == SPEAKERS_SHOWN:
                lines.append(f"… {hidden_middle} more in the middle")
                current = None
            t = au.tier(r["score"])
            if t != current:
                lines.append(f"<i>{TIER_TITLES[t]}</i>")
                current = t
            lines.append(
                f"{html.escape(r['username'])}: {r['score']:+d} · {r['picks']} picked · {r['passes']} passed"
            )
            buttons.append([
                Button(f"⭐ {r['username'][:MAX_NAME]}", callback_data=f"spk:p:{r['id']}"),
                Button("⛔ Block", callback_data=f"spk:b:{r['id']}"),
                Button("↺ Reset", callback_data=f"spk:r:{r['id']}"),
            ])
        lines.append("")
    lines.append("⭐ sets a speaker to +24, ⛔ to −24, ↺ back to 0.")
    return "\n".join(lines), InlineKeyboardMarkup(buttons)
