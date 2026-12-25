"""More translations of one word (PLAN.md §24)."""

import json
from dataclasses import replace

import httpx
import pytest
import respx

from anki_bot import dictionary, net
from anki_bot.bot import on_more_translations, on_translation
from anki_bot.parser import parse_entry
from anki_bot.pipeline import MAX_TRANSLATIONS, note_fields
from anki_bot.store import Deck, JobStore, State
from anki_bot.translate import TranslationError
from anki_bot.views import choice_message
from deck_helpers import DECK
from test_bot import FakeBot, anyio_backend, real_pipeline, tap  # noqa: F401
from test_queue import ctx

pytestmark = pytest.mark.anyio

DECK_UK = Deck(1, replace(DECK.config, language="en", translate_to="UK"), None)
SOUND = {"entries": [
    {"partOfSpeech": "adjective", "senses": [{"definition": "Healthy."}, {"definition": "Complete, solid."}]},
    {"partOfSpeech": "noun", "senses": [{"definition": "A sensation."}, {"definition": "plural of soun"}]},
    {"partOfSpeech": "verb", "senses": [{"definition": "To seem."}]},
]}
ANSWERS = {"Healthy.": "здоровий", "Complete, solid.": "Здоровий", "A sensation.": "звук", "To seem.": "звучати"}


