"""Parse one entry: ``<terms> [= <translation>]`` (PLAN.md §3)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .languages import LANGUAGES

_ARTICLE_RES = {
    code: re.compile(rf"^(?:{'|'.join(language.articles)})\s+(\S.*)$", re.IGNORECASE)
    for code, language in LANGUAGES.items()
}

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
    word: str  # the part before "=" exactly as typed (trimmed): "la alacena, la despensa"
    terms: tuple[Term, ...]
    translation: str | None  # user-supplied translation, or None


def lookup_form(term: str, language: str) -> str:
    """Remove one leading article, but only if more words follow it."""
    match = _ARTICLE_RES[language].match(term)
    return match.group(1).strip() if match else term


def parse_entry(text: str, language: str) -> Entry:
    word, _, translation = text.partition("=")
    word = word.strip()

    terms = tuple(
        Term(original=t, lookup=lookup_form(t, language))
        for t in (part.strip() for part in word.split(","))
        if t
    )
    if not terms:
        raise ParseError("I couldn't find a Spanish word.\n\n" + HELP_TEXT)

    return Entry(word=word, terms=terms, translation=translation.strip() or None)


def slugify(text: str, max_len: int = 40) -> str:
    """ASCII file-name part: 'la alacena' -> 'la-alacena', 'año' -> 'ano'."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "word"
