"""How jobs look in Telegram: the choice message, audio captions and /speakers.

Pure functions: text and keyboards from a job, no sending. The choice message
holds every button for one entry: a 🔊 block per term, then the pictures
(PLAN.md §13–14). It is rebuilt from the job after every change.
"""

from __future__ import annotations

import html
import sqlite3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from . import audio as au
from .languages import LANGUAGES
from .parser import Entry
from .pipeline import pictures_exhausted
from .store import Job

Button = InlineKeyboardButton
MAX_NAME = 14  # characters of a username on a track button
SPEAKERS_SHOWN = 10  # at each end of /speakers
TIER_TITLES = {2: "⭐⭐ Top", 1: "⭐ Liked", 0: "Neutral", -1: "▾ Disliked", -2: "⛔ Hidden"}


def format_entry(entry: Entry, translation: str | None, source: str | None) -> str:
    lines = [f"<b>Word:</b> {html.escape(entry.word)}"]
    for term in entry.terms:
        lines.append(f"• {html.escape(term.original)} → lookup <i>{html.escape(term.lookup)}</i>")
    if translation:
        lines.append(f"<b>Translation:</b> {html.escape(translation)} <i>({source})</i>")
    return "\n".join(lines)


# --- pictures ---


def picture_rows(job_id: int, batch: int, n_candidates: int, *, more: bool) -> list[list[Button]]:
    """[1]–[4], Skip, then More pictures (unless nothing is left) and Search for…,
    then Use my own (PLAN.md §15.1).

    The picture buttons carry the batch number, so a late tap on an older
    picker cannot pick a picture from the newest batch.
    """
    rows = []
    if n_candidates:
        rows.append(
            [Button(str(i), callback_data=f"pick:{job_id}:{batch}:{i}") for i in range(1, n_candidates + 1)]
        )
        rows.append([Button("Skip", callback_data=f"skip:{job_id}")])
    else:
        rows.append([Button("Skip → add without picture", callback_data=f"skip:{job_id}")])
    search = [Button("🔍 Search for…", callback_data=f"search:{job_id}")]
    if more:
        search.insert(0, Button("🔄 More pictures", callback_data=f"more:{job_id}"))
    rows.append(search)
    rows.append([Button("📎 Use my own", callback_data=f"own:{job_id}")])
    return rows


def picker_keyboard(job_id: int, batch: int, n_candidates: int, *, more: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(picture_rows(job_id, batch, n_candidates, more=more))


def add_rows(job_id: int) -> list[list[Button]]:
    """For a deck without pictures, where no picture tap approves the note."""
    return [[
        Button("✅ Add", callback_data=f"add:{job_id}"),
        Button("Cancel", callback_data=f"no:{job_id}"),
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
    for index, term in enumerate(job.audio):
        if len(job.audio) > 1:
            rows.append([Button(f"🔊 {term_label(job, index)}", callback_data="noop")])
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
        actions.append(Button("🔍 Other word…", callback_data=f"aword:{job.id}:{index}"))
        rows.append(actions)
    return rows


# --- the choice message ---


def waiting_line(waiting: int) -> str:
    """How many words wait behind this one in its topic (PLAN.md §17.4)."""
    if not waiting:
        return ""
    return f"\n\n📥 {waiting} more waiting"


def choice_message(job: Job, waiting: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """The entry, warnings, a 🔊 line per term and the picture prompt, with every button.

    ``waiting`` is the number of words queued behind this one in its topic.
    """
    text = format_entry(job.entry, job.translation, job.translation_source)
    for warning in job.warnings:
        text += f"\n⚠️ {html.escape(warning)}"
    if job.audio:
        text += "\n\n" + "\n".join(audio_line(job, i) for i in range(len(job.audio)))
    if not job.deck.has("picture"):
        text += waiting_line(waiting) + "\n\nAdd this note?"
        return text, InlineKeyboardMarkup(audio_rows(job) + add_rows(job.id))
    if job.image_query:
        text += f"\n\nSearched: <i>{html.escape(job.image_query)}</i>"
    has_pictures = bool(job.image_candidates)
    text += waiting_line(waiting)
    text += "\n\n🖼 Pick a picture:" if has_pictures else "\n\nNo pictures to show."
    rows = audio_rows(job)
    if rows:
        rows.append([Button("🖼 Pictures", callback_data="noop")])
    rows += picture_rows(
        job.id, job.image_batch, len(job.image_candidates), more=not pictures_exhausted(job)
    )
    return text, InlineKeyboardMarkup(rows)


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
