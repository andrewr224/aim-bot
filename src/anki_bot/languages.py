"""What differs between the languages a deck can hold (PLAN.md §16.6)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Language:
    code: str  # ISO 639-1; also Forvo's code and the key of the speaker ratings
    name: str
    flag: str
    articles: tuple[str, ...]  # one is dropped from the front of a term before lookups
    deepl_source: str
    countries: tuple[str, ...]  # common speaker countries, as Forvo spells them


LANGUAGES = {
    language.code: language
    for language in (
        Language(
            "es", "Spanish", "🇪🇸",
            ("el", "la", "los", "las", "un", "una", "unos", "unas", "lo"),
            "ES", ("Argentina", "Spain", "Mexico", "Chile", "Colombia"),
        ),
        Language(
            "pt", "Portuguese", "🇵🇹",
            ("o", "a", "os", "as", "um", "uma", "uns", "umas"),
            "PT", ("Brazil", "Portugal"),
        ),
        Language(
            "en", "English", "🇬🇧",
            ("the", "a", "an", "to"),  # "to miss" is looked up as "miss"
            "EN", ("United Kingdom", "United States", "Canada", "Australia"),
        ),
    )
}

# DeepL target languages to choose from, with the names /setup shows.
TARGETS = (
    ("EN-US", "English (American)"),
    ("EN-GB", "English (British)"),
    ("ES", "Spanish"),
    ("ES-419", "Spanish (Latin American)"),
    ("PT-BR", "Portuguese (Brazilian)"),
    ("PT-PT", "Portuguese (European)"),
    ("UK", "Ukrainian"),
)
