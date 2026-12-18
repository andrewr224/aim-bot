import pytest

from anki_bot.parser import Entry, ParseError, Term, lookup_form, parse_entry, slugify


def test_single_word():
    assert parse_entry("gato", "es") == Entry(
        word="gato", terms=(Term("gato", "gato"),), translation=None
    )


def test_article_and_english():
    assert parse_entry("el gato = cat", "es") == Entry(
        word="el gato", terms=(Term("el gato", "gato"),), translation="cat"
    )


def test_several_terms_keep_word_as_typed():
    entry = parse_entry("la alacena, la despensa = pantry", "es")
    assert entry.word == "la alacena, la despensa"
    assert entry.terms == (
        Term("la alacena", "alacena"),
        Term("la despensa", "despensa"),
    )
    assert entry.translation == "pantry"


def test_phrase_without_article():
    entry = parse_entry("echar de menos", "es")
    assert entry.terms == (Term("echar de menos", "echar de menos"),)
    assert entry.translation is None


def test_splits_on_first_equals_only():
    entry = parse_entry("igual = equal = same", "es")
    assert entry.word == "igual"
    assert entry.translation == "equal = same"


def test_trims_whitespace():
    entry = parse_entry("   los   perros  ,  un gato   =   dogs  ", "es")
    assert entry.word == "los   perros  ,  un gato"
    assert entry.terms == (Term("los   perros", "perros"), Term("un gato", "gato"))
    assert entry.translation == "dogs"


def test_empty_english_is_none():
    assert parse_entry("gato =", "es").translation is None
    assert parse_entry("gato =   ", "es").translation is None


def test_empty_terms_between_commas_are_dropped():
    assert parse_entry("gato, , perro,", "es").terms == (
        Term("gato", "gato"),
        Term("perro", "perro"),
    )


@pytest.mark.parametrize("text", ["", "   ", "= cat", " , = cat", ","])
def test_empty_spanish_is_rejected(text):
    with pytest.raises(ParseError):
        parse_entry(text, "es")


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("el gato", "gato"),
        ("La Casa", "Casa"),
        ("LOS perros", "perros"),
        ("las mesas", "mesas"),
        ("un libro", "libro"),
        ("una silla", "silla"),
        ("unos días", "días"),
        ("unas cosas", "cosas"),
        ("lo bueno", "bueno"),
        ("la", "la"),  # article alone stays
        ("el el gato", "el gato"),  # only one article removed
        ("elefante", "elefante"),  # not an article prefix
        ("lobo", "lobo"),
        ("la mano derecha", "mano derecha"),
    ],
)
def test_lookup_form(term, expected):
    assert lookup_form(term, "es") == expected


@pytest.mark.parametrize(
    ("text", "slug"),
    [("alacena", "alacena"), ("echar de menos", "echar-de-menos"), ("año", "ano"), ("¿qué?", "que"), ("¡!", "word")],
)
def test_slugify(text, slug):
    assert slugify(text) == slug


@pytest.mark.parametrize("language, term, expected", [
    ("pt", "o gato", "gato"), ("pt", "umas casas", "casas"), ("pt", "el gato", "el gato"),
    ("en", "to miss", "miss"), ("en", "the cat", "cat"), ("en", "an apple", "apple"), ("en", "to", "to"),
])
def test_articles_per_language(language, term, expected):
    assert lookup_form(term, language) == expected
