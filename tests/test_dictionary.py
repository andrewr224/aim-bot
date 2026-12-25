"""Definitions and synonyms for English (PLAN.md §20). The answers in tests/dictionary/ are
real ones from freedictionaryapi.com (Wiktionary, CC BY-SA 4.0), without quotes and examples."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
import respx

from anki_bot import dictionary as d
from anki_bot import net
from anki_bot.bot import on_add, on_meaning, on_meaning_word, on_text, process
from anki_bot.decks import DeckConfig
from anki_bot.parser import parse_entry
from anki_bot.pipeline import note_fields, nothing_to_approve
from anki_bot.setup import suggest_roles
from anki_bot.store import Deck, JobStore, State
from anki_bot.views import choice_message
from deck_helpers import DECK, ENGLISH
from test_bot import FakeBot, anyio_backend, real_pipeline, tap  # noqa: F401

pytestmark = pytest.mark.anyio

ANSWERS = Path(__file__).parent / "dictionary"
# The user's kind of card: everything on the back.
SHARED = Deck(1, DeckConfig("British English", "Basic", "en", {
    "Front": ["word"], "Back": ["audio", "definition", "synonyms"],
}), None)
SEPARATE = Deck(1, replace(SHARED.config, fields={"Word": ["word"], "Def": ["definition"], "Syn": ["synonyms"]}), None)


@pytest.fixture
def wiktionary():
    """Serves the saved answers; ``asked`` lists the words requested."""
    asked = []

    def answer(request):
        word = unquote(request.url.raw_path.decode().rsplit("/", 1)[1])
        asked.append(word)
        path = ANSWERS / f"{word.replace(' ', '_')}.json"
        if path.name not in {p.name for p in ANSWERS.iterdir()}:
            return httpx.Response(200, json={"word": word, "entries": []})
        return httpx.Response(200, json=json.loads(path.read_text()))

    with respx.mock(assert_all_called=False) as router:
        router.get(url__startswith=d.URL).mock(side_effect=answer)
        yield asked


async def look_up(word, article=""):
    async with net.new_client() as client:
        return await d.look_up(client, word, article)


# --- the lookup (§20.1) ---


async def test_meanings_in_order_without_grammar_labels(wiktionary):
    state = await look_up("miss", "to")
    assert [s["text"] for s in state["senses"][:3]] == [
        "To fail to hit, catch, grasp, etc.", "To avoid hitting.", "To fail to achieve or attain.",
    ]
    assert state["senses"][5]["text"].startswith("To become aware of the loss")
    assert state["ticked"] == [0] and len(d.shown(state)) == 4 and d.has_more(state)
    assert not any("Hurt or harm" in s["text"] for s in state["senses"])  # obsolete


async def test_article_puts_its_part_of_speech_first(wiktionary):
    assert (await look_up("miss", "a"))["senses"][0]["text"] == "A failure to physically hit."
    assert (await look_up("run"))["senses"][0]["pos"] == "verb"
    assert (await look_up("run", "the"))["senses"][0]["pos"] == "noun"


async def test_obsolete_senses_are_dropped(wiktionary):
    state = await look_up("cupboard")
    assert state["senses"][0]["text"].startswith("A cabinet, closet")
    assert state["senses"][1]["text"] == "(UK, Western Pennsylvania) A closet for storing coats."
    assert d.synonym_lines(state) == ["sideboard, pantry, larder"]  # from the entry


def test_obsolete_senses_stay_if_there_is_nothing_else():
    old = {"definition": "(obsolete) A path. [14th–18th c.]", "tags": ["obsolete"]}
    assert [s["text"] for s in d._senses([{"partOfSpeech": "noun", "senses": [old]}])] == ["(obsolete) A path."]


@pytest.mark.parametrize(("word", "target"), [("went", "go"), ("colour", "color")])
async def test_a_form_of_another_word_shows_that_word(wiktionary, word, target):
    state = await look_up(word)
    assert (state["word"], state["found_as"]) == (word, target)
    assert wiktionary == [word, target] and len(state["senses"]) > 4


@pytest.mark.parametrize(("text", "target"), [
    ("simple past and past participle of bring", "bring"),
    ("(nonstandard) past participle of go", "go"),
    ("comparative degree of good and well", "good"),
    ("Alternative spelling of Miss when used as a term of address.", "Miss"),
    ("plural of give-and-take: more than one", "give-and-take"),
    ("Alternative form of Ph.D..", "Ph.D."),
    ("Alternative form of e.g.", "e.g."),
    ("Alternative spelling of approx..", "approx."),
    ("Any of various forms of wrestling.", None),
    ("High degree of skill", None),
    ("The past of a country.", None),
    ("To take the form of something", None),
])
def test_pointer_targets(text, target):
    found = d._target([{"text": text}])
    assert found == target


def test_short_forms_of_several_things_are_not_followed():
    def target(*texts):
        return d._target([{"text": t} for t in texts])

    assert target("Initialism of moving average.", "Initialism of Master of Arts.") is None
    assert target("Abbreviation of television.", "Abbreviation of television.") == "television"
    assert target("plural of leaf", "third-person singular simple present indicative of leave") == "leaf"


@respx.mock
async def test_failed_second_lookup_keeps_the_first():
    respx.get(d.URL + "went").respond(json=json.loads((ANSWERS / "went.json").read_text()))
    respx.get(d.URL + "go").mock(side_effect=httpx.ReadTimeout("slow"))
    state = await look_up("went")
    assert state["found_as"] == "went" and state["senses"][0]["text"] == "simple past of go"


@respx.mock
async def test_proper_nouns_and_headings():
    respx.get(url__startswith=d.URL).respond(json={"entries": [
        {"partOfSpeech": "verb", "senses": [{"definition": "To shine."}]},
        {"partOfSpeech": "name", "senses": [{"definition": "Terms relating to stars."}, {"definition": "The star."}]},
        {"partOfSpeech": "noun", "senses": [{"definition": "A sunday."}]},
    ]})
    state = await look_up("Sun", "the")
    assert [s["pos"] for s in state["senses"]] == ["proper noun", "proper noun", "noun", "verb"]
    assert state["ticked"] == [1]


async def test_case_phrases_and_unknown_words(wiktionary):
    assert (await look_up("Run"))["found_as"] == "run" and wiktionary == ["Run", "run"]
    state = await look_up("take the mickey")
    assert state["senses"][0]["text"].startswith("(UK, Ireland, Commonwealth, slang) To ridicule")
    assert d.synonym_lines(state) == ["take the piss, befool, chaff"]  # at most 3
    state = await look_up("zzxqv")
    assert state["senses"] == [] and state["ticked"] == [] and state["error"] is None


async def test_the_word_is_not_its_own_synonym(wiktionary):
    state = await look_up("run")
    assert all("run" not in s["synonyms"] + s["entry_synonyms"] for s in state["senses"])
    assert d._clean_synonyms(["Boy", "boy", "and Thesaurus:girl", "offspring and Thesaurus:son",
                               "mul:☉", "taxonomic names: Canis", "panther[Panthera"], set()) == [
        "Boy", "offspring", "panther",
    ]


@pytest.mark.parametrize(("reply", "message"), [
    ({"side_effect": httpx.ReadTimeout("slow")}, "in time"),
    ({"side_effect": httpx.ConnectError("down")}, "could not be reached"),
    ({"return_value": httpx.Response(429, headers={"Retry-After": "3600"})}, "too many"),
    ({"return_value": httpx.Response(403)}, "HTTP 403"),
    ({"return_value": httpx.Response(200, text="<html>")}, "could not be read"),
    ({"return_value": httpx.Response(200, json={"entries": ["?"]})}, "could not be read"),
])
@respx.mock
async def test_failures(reply, message):
    respx.get(url__startswith=d.URL).mock(**reply)
    with pytest.raises(d.DictionaryError, match=message):
        await look_up("miss")


# --- the note (§20.4) ---


def state_of(*senses, ticked=(0,), entry=()):
    return {
        "word": "w", "found_as": "w", "error": None, "shown": 4, "no_synonyms": False, "ticked": list(ticked),
        "senses": [{"pos": p, "text": t, "synonyms": list(s), "entry_synonyms": list(entry)} for p, t, s in senses],
    }


def test_note_lines():
    senses = [("verb", "A", ["x", "y"]), ("noun", "B", []), ("noun", "C", ["z"])]
    assert (d.definition_lines(state_of(*senses)), d.synonym_lines(state_of(*senses))) == (["A"], ["x, y"])
    state = state_of(*senses, ticked=(1, 2))
    assert d.definition_lines(state) == ["1. (noun) B", "2. (noun) C"]
    assert d.synonym_lines(state) == ["2. z"]  # the note's numbers; B has none
    assert d.synonym_lines(d.toggle_synonyms(state)) == []
    state = state_of(*senses, ticked=())
    assert d.definition_lines(state) == d.synonym_lines(state) == []
    assert d.synonym_lines(state_of(("noun", "B", []), ("noun", "D", []), ticked=(0, 1), entry=["e"])) == ["e"]


def meaning_job(p, state, deck=SHARED, text="to miss"):
    job = p.store.create(1, 2, text, parse_entry(text, "en"), deck)
    return p.store.update(job.id, meanings=state, state=State.ENRICHED)


def test_shared_and_separate_fields(real_pipeline):  # noqa: F811
    state = state_of(("verb", "A < B & C", ["x"]), ("noun", "D", ["y"]), ticked=(0, 1))
    job = meaning_job(real_pipeline, state)
    assert note_fields(job, None, ["m.mp3"]) == {
        "Front": "to miss",
        "Back": "[sound:m.mp3]<br>1. (verb) A &lt; B &amp; C<br>2. (noun) D<br>1. x<br>2. y",
    }
    assert note_fields(job, None, [])["Back"].startswith("1. (verb)")  # no empty first line
    job = meaning_job(real_pipeline, state, SEPARATE)
    assert note_fields(job, None) == {
        "Word": "to miss", "Def": "1. (verb) A &lt; B &amp; C<br>2. (noun) D", "Syn": "1. x<br>2. y",
    }
    assert not nothing_to_approve(job)


# --- fetching ---


async def test_only_english_decks_with_the_roles_ask(real_pipeline, wiktionary):  # noqa: F811
    p = real_pipeline
    spanish = Deck(1, replace(DECK.config, fields={"Word": ["word"], "Def": ["definition"]}), None)
    async with net.new_client() as p.http:
        for deck, language in ((spanish, "es"), (Deck(1, ENGLISH, None), "en")):
            job = await p.enrich(p.store.create(1, 2, "miss", parse_entry("miss", language), deck))
            assert job.meanings == {}
        assert wiktionary == ["miss"]  # the English deck's base form (§23); the Spanish one asks elsewhere
        wiktionary.clear()
        # Only the first term, with its article's part of speech first.
        entry = parse_entry("a miss, a run", "en")
        job = await p.enrich(p.store.create(1, 2, "a miss, a run", entry, SHARED))
    assert wiktionary == ["miss"]
    assert job.state is State.ENRICHED and job.meanings["senses"][0]["pos"] == "noun"


@respx.mock
async def test_failed_lookup_does_not_fail_the_word(real_pipeline):  # noqa: F811
    p = real_pipeline
    respx.get(url__startswith=d.URL).mock(side_effect=httpx.ReadTimeout("slow"))
    async with net.new_client() as p.http:
        job = await p.enrich(p.store.create(1, 2, "miss", parse_entry("miss", "en"), SHARED))
    assert job.state is State.ENRICHED
    text, markup = choice_message(job)
    assert "⚠️ No meanings: the dictionary did not answer in time" in text
    assert labels(markup) == [["📖 Other word…"], ["✏️ Edit word"], ["✅ Add", "✖️ Cancel"]]
    assert note_fields(job, None)["Back"] == ""


# --- in Telegram (§20.3) ---


def labels(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


def ctx(bot, p):
    return SimpleNamespace(bot=bot, bot_data={"pipeline": p})


async def shown_miss(p, bot):
    job = meaning_job(p, await look_up("miss", "to"))
    await process(bot, p, job)
    return p.store.get(job.id)


async def test_ticking_meanings_until_the_note(real_pipeline, wiktionary):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_miss(p, bot)
    _, args, kwargs = bot.calls[-1]
    assert "📖 <b>miss</b>\n✓ 1 · verb · To fail to hit, catch, grasp, etc.\n2 · verb · To avoid hitting." in args[1]
    assert "Synonyms: none" in args[1]
    assert labels(kwargs["reply_markup"]) == [
        ["✓ 1", "2", "3", "4"], ["🔄 More meanings", "📖 Other word…"], ["✏️ Edit word"], ["✅ Add", "✖️ Cancel"],
    ]

    async def press(data):
        update, answers = tap(data)
        await on_meaning(update, ctx(bot, p))
        return answers

    await press(f"mmore:{job.id}")
    for number in (6, 4, 1):  # in any order; 1 is unticked
        answers = await press(f"mean:{job.id}:{number}")
    assert labels(answers[-1][2])[:2] == [["1", "2", "3", "✓ 4"], ["5", "✓ 6", "7", "8"]]

    # A restart: another store on the same file.
    p.store.close()
    p.store = JobStore(p.settings.db_path)
    lines = note_fields(p.store.get(job.id), None)["Back"].split("<br>")
    assert lines[0] == "1. (verb) To fail to experience, attend, partake, take advantage of, etc."
    assert lines[1].startswith("2. (verb) To become aware of the loss") and lines[1].endswith("or something.")

    async def try_add(job_id):
        return p.store.update(job_id, state=State.ADDED)

    p.try_add = try_add
    await on_add(tap(f"add:{job.id}")[0], ctx(bot, p))
    before = p.store.get(job.id).meanings
    assert (await press(f"mean:{job.id}:2"))[0] == "This one is already handled."
    assert p.store.get(job.id).meanings == before


async def test_no_synonyms_switch(real_pipeline, wiktionary):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = meaning_job(p, await look_up("cupboard"), text="cupboard")
    await process(bot, p, job)
    for shown, saved in (("Synonyms: left out", False), ("Synonyms: sideboard, pantry, larder", True)):
        update, answers = tap(f"msyn:{job.id}")
        await on_meaning(update, ctx(bot, p))
        assert shown in answers[-1][1]
        assert ("larder" in note_fields(p.store.get(job.id), None)["Back"]) is saved
        assert any("🚫 No synonyms" in label for row in labels(answers[-1][2]) for label in row)


async def test_other_word(real_pipeline, wiktionary):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_miss(p, bot)

    async def ask(word):
        await on_meaning_word(tap(f"mword:{job.id}")[0], ctx(bot, p))
        prompt = SimpleNamespace(message_id=bot.next_id, forum_topic_created=None)
        assert p.store.find_prompt(prompt.message_id)[1] == "meaning_word"
        message = SimpleNamespace(text=word, reply_to_message=prompt, message_id=900, chat_id=1)
        await on_text(SimpleNamespace(effective_message=message), ctx(bot, p))
        assert p.store.open_prompts(job.id) == []

    async with net.new_client() as p.http:
        await ask("take  the mickey")  # squeezed
        assert p.store.get(job.id).meanings["word"] == "take the mickey"
        found = await p._look_up(job, "can’t  zz")
        assert found["word"] == "can't zz"
        p.set_meanings(job, job.meanings)
        await ask("zzxqv")
        assert bot.sent[-1] == ("send_message", "“zzxqv” was not found in Wiktionary.")
        assert p.store.get(job.id).meanings["word"] == "miss"
        await ask("colour")
    updated = p.store.get(job.id)
    text, _ = choice_message(updated)
    assert "📖 <b>colour</b> → <i>color</i>" in text and not p.busy
    assert updated.picker_message_id != job.picker_message_id


async def test_every_meaning_shown_fits_telegram(real_pipeline, wiktionary):  # noqa: F811
    state = await look_up("run")
    while d.has_more(state):
        state = d.more(state)
    assert len(d.shown(state)) == d.MAX_SHOWN and d.more(state) is None
    state["ticked"] = list(range(d.MAX_SHOWN))
    deck = Deck(1, replace(SHARED.config, fields={**SHARED.config.fields, "Extra": ["comment"]}), None)
    text, markup = choice_message(meaning_job(real_pipeline, state, deck, "run = = " + "long " * 500))
    assert len(text) < 4000 and sum(map(len, markup.inline_keyboard)) < 70


def test_database_from_before_meanings(tmp_path):
    path = tmp_path / "bot.db"
    store = JobStore(path)
    job = store.create(1, 2, "gato", parse_entry("gato", "es"), DECK)
    store._db.execute("ALTER TABLE jobs DROP COLUMN meanings_json")
    store.close()
    store = JobStore(path)
    assert store.get(job.id).meanings == {}
    store.close()


# --- /setup (§20.2) ---


def test_setup_offers_the_roles_only_for_english():
    from anki_bot.setup import Session, step_view

    names = ["Word", "Meaning", "Definition", "Synonyms"]
    session = Session(1, step="fields", note_type="T", language="en", field_names=names, fields=suggest_roles(names, []))
    assert session.config().fields == {
        "Word": ["word"], "Meaning": ["translation"], "Definition": ["definition"], "Synonyms": ["synonyms"],
    }
    assert ["✓ Definition", "Synonyms"] in labels(step_view(session)[1])
    session.language = "es"
    assert session.config().fields == {"Word": ["word"], "Meaning": ["translation"]}
    assert not any("Definition" in row for row in labels(step_view(session)[1]))
    session.language, session.field_names = "en", [f"F{i}" for i in range(40)]
    assert sum(map(len, step_view(session)[1].inline_keyboard)) <= 100
