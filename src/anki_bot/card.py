"""Reading and editing the fields of a card that is already in Anki (PLAN.md §28).

Pure functions on field HTML. Cards made by hand hold pictures next to a translation, or
audio next to the word, so an edit touches only the piece that changed and leaves the rest
of the field exactly as it was.
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import unquote

from .decks import DeckConfig

Fields = dict[str, str]

IMAGE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
SOUND = re.compile(r"\[sound:([^\]]+)\]")
_SRC = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.IGNORECASE)
_MEDIA = re.compile(rf"{IMAGE.pattern}|\[sound:[^\]]+\]", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
# Where a new line starts; kept by the split, so that joining gives the same text back.
_BREAK = re.compile(r"(<br\s*/?>|</?(?:div|p|table|tbody|tr|td|ul|ol|li)\b[^>]*>)", re.IGNORECASE)
_AFTER_REMOVED = r"(?:\s|&nbsp;)*(?:<br\s*/?>)?"  # a removed picture takes its line break with it
AUDIO_TYPES = ("mp3", "ogg", "oga", "opus", "wav", "m4a", "flac", "aac", "3gp")


def text_of(field_html: str) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", _MEDIA.sub(" ", field_html))).split())


def is_blank(field_html: str) -> bool:
    return not text_of(field_html) and not _MEDIA.search(field_html)


def pictures(fields: Fields, deck: DeckConfig) -> list[dict[str, Any]]:
    """Every picture in the fields the deck fills: {"field", "index", "src"}, ``index``
    counting the pictures of its field. ``src`` is None for one that is not a file in Anki."""
    names = [n for n, roles in deck.fields.items() if roles and set(roles) != {"comment"}]
    found = []
    # The picture field first, since its pictures are the ones the bot adds to.
    for name in sorted(names, key=lambda n: "picture" not in deck.fields[n]):
        for index, tag in enumerate(IMAGE.findall(fields.get(name, ""))):
            match = _SRC.search(tag)
            src = html.unescape(next((g for g in match.groups() if g is not None), "")) if match else ""
            local = src and not re.match(r"(?:[a-z][a-z0-9+.-]*:|//)", src, re.IGNORECASE)
            found.append({"field": name, "index": index, "src": src if local else None})
    return found


def sounds(fields: Fields, deck: DeckConfig) -> list[dict[str, Any]]:
    """The recordings of the word: in its audio fields, or next to the word itself. One in
    a translation is of another language, so it is left alone."""
    names = dict.fromkeys([*deck.fields_with("audio"), *deck.fields_with("word")])
    return [
        {"field": name, "index": index, "src": html.unescape(src)}
        for name in names
        for index, src in enumerate(SOUND.findall(fields.get(name, "")))
        if src.rsplit(".", 1)[-1].lower() in AUDIO_TYPES
    ]


def file_names(src: str) -> list[str]:
    """The names a picture's file can have: Anki may write a space as %20."""
    return list(dict.fromkeys([src, unquote(src)]))


def translation_field(deck: DeckConfig) -> str | None:
    """The field whose translation can be changed. In one shared with the word, there is no
    telling which line is which."""
    return next((n for n in deck.fields_with("translation") if "word" not in deck.fields[n]), None)


def translation(fields: Fields, deck: DeckConfig) -> str | None:
    """The first line with text in the translation field, or None."""
    name = translation_field(deck)
    lines = _BREAK.split(fields.get(name, "")) if name else []
    return next((text for text in map(text_of, lines) if text), None)


def set_translation(field_html: str, new: str) -> str:
    """Replace the first line with text; pictures in it, and all other lines, stay."""
    text = html.escape(new, quote=False)
    parts = _BREAK.split(field_html)
    for i, part in enumerate(parts):
        if not text_of(part):
            continue
        media = "".join(m.group() for m in _MEDIA.finditer(part))
        first = _MEDIA.search(part)
        media_first = first is not None and not text_of(part[: first.start()])
        parts[i] = " ".join(p for p in ((media, text) if media_first else (text, media)) if p)
        return "".join(parts)
    return text if is_blank(field_html) else f"{field_html}<br>{text}"


def add_line(field_html: str, line: str) -> str:
    """Add a comment below what is there, unless it is there already."""
    if line in (text_of(part) for part in _BREAK.split(field_html)):
        return field_html
    text = html.escape(line, quote=False)
    return text if is_blank(field_html) else f"{field_html}<br>{text}"


def add_media(field_html: str, tags: list[str], kind: re.Pattern) -> str:
    """Put ``tags`` after the last one of the same kind, or at the end."""
    if not tags:
        return field_html
    new = " ".join(tags)
    if is_blank(field_html):
        return new
    end = max((m.end() for m in kind.finditer(field_html)), default=len(field_html))
    return f"{field_html[:end]} {new}{field_html[end:]}"


def change_media(field_html: str, kind: re.Pattern, changes: dict[int, str | None]) -> str:
    """Replace the n-th picture or recording with other HTML, or remove it (None)."""
    count = -1

    def change(match: re.Match) -> str:
        nonlocal count
        count += 1
        if count not in changes:
            return match.group()
        new = changes[count]
        return "" if new is None else new + match.group()[len(match.group("item")):]

    return re.sub(rf"(?P<item>{kind.pattern}){_AFTER_REMOVED}", change, field_html, flags=re.IGNORECASE)


def image_tag(name: str) -> str:
    return f'<img src="{html.escape(name)}">'


def rewrite(
    fields: Fields,
    deck: DeckConfig,
    *,
    image_changes: dict[tuple[str, int], str | None],
    sound_changes: dict[tuple[str, int], str | None],
    new_images: list[str],
    new_sounds: list[str],
    new_translation: str | None,
    comment: str | None,
) -> Fields:
    """The fields that change, with their new HTML. The changes map (field, index) to the
    file that takes its place, or None to remove it. ``new_translation`` None keeps it."""
    new = dict(fields)
    for kind, changes, tag in (
        (IMAGE, image_changes, image_tag), (SOUND, sound_changes, lambda name: f"[sound:{name}]"),
    ):
        for name in {field for field, _ in changes}:
            mine = {i: tag(f) if f else None for (field, i), f in changes.items() if field == name}
            new[name] = change_media(new[name], kind, mine)
    for role, kind, tags in (
        ("picture", IMAGE, [image_tag(f) for f in new_images]),
        ("audio", SOUND, [f"[sound:{f}]" for f in new_sounds]),
    ):
        for name in deck.fields_with(role) if tags else []:
            new[name] = add_media(new.get(name, ""), tags, kind)
    target = translation_field(deck)
    if new_translation and target:
        new[target] = set_translation(new.get(target, ""), new_translation)
    for name in deck.fields_with("comment") if comment else []:
        new[name] = add_line(new.get(name, ""), comment)
    return {name: value for name, value in new.items() if value != fields.get(name, "")}
