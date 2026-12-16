"""Parse one entry: ``<spanish terms> [= <english>]`` (PLAN.md §3)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

ARTICLES = ("el", "la", "los", "las", "un", "una", "unos", "unas", "lo")
_ARTICLE_RE = re.compile(rf"^(?:{'|'.join(ARTICLES)})\s+(\S.*)$", re.IGNORECASE)

HELP_TEXT = (
    "Send one Spanish word or phrase per message, optionally with its English:\n"
    "gato\n"
    "el gato = cat\n"
    "la alacena, la despensa = pantry\n"
    "echar de menos"
)


class ParseError(ValueError):
    """The message is not a valid entry. str(error) is safe to show the user."""


@dataclass(frozen=True)
class Term:
    original: str  # as typed, article included: "la alacena"
    lookup: str  # one leading article removed: "alacena"


@dataclass(frozen=True)
class Entry:
    word: str  # the Spanish part exactly as typed (trimmed): "la alacena, la despensa"
    terms: tuple[Term, ...]
    english: str | None  # user-supplied translation, or None


def lookup_form(term: str) -> str:
    """Remove one leading article, but only if more words follow it."""
    match = _ARTICLE_RE.match(term)
    return match.group(1).strip() if match else term


def parse_entry(text: str) -> Entry:
    spanish, sep, english = text.partition("=")
    spanish = spanish.strip()
    english_text = english.strip() if sep else ""

    terms = tuple(
        Term(original=t, lookup=lookup_form(t))
        for t in (part.strip() for part in spanish.split(","))
        if t
    )
    if not terms:
        raise ParseError("I couldn't find a Spanish word.\n\n" + HELP_TEXT)

    return Entry(word=spanish, terms=terms, english=english_text or None)


def slugify(text: str, max_len: int = 40) -> str:
    """ASCII file-name part: 'la alacena' -> 'la-alacena', 'año' -> 'ano'."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "word"
