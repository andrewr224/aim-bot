"""Parse words: one per line, each ``<terms> [= <translation> [= <comment>]]``,
or the same with ``:`` (PLAN.md §3, §19)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .languages import LANGUAGES

_ARTICLE_RES = {
    code: re.compile(rf"^(?:{'|'.join(language.articles)})\s+(\S.*)$", re.IGNORECASE)
    for code, language in LANGUAGES.items()
}

MAX_WORDS = 50  # per message (PLAN.md §19.1)

HELP_TEXT = (
    "Send a word or phrase, optionally with its translation after = or :, and a comment "
    "after a second one. Several words go one per line:\n"
    "gato\n"
    "el gato = cat\n"
    "el gato: cat: informal\n"
    "gato :: you love them\n"
    "la alacena, la despensa = pantry\n"
    "echar de menos"
)


NOT_A_WORD = "I couldn't find a word.\n\n" + HELP_TEXT


class ParseError(ValueError):
    """The message is not a valid entry. str(error) is safe to show the user."""


@dataclass(frozen=True)
class Term:
    original: str  # as typed, article included: "la alacena"
    lookup: str  # one leading article removed: "alacena"


@dataclass(frozen=True)
class Entry:
    word: str  # the part before the first separator, as typed (trimmed): "la alacena, la despensa"
    terms: tuple[Term, ...]
    translation: str | None  # user-supplied translation, or None
    comment: str | None = None  # after the second separator, or None


def lookup_form(term: str, language: str) -> str:
    """Remove one leading article, but only if more words follow it."""
    match = _ARTICLE_RES[language].match(term)
    return match.group(1).strip() if match else term


def parse_entry(text: str, language: str) -> Entry:
    """One word. The separator is "=" if the text has one, else ":" (PLAN.md §19.2):
    the first ends the word and the second the translation; the rest is the comment."""
    separator = "=" if "=" in text else ":"
    word, translation, comment = (text.split(separator, 2) + ["", ""])[:3]
    word = word.strip()

    terms = tuple(
        Term(original=t, lookup=lookup_form(t, language))
        for t in (part.strip() for part in word.split(","))
        if t
    )
    if not terms:
        raise ParseError(NOT_A_WORD)

    return Entry(
        word=word, terms=terms, translation=translation.strip() or None, comment=comment.strip() or None
    )


def entry_text(word: str, translation: str | None, comment: str | None) -> str:
    """The line that parse_entry reads as these parts. Only the comment can hold an "=",
    since the parts come from parse_entry."""
    if comment:
        return f"{word} = {translation or ''} = {comment}"
    if translation or ":" in word:  # with a "=", a colon in the word separates nothing
        return f"{word} = {translation or ''}".rstrip()
    return word


def edit_line(word: str, translation: str | None, comment: str | None) -> str:
    """The line to copy and correct (PLAN.md §26): with ":", as the user types it, unless
    only "=" is read back as the same parts."""
    line = word
    if comment:
        line = f"{word}: {translation}: {comment}" if translation else f"{word} :: {comment}"
    elif translation:
        line = f"{word}: {translation}"
    entry = parse_entry(line, "en")  # the language only matters for the lookups
    if (entry.word, entry.translation, entry.comment) == (word, translation or None, comment or None):
        return line
    return entry_text(word, translation, comment)


@dataclass(frozen=True)
class Line:
    """One word of a message, where it is in the message, and its entry."""

    number: int  # 1-based, counting every line
    text: str  # trimmed
    position: int  # where ``text`` starts in the message, in UTF-16 code units (as Telegram counts)
    entry: Entry


@dataclass(frozen=True)
class ParsedMessage:
    """A message read as a list of words (PLAN.md §19.1)."""

    lines: list[Line]  # the words to queue: no repeats, at most MAX_WORDS
    unreadable: list[tuple[int, str]]  # (line number, text) of lines that are not a word
    rest: Line | None  # the first word left out by the limit, if any
    several: bool  # the message had more than one non-blank line


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def parse_message(text: str, language: str) -> ParsedMessage:
    """Every non-blank line is a word. Repeats are left out, a line that is not a word
    does not stop the others, and words after the MAX_WORDS-th are not taken."""
    lines: list[Line] = []
    unreadable: list[tuple[int, str]] = []
    seen: set[str] = set()
    rest = None
    filled = 0  # non-blank lines
    offset = 0  # where the current raw line starts in ``text``
    for number, raw in enumerate(text.split("\n"), start=1):
        start, line_text = offset, raw.strip()
        offset += len(raw) + 1
        if not line_text:
            continue
        filled += 1
        if line_text in seen:
            continue
        try:
            entry = parse_entry(line_text, language)
        except ParseError:
            unreadable.append((number, line_text))
            continue
        line = Line(number, line_text, utf16_length(text[: start + raw.index(line_text)]), entry)
        if len(lines) == MAX_WORDS:
            rest = line  # the user sends the rest again from here
            break
        seen.add(line_text)
        lines.append(line)
    return ParsedMessage(lines, unreadable, rest, filled > 1)


def slugify(text: str, max_len: int = 40) -> str:
    """ASCII file-name part: 'la alacena' -> 'la-alacena', 'año' -> 'ano'."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "word"
