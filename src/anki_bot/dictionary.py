"""English meanings and synonyms from Wiktionary (PLAN.md §20), and the base form of a
word in any deck language (§23). No Telegram code here.

freedictionaryapi.com serves Wiktionary's entries as JSON, without a key. What was
found, the ticks and the synonyms switch are kept as one plain dict in the job:

    {"word": "colour", "found_as": "color", "error": None,
     "senses": [{"pos", "text", "synonyms", "entry_synonyms"}, …],
     "ticked": [0], "shown": 4, "no_synonyms": False, "base_form": None}

``ticked`` holds positions in ``senses``. An empty dict means the deck has no
field for any of this, so nothing was looked up.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from . import net

log = logging.getLogger(__name__)

API = "https://freedictionaryapi.com/api/v1/entries/"
URL = API + "en/"
BATCH = 4  # meanings shown at first, and added by More meanings
MAX_SHOWN = 48  # Telegram allows 100 buttons and 4096 characters per message
MAX_SYNONYMS = 3  # per meaning

_POS_NAMES = {"name": "proper noun"}  # the service's name for it
_OLD = {"obsolete", "archaic", "dated", "rare"}
_LABELS = re.compile(r"^\(([^()]*)\)\s*")
_CENTURIES = re.compile(r"\s*\[[^\]]*\bc\.\]\s*$")  # "[14th–18th c.]"
# Labels about grammar or word history, which say nothing a learner needs. The rest
# (region, informal, slang, vulgar, sports…) stays in the definition.
_GRAMMAR = re.compile(
    r"\b(?:(?:in|ambi|di)?transitive|(?:un)?countable|comparable|ergative|copulative|modal|auxiliary"
    r"|reflexive|impersonal|stative|prepositional|tenses?|attributively|in combination)\b"
    r"|^(?:idiomatic|physical|by extension|broadly|order and arrangement)$",
    re.I,
)
# "simple past of go", "Commonwealth and Ireland standard spelling of color."
_POINTER = re.compile(
    r"^(?!(?:an?|the|to|any|one|various|several|ancient|early|high|low) )(?P<kind>[^.;:]{0,80}?\b(?:spelling|misspelling|forms?|plural|singular|participle|past|present"
    r"|gerund|indicative|subjunctive|comparative|superlative|(?:comparative|superlative) degree|abbreviation|contraction|clipping"
    r"|ellipsis|initialism|acronym)) of (?P<target>.+)$",
    re.I,
)
_THESAURUS = re.compile(r"\s*(?:\band\s+)?\bThesaurus:.*$", re.S)  # "offspring and Thesaurus:son": a page link
_SHORT_FORM = re.compile(r"abbreviation|contraction|clipping|ellipsis|initialism|acronym", re.I)
# Pointers between two ways to write a word, neither being the base form of the other.
_VARIANT = re.compile(r"spelling|short form|alternative|" + _SHORT_FORM.pattern, re.I)
_WITH_PRONOUN = re.compile(r"\s+combined with\b.*$", re.S)  # "gerund of llevar combined with se"
# A heading over a group of meanings: "Terms relating to animals.", "A mammal …:".
_HEADING = re.compile(r"^(?:\([^()]*\)\s*)?Terms relating to |:$", re.I)
_TARGET_END = re.compile(r"\s*(?:[,:;(\[]|\.(?=\s|$)|\bwhen\b|\bused\b|\bin the sense\b).*$", re.S)


class DictionaryError(RuntimeError):
    """The lookup failed. str(error) is safe to show the user."""


async def look_up(client: httpx.AsyncClient, word: str, article: str = "") -> dict[str, Any]:
    """The meanings of ``word``, with the first ticked; ``senses`` is empty if it is unknown.

    ``article`` is what the user typed before the word: "to" puts verbs first, and
    "a", "an" or "the" nouns. If the word is only a form of another one, the meanings
    are those of the other. Raises DictionaryError.
    """
    found_as, senses = await _find(client, word)
    base = _base_form(senses, word)
    target = _target(senses)
    if target and target.casefold() != found_as.casefold():
        try:
            other, other_senses = await _find(client, target)
        except DictionaryError as exc:  # what was found already is better than nothing
            log.warning("could not follow %r to %r: %s", found_as, target, exc)
            other_senses = []
        if other_senses:
            found_as, senses = other, other_senses
    wanted = {"to": ("verb",), "a": ("noun",), "an": ("noun",), "the": ("noun", "proper noun")}.get(article.lower(), ())
    senses.sort(key=lambda s: s["pos"] not in wanted)  # stable: otherwise Wiktionary's order
    own = {word.casefold(), found_as.casefold()}
    for sense in senses:
        for key in ("synonyms", "entry_synonyms"):
            sense[key] = _clean_synonyms(sense[key], own)
    return {
        "word": word, "found_as": found_as, "error": None, "senses": senses,
        "ticked": _first_tick(senses), "shown": BATCH, "no_synonyms": False, "base_form": base,
    }


async def base_form(client: httpx.AsyncClient, word: str, language: str) -> str | None:
    """"llevar" for "llevando"; None if the word has a meaning of its own or is unknown.
    Raises DictionaryError."""
    _, senses = await _find(client, word, language)
    return _base_form(senses, word)


async def senses_of(client: httpx.AsyncClient, word: str, language: str, pos: tuple[str, ...] = ()) -> list[dict]:
    """The meanings of ``word`` (of its base form, if it is only a form), without those
    about grammar; only the ones with a part of speech in ``pos``, if there are any.
    Raises DictionaryError."""
    _, senses = await _find(client, word, language)
    base = _base_form(senses, word)
    if base:
        _, senses = await _find(client, base, language)
    senses = [s for s in senses if not _POINTER.match(_LABELS.sub("", s["text"])) and not _HEADING.search(s["text"])]
    return [s for s in senses if s["pos"] in pos] or senses


def _base_form(senses: list[dict], word: str) -> str | None:
    for sense in senses:
        match = _POINTER.match(_LABELS.sub("", sense["text"]))
        if match is None or _VARIANT.search(match["kind"]):
            return None
    target = _WITH_PRONOUN.sub("", _target(senses) or "")
    return target if target and target.casefold() != word.casefold() else None


def _first_tick(senses: list[dict]) -> list[int]:
    """The first meaning shown that is not just a heading, else the first."""
    if not senses:
        return []
    return [next((i for i, s in enumerate(senses[:BATCH]) if not _HEADING.search(s["text"])), 0)]


def failed(word: str, error: str) -> dict[str, Any]:
    return {
        "word": word, "found_as": word, "error": error, "senses": [],
        "ticked": [], "shown": BATCH, "no_synonyms": False,
    }


async def _find(client: httpx.AsyncClient, word: str, language: str = "en") -> tuple[str, list[dict]]:
    """(the spelling that was found, its senses): as typed, then in lower case."""
    for spelling in dict.fromkeys((word, word.lower())):
        senses = _senses(await _request(client, spelling, language))
        if senses:
            return spelling, senses
    return word, []


async def _request(client: httpx.AsyncClient, word: str, language: str) -> list[dict]:
    try:
        response = await net.get(client, f"{API}{language}/{quote(word, safe='')}")
        return response.json()["entries"]
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            return []
        if status == 429:
            raise DictionaryError("too many lookups this hour") from exc
        raise DictionaryError(f"the dictionary answered HTTP {status}") from exc
    except httpx.TimeoutException as exc:
        raise DictionaryError("the dictionary did not answer in time") from exc
    except httpx.HTTPError as exc:
        raise DictionaryError("the dictionary could not be reached") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise DictionaryError("the dictionary's answer could not be read") from exc


def _senses(entries: list[dict]) -> list[dict]:
    """Every sense in Wiktionary's order, subsenses after their parent. The old ones
    are left out, unless there is nothing else."""
    current: list[dict] = []
    old: list[dict] = []

    def walk(entry: dict, senses: list[dict], parent_old: bool) -> None:
        for raw in senses:
            is_old = parent_old or bool(_OLD & set(raw.get("tags") or ()))
            text = clean_definition(raw.get("definition") or "")
            if text:
                (old if is_old else current).append({
                    "pos": _POS_NAMES.get(entry.get("partOfSpeech"), entry.get("partOfSpeech") or ""),
                    "text": text,
                    "synonyms": raw.get("synonyms") or [],
                    "entry_synonyms": entry.get("synonyms") or [],
                })
            walk(entry, raw.get("subsenses") or [], is_old)

    try:
        for entry in entries:
            walk(entry, entry.get("senses") or [], False)
    except (AttributeError, TypeError) as exc:
        raise DictionaryError("the dictionary's answer could not be read") from exc
    return current or old


def clean_definition(text: str) -> str:
    """One line, without grammar labels: "(transitive, slang) To …" → "(slang) To …"."""
    text = _CENTURIES.sub("", " ".join(text.split()))
    match = _LABELS.match(text)
    if match is None:
        return text
    labels = [label.strip() for label in match[1].split(",")]
    kept = [label for label in labels if label and not _GRAMMAR.search(label)]
    if len(kept) == len(labels):
        return text
    rest = text[match.end():]
    return f"({', '.join(kept)}) {rest}" if kept else rest


def _target(senses: list[dict]) -> str | None:
    """The word to look up instead, if every sense only points to another word. None for
    a short form of several things (MA), where the list itself is what helps."""
    targets = []
    short_form = False
    for sense in senses:
        match = _POINTER.match(_LABELS.sub("", sense["text"]))
        if match is None:
            return None
        target = _TARGET_END.sub("", match["target"]).strip()
        if re.search(r"comparative|superlative", match["kind"], re.I):
            target = target.split(" and ")[0]  # "comparative degree of good and well"
        if "." in target and not target.endswith("."):
            target += "."  # "e.g." at the end of the text lost its own dot
        short_form = short_form or bool(_SHORT_FORM.search(match["kind"]))
        if target:
            targets.append(target)
    if short_form and len({t.casefold() for t in targets}) > 1:
        return None
    return targets[0] if targets else None


def _clean_synonyms(words: list[str], own: set[str]) -> list[str]:
    """The first MAX_SYNONYMS, without repeats, the word itself or leftovers of wiki
    markup ("panther[Panthera", "mul:☉", "taxonomic names: Canis familiaris")."""
    seen, out = set(own), []
    for word in words:
        word = " ".join(_THESAURUS.sub("", word).split("[")[0].split())
        if word and ":" not in word and word.casefold() not in seen:
            seen.add(word.casefold())
            out.append(word)
    return out[:MAX_SYNONYMS]


# --- the user's choices: each returns a changed copy, or None if the tap does not apply ---


def shown(state: dict) -> list[dict]:
    return state["senses"][: min(state["shown"], MAX_SHOWN)]


def has_more(state: dict) -> bool:
    return len(state["senses"]) > len(shown(state)) and state["shown"] < MAX_SHOWN


def tick(state: dict, number: int) -> dict | None:
    """Tick or untick meaning ``number`` (1-based, as on the buttons)."""
    if not state or not 1 <= number <= len(shown(state)):
        return None
    return {**state, "ticked": sorted(set(state["ticked"]) ^ {number - 1})}


def more(state: dict) -> dict | None:
    if not state or not has_more(state):
        return None
    return {**state, "shown": state["shown"] + BATCH}


def toggle_synonyms(state: dict) -> dict | None:
    return {**state, "no_synonyms": not state["no_synonyms"]} if state else None


# --- what goes in the note (PLAN.md §20.4) ---


def synonym_groups(state: dict) -> list[tuple[int | None, list[str]]]:
    """(position in ``ticked``, synonyms) for each ticked meaning that has any. If none
    has, those of the first one's entry, with None. The switch is not looked at."""
    if not state or not state["ticked"]:
        return []
    ticked = [state["senses"][i] for i in state["ticked"]]
    groups = [(n, sense["synonyms"]) for n, sense in enumerate(ticked) if sense["synonyms"]]
    if not groups and ticked[0]["entry_synonyms"]:
        return [(None, ticked[0]["entry_synonyms"])]
    return groups


def definition_lines(state: dict) -> list[str]:
    """The ticked meanings as plain text: one alone as it is, several numbered from 1."""
    if not state:
        return []
    ticked = [state["senses"][i] for i in state["ticked"]]
    if len(ticked) == 1:
        return [ticked[0]["text"]]
    return [f"{n}. ({s['pos']}) {s['text']}" if s["pos"] else f"{n}. {s['text']}" for n, s in enumerate(ticked, 1)]


def synonym_lines(state: dict) -> list[str]:
    """The synonyms as plain text, with the numbers of definition_lines."""
    if not state or state["no_synonyms"]:
        return []
    numbered = len(state["ticked"]) > 1
    return [
        f"{n + 1}. {', '.join(words)}" if numbered and n is not None else ", ".join(words)
        for n, words in synonym_groups(state)
    ]
