"""The settings of one managed deck (PLAN.md §16.2).

What a note gets follows from the roles of its note type's fields: a step whose
role no field has (Forvo, DeepL, pictures) is skipped for that deck.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from .config import Settings
from .languages import LANGUAGES, Language

# Definition and synonyms come last: in a shared field they start on their own line.
ROLES = ("word", "translation", "audio", "picture", "comment", "definition", "synonyms")
ENGLISH_ROLES = ("definition", "synonyms")  # only for decks with English words (§20.2)
V1_ROLES = ("word", "translation", "audio", "picture")  # the ones .env could set (FIELD_*)


def roles_for(language: str) -> tuple[str, ...]:
    """The roles a field can have in a deck with words in ``language``."""
    return ROLES if language == "en" else tuple(r for r in ROLES if r not in ENGLISH_ROLES)


@dataclass(frozen=True)
class DeckConfig:
    deck: str  # the Anki deck
    note_type: str  # the note type new notes get
    language: str  # of the words: "es", "pt" or "en"
    fields: dict[str, list[str]]  # field name → roles; fields left out are never written
    translate_to: str = "EN-US"  # DeepL target code
    forvo_country: str | None = None  # preferred speakers; None = best rated
    # Word fields of the other note types in the deck, searched for duplicates as well.
    other_word_fields: tuple[str, ...] = ()

    @property
    def lang(self) -> Language:
        return LANGUAGES[self.language]

    def has(self, role: str) -> bool:
        return any(role in roles for roles in self.fields.values())

    def fields_with(self, role: str) -> list[str]:
        return [name for name, roles in self.fields.items() if role in roles]

    @property
    def needs_dictionary(self) -> bool:
        return self.language == "en" and any(self.has(role) for role in ENGLISH_ROLES)

    @property
    def word_fields(self) -> list[str]:
        """Every field to look for an existing word in, without repeats."""
        return list(dict.fromkeys([*self.fields_with("word"), *self.other_word_fields]))

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> DeckConfig:
        values = json.loads(text)
        values["other_word_fields"] = tuple(values["other_word_fields"])
        return cls(**values)

    @classmethod
    def from_settings(cls, settings: Settings) -> DeckConfig | None:
        """The single deck of version 1, from the old ANKI_* and FIELD_* variables."""
        if settings.anki_deck is None:
            return None
        fields: dict[str, list[str]] = {}
        for role in V1_ROLES:
            fields.setdefault(getattr(settings, f"field_{role}"), []).append(role)
        return cls(
            deck=settings.anki_deck,
            note_type=settings.anki_note_type,
            language="es",
            fields=fields,
            forvo_country=settings.forvo_preferred_country,
        )
