"""Choosing a recording per term, and the personal speaker rating (PLAN.md §14).

Pure logic, no I/O. A term's audio state is a JSON-friendly dict kept in the job:

    {
      "word": "gato",            # what Forvo was asked for (🔍 Other word… changes it)
      "fetched_at": "…",         # when the list was fetched; mp3 links expire after ~2 h
      "options": [ {...}, … ],   # every recording, ranked when fetched (see rank)
      "batches": [[id, …], …],   # recordings shown, in batches of up to 3
      "files": {"id": "name"},   # downloaded mp3 files in the job's media folder
      "ticked": id or None,      # the recording that goes into the note
      "no_audio": False,         # 🚫 No audio
      "album_ids": [ … ],        # Telegram messages holding the albums
      "error": None,             # why there is no list: Forvo failed, or no key
    }

Tracks are numbered across batches: 1–3 for the first, 4–6 for the next, …
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

BATCH_SIZE = 3
SCORE_CAP = 36
HIDDEN_TIER = -2

Term = dict[str, Any]
Option = dict[str, Any]


def tier(score: int) -> int:
    """PLAN §14.3: 2 at +24, 1 at +12, 0 in between, −1 at −12, −2 (hidden) at −24."""
    if score >= 24:
        return 2
    if score >= 12:
        return 1
    if score > -12:
        return 0
    if score > -24:
        return -1
    return HIDDEN_TIER


TIER_MARKERS = {2: "⭐⭐", 1: "⭐", 0: "", -1: "▾", HIDDEN_TIER: "⛔"}


def clamp(score: int) -> int:
    return max(-SCORE_CAP, min(SCORE_CAP, score))


def rank(options: Iterable[Option], scores: dict[str, int], preferred_country: str | None) -> list[Option]:
    """Order recordings as PLAN §14.3 says, and note each one's tier on it.

    1. tier 2 (preferred country first); 2. preferred country, tier 1 then 0;
    3. other countries, tier 1 then 0; 4. tier −1 (preferred country first);
    5. tier −2, hidden. Inside each group: Forvo rate, then number of votes.
    Python's sort is stable, so full ties keep Forvo's own order.
    """
    wanted = (preferred_country or "").strip().casefold()

    def key(option: Option) -> tuple:
        t = option["tier"]
        preferred = not wanted or (option.get("country") or "").casefold() == wanted
        if t == 2:
            group = (0, not preferred, 0)
        elif t in (1, 0):
            group = (1 if preferred else 2, -t, 0)
        elif t == -1:
            group = (3, not preferred, 0)
        else:
            group = (4, not preferred, 0)
        return (*group, -int(option.get("rate") or 0), -int(option.get("num_votes") or 0))

    marked = [{**o, "tier": tier(scores.get(o.get("username") or "", 0))} for o in options]
    return sorted(marked, key=key)


def new_term(word: str, options: list[Option], fetched_at: str, error: str | None = None) -> Term:
    return {
        "word": word,
        "fetched_at": fetched_at,
        "options": options,
        "batches": [],
        "files": {},
        "ticked": None,
        "no_audio": False,
        "album_ids": [],
        "error": error,
    }


def shown(term: Term) -> list[int]:
    """Recording ids in track order (track n is shown(term)[n - 1])."""
    return [i for batch in term["batches"] for i in batch]


def option(term: Term, recording_id: int) -> Option:
    return next(o for o in term["options"] if o["id"] == recording_id)


def remaining(term: Term) -> tuple[list[Option], list[Option]]:
    """(visible, hidden) recordings not shown yet, in ranked order."""
    seen = set(shown(term))
    left = [o for o in term["options"] if o["id"] not in seen]
    return [o for o in left if o["tier"] != HIDDEN_TIER], [o for o in left if o["tier"] == HIDDEN_TIER]


def next_batch(term: Term, *, hidden: bool = False) -> list[Option]:
    """The next up to 3 recordings to show.

    Hidden (tier −2) ones come only when asked for (👁), or when nothing else is
    left and nothing was shown yet: a word with only hidden speakers shows them.
    """
    visible, hidden_left = remaining(term)
    if hidden:
        return hidden_left[:BATCH_SIZE]
    if visible:
        return visible[:BATCH_SIZE]
    if not term["batches"]:
        return hidden_left[:BATCH_SIZE]
    return []


def more_kind(term: Term) -> tuple[str | None, int]:
    """Which button follows the tracks: ("more", 0), ("hidden", n) for 👁 Show n hidden, or (None, 0)."""
    visible, hidden_left = remaining(term)
    if visible:
        return "more", 0
    if hidden_left:
        return "hidden", len(hidden_left)
    return None, 0


def add_batch(term: Term, batch: list[Option], files: dict[str, str]) -> Term:
    """A copy of ``term`` with ``batch`` shown and ticked: the tick moves to its first track."""
    ids = [o["id"] for o in batch]
    return {
        **term,
        "batches": [*term["batches"], ids],
        "files": {**term["files"], **files},
        "ticked": ids[0] if ids else term["ticked"],
        "no_audio": False if ids else term["no_audio"],
    }


def tick(term: Term, track: int) -> Term | None:
    """Tick track ``track`` (1-based). None if there is no such track."""
    ids = shown(term)
    if not 1 <= track <= len(ids):
        return None
    return {**term, "ticked": ids[track - 1], "no_audio": False}


def no_audio(term: Term) -> Term:
    return {**term, "ticked": None, "no_audio": True}


def ticked_file(term: Term) -> str | None:
    if term["no_audio"] or term["ticked"] is None:
        return None
    return term["files"].get(str(term["ticked"]))


def ticked_track(term: Term) -> int | None:
    ids = shown(term)
    if term["no_audio"] or term["ticked"] not in ids:
        return None
    return ids.index(term["ticked"]) + 1


def points(term: Term) -> dict[str, int]:
    """Score changes for one term once its note is ADDED (PLAN §14.3).

    The ticked speaker gets +1. Speakers in a batch the user went past with
    More audio (every batch but the last) get −1. Nobody gets more than one
    change per term, and +1 wins over −1. The last batch's other speakers get 0.
    """
    batches = term["batches"]
    if not batches:
        return {}
    changes: dict[str, int] = {}
    for batch in batches[:-1]:
        for recording_id in batch:
            changes[option(term, recording_id)["username"]] = -1
    if not term["no_audio"] and term["ticked"] is not None:
        changes[option(term, term["ticked"])["username"]] = +1
    return changes


COUNTRY_CODES = {
    "Argentina": "AR", "Bolivia": "BO", "Chile": "CL", "Colombia": "CO", "Costa Rica": "CR",
    "Cuba": "CU", "Dominican Republic": "DO", "Ecuador": "EC", "El Salvador": "SV",
    "Equatorial Guinea": "GQ", "Guatemala": "GT", "Honduras": "HN", "Mexico": "MX",
    "Nicaragua": "NI", "Panama": "PA", "Paraguay": "PY", "Peru": "PE", "Puerto Rico": "PR",
    "Spain": "ES", "Uruguay": "UY", "Venezuela": "VE", "United States": "US",
    "United Kingdom": "GB", "Ireland": "IE", "Canada": "CA", "Australia": "AU",
    "New Zealand": "NZ", "South Africa": "ZA", "India": "IN", "Brazil": "BR", "Portugal": "PT",
    "Angola": "AO", "Mozambique": "MZ", "France": "FR", "Germany": "DE", "Italy": "IT",
    "Andorra": "AD", "Philippines": "PH",
}


def flag(country: str | None) -> str:
    """🇦🇷 for "Argentina"; empty for a country not in the list."""
    code = COUNTRY_CODES.get((country or "").strip())
    if not code:
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)


def sex_sign(sex: str | None) -> str:
    return {"m": "♂", "f": "♀"}.get((sex or "").lower(), "")
