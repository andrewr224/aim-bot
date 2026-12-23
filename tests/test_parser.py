import pytest

from anki_bot.parser import Entry, ParseError, Term, lookup_form, parse_entry, parse_message, slugify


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


@pytest.mark.parametrize("text, word, translation, comment", [
    # PLAN.md §19.2
    ("el gato = cat", "el gato", "cat", None),
    ("el gato: cat", "el gato", "cat", None),
    ("gato", "gato", None, None),
    ("gato:", "gato", None, None),
    ("son las 3:00 = it's three", "son las 3:00", "it's three", None),
    ("son las 3:00 =", "son las 3:00", None, None),
    ("el gato = cat: the animal", "el gato", "cat: the animal", None),
    ("gato: cat = feline", "gato: cat", "feline", None),  # the accepted downside
    ("gato:cat", "gato", "cat", None),
    ("gato : cat", "gato", "cat", None),
    ("la alacena, la despensa: pantry", "la alacena, la despensa", "pantry", None),
    # §19.3
    ("el gato = cat = informal", "el gato", "cat", "informal"),
    ("el gato: cat: informal", "el gato", "cat", "informal"),
    ("gato :: you love them", "gato", None, "you love them"),
    ("gato == you love them", "gato", None, "you love them"),
    ("gato : : you love them", "gato", None, "you love them"),
    ("gato ::x", "gato", None, "x"),
    ("el gato: cat: the animal", "el gato", "cat", "the animal"),
    ("son las 3:00 = it's three = on the clock", "son las 3:00", "it's three", "on the clock"),
    ("gato = cat = note: a = b", "gato", "cat", "note: a = b"),
    ("¿Cómo está (usted)? = How are you? (formal)", "¿Cómo está (usted)?", "How are you? (formal)", None),
    ("gato = cat =", "gato", "cat", None),
    ("gato = cat: the animal = you love them", "gato", "cat: the animal", "you love them"),
])
def test_separators_and_comment(text, word, translation, comment):
    entry = parse_entry(text, "es")
    assert (entry.word, entry.translation, entry.comment) == (word, translation, comment)


@pytest.mark.parametrize("text", [": cat", ":: you love them", "= cat = x"])
def test_no_word_is_rejected(text):
    with pytest.raises(ParseError):
        parse_entry(text, "es")


def test_a_list_one_word_per_line():
    text = "gato = cat\n\n  perro: dog  \n= cat\ngato = cat\nla mesa"
    parsed = parse_message(text, "es")
    assert [(l.number, l.text) for l in parsed.lines] == [(1, "gato = cat"), (3, "perro: dog"), (6, "la mesa")]
    assert parsed.unreadable == [(4, "= cat")]
    assert parsed.rest is None and parsed.several
    # Positions in UTF-16, as Telegram counts them: "ñ" is 1 unit, an emoji 2.
    for line in parsed.lines:
        assert text.encode("utf-16-le")[2 * line.position:].decode("utf-16-le").startswith(line.text)
    parsed = parse_message("😺 = cat\n  año = year", "es")
    assert [l.position for l in parsed.lines] == [0, 11]


def test_a_single_line_is_not_a_list():
    parsed = parse_message("  gato = cat\n\n", "es")
    assert [l.text for l in parsed.lines] == ["gato = cat"] and not parsed.several


def test_at_most_50_words():
    words = [f"palabra{n}" for n in range(1, 56)]
    parsed = parse_message("\n".join(words[:50]), "es")
    assert len(parsed.lines) == 50 and parsed.rest is None
    # Blank and unreadable lines do not count; the 51st word is where the rest starts.
    text = "\n\n".join(words[:25]) + "\n: x\n" + "\n".join(words[25:])
    parsed = parse_message(text, "es")
    assert len(parsed.lines) == 50 and parsed.lines[-1].text == "palabra50"
    assert parsed.rest.text == "palabra51" and parsed.rest.number == 76
    assert parsed.unreadable == [(50, ": x")]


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