class ByMeaning:
    """DeepL, answering by the context it gets; an exception is raised."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    async def translate(self, texts, source, target, context=None):
        self.asked.append((texts, source, target, context))
        answer = self.answers[context]
        if isinstance(answer, Exception):
            raise answer
        return [answer]


def shown(p, text="sound", translation="звук", source="DeepL", deck=DECK_UK):
    job = p.store.create(1, 2, text, parse_entry(text, deck.config.language), deck)
    return p.store.update(
        job.id, translation=translation, translation_source=source, state=State.AWAITING_CHOICE, picker_message_id=50
    )


async def ask(p, job, answers=ANSWERS, entries=SOUND):
    """Tap 🌐 More translations. Returns (the job, the tap's answers, the bot)."""
    p.translator, bot = ByMeaning(answers), FakeBot()
    update, taps = tap(f"trmore:{job.id}")
    with respx.mock:
        respx.get(url__startswith=dictionary.API).respond(json=entries)
        async with net.new_client() as p.http:
            await on_more_translations(update, ctx(bot, p))
    assert not p.busy
    return p.store.get(job.id), taps, bot


async def press(p, job, index):
    update, taps = tap(f"tr:{job.id}:{index}")
    await on_translation(update, ctx(FakeBot(), p))
    return p.store.get(job.id), taps


def rows(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


async def test_one_answer_per_meaning_without_repeats(real_pipeline):  # noqa: F811
    p = real_pipeline
    job = shown(p)
    assert ["🌐 More translations"] in rows(choice_message(job)[1])
    job, taps, bot = await ask(p, job)
    # "plural of soun" is only grammar: not asked.
    assert sorted(a[3] for a in p.translator.asked) == sorted(ANSWERS)
    assert {(tuple(a[0]), a[1], a[2]) for a in p.translator.asked} == {(("sound",), "EN", "UK")}
    assert [o["text"] for o in job.translations["options"]] == ["звук", "здоровий", "звучати"]
    assert job.translation == "звук" and taps[0] == "Looking for more translations…"
    _, text, markup = taps[-1]
    assert "🌐 <b>Translations</b>\n✓ звук\nздоровий · adjective · Healthy.\nзвучати · verb · To seem." in text
    assert ["✓ звук", "здоровий"] in rows(markup) and ["звучати"] in rows(markup)
    assert "🌐 More translations" not in str(rows(markup)) and bot.sent == []


async def test_ticked_ones_are_joined_in_the_note_and_survive_a_restart(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, _ = await ask(p, p.store.update(shown(p).id, image_query="sound"))
    job, taps = await press(p, job, 1)
    assert taps[-1][1].startswith("<b>sound</b> → звук, здоровий <i>(DeepL)</i>")
    assert note_fields(job, None)["Translation"] == "звук, здоровий"
    assert job.image_query == "sound"
    store = JobStore(p.settings.db_path)
    assert store.get(job.id).translations["ticked"] == [0, 1]
    store.close()
    job, _ = await press(p, job, 0)
    assert job.translation == "здоровий"
    job, taps = await press(p, job, 1)  # the last one stays
    assert job.translation == "здоровий" and taps == ["Tick another one first: the card needs a translation."]


async def test_own_translation_is_one_of_the_options(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, _ = await ask(p, shown(p, "sound = звук, шум", "звук, шум", "you"))
    assert [o["text"] for o in job.translations["options"]] == ["звук, шум", "здоровий", "звучати"]
    job, _ = await press(p, job, 1)
    assert (job.translation, job.translation_source) == ("звук, шум, здоровий", "you + DeepL")


async def test_no_meanings_found(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, taps, bot = await ask(p, shown(p), entries={"entries": []})
    assert bot.sent == [("send_message", "⚠️ No other translations found for “sound”.")]
    assert "🌐" not in taps[-1][1] and "🌐" not in str(rows(taps[-1][2]))  # asking again would not help
    assert job.translation == "звук"


async def test_deepl_fails_on_one_meaning(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, bot = await ask(p, shown(p), {**ANSWERS, "To seem.": TranslationError("DeepL failed: x")})
    assert [o["text"] for o in job.translations["options"]] == ["звук", "здоровий"]
    assert bot.sent == [("send_message", "⚠️ Some meanings could not be translated: DeepL failed: x")]


async def test_everything_failing_can_be_tried_again(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, bot = await ask(p, shown(p), dict.fromkeys(ANSWERS, TranslationError("quota")))
    assert job.translations == {} and bot.sent == [("send_message", "⚠️ quota")]

    p.translator, bot = None, FakeBot()
    with respx.mock:
        respx.get(url__startswith=dictionary.API).mock(side_effect=httpx.ReadTimeout("slow"))
        async with net.new_client() as p.http:
            await on_more_translations(tap(f"trmore:{job.id}")[0], ctx(bot, p))
    assert bot.sent[0][1] == "⚠️ Could not look the meanings up: the dictionary did not answer in time."
    job = p.store.get(job.id)
    assert job.translations == {} and ["🌐 More translations"] in rows(choice_message(job)[1])


async def test_an_article_picks_the_part_of_speech(real_pipeline):  # noqa: F811
    p = real_pipeline
    await ask(p, shown(p, "to sound", "звучати"))
    assert [a[3] for a in p.translator.asked] == ["To seem."]
    await ask(p, shown(p, "the sound"))
    assert [a[3] for a in p.translator.asked] == ["A sensation."]


async def test_long_lists_are_cut(real_pipeline):  # noqa: F811
    p = real_pipeline
    texts = [f"{n} " + "long " * 60 for n in range(40)]
    entries = {"entries": [{"partOfSpeech": "noun", "senses": [{"definition": t} for t in texts]}]}
    job, taps, _ = await ask(p, shown(p), {t.strip(): t.replace("long", "довгий") for t in texts}, entries)
    assert len(p.translator.asked) == 24 and len(job.translations["options"]) == MAX_TRANSLATIONS
    assert len(taps[-1][1]) < 1500
    assert json.dumps(job.translations)


async def test_editing_the_word_drops_them(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, _ = await ask(p, shown(p))
    job, _ = await press(p, job, 1)
    job = p.edit_word(job, "noise")
    assert (job.translations, job.translation) == ({}, None)


async def test_late_taps(real_pipeline):  # noqa: F811
    p = real_pipeline
    job, _, _ = await ask(p, shown(p))
    p.store.update(job.id, state=State.ADDED)
    _, taps = await press(p, job, 1)
    assert taps[0] == "This one is already handled." and p.store.get(job.id).translation == "звук"


def test_database_from_before_translations(tmp_path):
    path = tmp_path / "bot.db"
    store = JobStore(path)
    job = store.create(1, 2, "gato", parse_entry("gato", "es"), DECK)
    store._db.execute("ALTER TABLE jobs DROP COLUMN translations_json")
    store.close()
    store = JobStore(path)
    assert store.get(job.id).translations == {}
    store.close()
