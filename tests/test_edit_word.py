"""Changing the current word (PLAN.md §23) or its whole line (§26)."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import respx

from anki_bot import dictionary, net
from anki_bot import pipeline as pipeline_mod
from anki_bot.bot import cmd_cancel, on_base_form, on_duplicate, on_edit, on_text, resume
from anki_bot.parser import edit_line, entry_text, parse_entry
from anki_bot.pipeline import Match, Pipeline
from anki_bot.store import Deck, JobStore, State
from anki_bot.views import choice_message
from deck_helpers import DECK, ENGLISH
from anki_bot.translate import TranslationError
from test_bot import FakeBot, anyio_backend, picture_search, real_pipeline, reply_message, tap, waiting_job  # noqa: F401
from test_queue import choices, ctx, fake_enrich, send_words, settle, states

pytestmark = pytest.mark.anyio


async def reply(p, bot, text, prompt_id):
    sent = []
    await on_text(SimpleNamespace(effective_message=reply_message(text, prompt_id, sent)), ctx(bot, p))
    return sent


async def edit(p, bot, job, text):
    """Tap ✏️ Edit and answer its prompt."""
    await on_edit(tap(f"edit:{job.id}")[0], ctx(bot, p))
    sent = await reply(p, bot, text, bot.next_id)
    await settle(p)
    return sent


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


# --- the text ---


@pytest.mark.parametrize("parts", [
    ("gato", None, None), ("gato", "cat", None), ("gato", None, "a = b"), ("gato", "cat: big", "x: y"),
    ("son las 3:00", None, None), ("la alacena, la despensa", "pantry", "c"),
])
def test_entry_text_is_read_back_the_same(parts):
    entry = parse_entry(entry_text(*parts), "es")
    assert (entry.word, entry.translation, entry.comment) == parts


# --- ✏️ Edit ---


async def test_the_new_word_replaces_everything_and_keeps_its_place(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fetched = fake_enrich(p, source="DeepL")
    first, second = await send_words(bot, p, ["lagra :: my comment", "dos"])
    p._save(first.id, "cand_1", b"jpeg")
    p.store.add_messages(first.id, [70, 71])
    p.store.update(
        first.id, allow_duplicate=True, picture_choice=[{"batch": 0, "n": 1, "file": "x.jpg"}], image_batch=2,
        image_candidates=[{"file": "cand_1", "source": "Pexels", "url": "u"}], image_query="old", seen_urls=["u"],
        audio=[{"album_ids": [72]}], meanings={"word": "lagra"}, base_form="x", quote_position=0,
    )
    picker = p.store.get(first.id).picker_message_id
    # The saved audio above is not a whole term, so start from the prompt's answer.
    p.store.add_prompt(500, first.id, "edit_word", 0)
    assert await reply(p, bot, "largo", 500) == []

    job = p.store.get(first.id)
    assert (job.word, job.entry.word, job.entry.comment) == ("largo", "largo", None)
    assert (job.state, job.allow_duplicate, job.quote_position) == (State.RECEIVED, False, None)
    assert (job.picture_choice, job.audio, job.meanings, job.base_form) == ([], [], {}, None)
    assert (job.image_candidates, job.image_query, job.image_batch, job.seen_urls) == ([], None, 0, [])
    assert not p.media_dir(job.id).exists()
    assert ("delete_message", 500) in bot.sent
    (deleted,) = [args[1] for name, args, _ in bot.calls if name == "delete_messages"]
    assert {70, 71, picker} <= set(deleted)

    await settle(p)
    assert fetched == ["lagra", "dos", "largo"]
    assert states(p, [first, second]) == [State.AWAITING_CHOICE, State.ENRICHED]
    assert choices(bot)[-1].startswith("<b>largo</b>") and "1 more waiting" in choices(bot)[-1]


@pytest.mark.parametrize("text, translation, comment", [
    ("largo", None, None), ("largo: wide", "wide", None), ("largo = wide = d", "wide", "d"), ("largo :: d", None, "d"),
])
async def test_the_reply_replaces_the_whole_line(real_pipeline, text, translation, comment):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    (job,) = await send_words(bot, p, ["lagra = long = c"])
    await edit(p, bot, job, text)
    entry = p.store.get(job.id).entry
    assert (entry.word, entry.translation, entry.comment) == ("largo", translation, comment)


@pytest.mark.parametrize("parts, line", [
    (("gato", None, None), "gato"),
    (("el gato", "cat", None), "el gato: cat"),
    (("el gato", "cat", "informal"), "el gato: cat: informal"),
    (("gato", None, "you love them"), "gato :: you love them"),
    (("gato", "cat", "x: y"), "gato: cat: x: y"),
    (("gato", "cat: the animal", None), "gato = cat: the animal"),
    (("gato", "cat", "a = b"), "gato = cat = a = b"),
    (("son las 3:00", None, None), "son las 3:00 ="),
])
def test_the_line_to_copy_is_read_back_the_same(parts, line):
    assert edit_line(*parts) == line
    entry = parse_entry(line, "es")
    assert (entry.word, entry.translation, entry.comment) == parts


async def test_the_prompt_shows_the_line_to_copy(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = waiting_job(p)
    p.store.update(job.id, translation="cat & <kitty>")
    await on_edit(tap(f"edit:{job.id}")[0], ctx(bot, p))
    (args, kwargs) = next((a, k) for name, a, k in bot.calls if name == "send_message")
    assert "<code>gato: cat &amp; &lt;kitty&gt;</code>" in args[1] and kwargs["parse_mode"] == "HTML"
    p.store.update(job.id, translation="x" * 5000)
    await on_edit(tap(f"edit:{job.id}")[0], ctx(bot, p))
    assert "<code>" not in bot.calls[-2][1][1]  # then the earlier prompt is deleted


# --- the same word ---


class Translator:
    def __init__(self, answer="cat", error=None):
        self.answer, self.error, self.asked = answer, error, []

    async def translate(self, texts, source, target, context=None):
        self.asked.append(texts)
        if self.error:
            raise self.error
        return [self.answer]


AUDIO = [{"word": "gato", "options": [], "batches": [], "files": {}, "ticked": None, "no_audio": False,
          "album_ids": [72], "error": None, "fetched_at": "2026-12-28T00:00:00+00:00"}]


def same_word_job(p, **fields):
    p._save(1, "own.webp", b"own")
    fields = {"audio": AUDIO, "picture_choice": [{"own": True, "file": "own.webp"}], "meanings": {}, **fields}
    return p.store.update(waiting_job(p).id, translations={"options": [], "ticked": [0]}, **fields)


async def test_the_same_word_keeps_its_audio_and_picture(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    p.translator = Translator()
    job = same_word_job(p)
    assert await edit(p, bot, job, "gato: kitty: informal") == []
    after = p.store.get(job.id)
    assert (after.state, after.translation, after.translation_source) == (State.AWAITING_CHOICE, "kitty", "you")
    assert (after.entry.comment, after.translations) == ("informal", {})
    assert (after.audio, after.picture_choice) == (job.audio, job.picture_choice)
    assert (p.media_dir(job.id) / "own.webp").exists()
    assert [q for q, _ in picture_search] == ["kitty"] and after.image_query == "kitty"
    assert p.translator.asked == [] and p.busy == set()
    assert "kitty" in choices(bot)[-1]


async def test_only_the_comment_changes(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = same_word_job(p, translation_source="DeepL")
    await edit(p, bot, job, "gato: cat: informal")
    after = p.store.get(job.id)
    assert (after.entry.comment, after.translation_source, after.translations) == ("informal", "DeepL", job.translations)
    assert picture_search == [] and after.image_candidates == job.image_candidates
    commented = [w for w in after.warnings if "informal" in w]
    await edit(p, bot, after, "gato: cat")
    after = p.store.get(job.id)
    assert after.entry.comment is None and not set(commented) & set(after.warnings)


async def test_without_a_translation_deepl_is_asked_again(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    p.translator = Translator("tomcat")
    job = same_word_job(p)
    await edit(p, bot, job, "gato")
    after = p.store.get(job.id)
    assert (after.translation, after.translation_source, after.entry.translation) == ("tomcat", "DeepL", None)
    assert [q for q, _ in picture_search] == ["tomcat"]


async def test_a_deepl_failure_changes_nothing(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    p.translator = Translator(error=TranslationError("DeepL is down"))
    job = same_word_job(p)
    await edit(p, bot, job, "gato")
    after = p.store.get(job.id)
    assert (after.raw_text, after.translation, after.state) == (job.raw_text, "cat", State.AWAITING_CHOICE)
    assert picture_search == [] and p.busy == set()
    assert any("DeepL is down" in str(args[1]) for name, args, _ in bot.calls if name == "send_message")


async def test_cancel_during_the_translation(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = same_word_job(p)

    class Cancelling(Translator):
        async def translate(self, *args, **kwargs):
            await p.cancel(job.id)
            return ["tomcat"]

    p.translator = Cancelling()
    await edit(p, bot, job, "gato")
    after = p.store.get(job.id)
    assert (after.state, after.translation) == (State.CANCELLED, "cat") and picture_search == []


async def test_english_pictures_do_not_depend_on_the_translation(real_pipeline, picture_search):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    config = replace(DECK.config, language="en", translate_to="ES")
    job = same_word_job(p, deck=config)
    await edit(p, bot, job, "gato: minino")
    assert p.store.get(job.id).translation == "minino" and picture_search == []


async def test_the_base_form_keeps_the_users_translation_and_comment(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    (job,) = await send_words(bot, p, ["llevando = carry = c"])
    p.store.update(job.id, base_form="llevar")
    await on_base_form(tap(f"base:{job.id}")[0], ctx(bot, p))
    await settle(p)
    entry = p.store.get(job.id).entry
    assert (entry.word, entry.translation, entry.comment) == ("llevar", "carry", "c")


async def test_a_reply_that_is_not_one_word_changes_nothing(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fetched = fake_enrich(p, source="DeepL")
    (job,) = await send_words(bot, p, ["lagra"])
    assert await edit(p, bot, job, "largo\ncorto") == ["Send just one word as a reply to that message."]
    assert len(await edit(p, bot, job, "= long")) == 1
    assert fetched == ["lagra"] and p.store.get(job.id).state is State.AWAITING_CHOICE


async def test_late_and_busy_taps(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    (job,) = await send_words(bot, p, ["lagra"])
    await on_edit(tap(f"edit:{job.id}")[0], ctx(bot, p))
    prompt = bot.next_id
    p.busy.add(job.id)
    update, answers = tap(f"edit:{job.id}")
    await on_edit(update, ctx(bot, p))
    assert answers == ["Just a moment, still fetching…"]
    assert await reply(p, bot, "largo", prompt) == ["Still fetching. Try again in a moment."]
    p.busy.clear()
    p.store.update(job.id, state=State.ADDED)
    update, answers = tap(f"edit:{job.id}")
    await on_edit(update, ctx(bot, p))
    assert answers[0] == "This one is already handled."
    assert await reply(p, bot, "largo", prompt) == ["lagra is already added."]


async def test_a_duplicate_of_the_new_word_is_asked_about(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")

    async def check(job):
        if job.allow_duplicate:
            return []
        p.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE)
        return [Match(job.word, "x")]

    p.check_before_picker = check
    (job,) = await send_words(bot, p, ["lagra"])
    await on_duplicate(tap(f"dup_yes:{job.id}")[0], ctx(bot, p))
    await edit(p, bot, job, "largo")
    assert p.store.get(job.id).state is State.CONFIRM_DUPLICATE
    assert "<b>largo</b>" in choices(bot)[-1]


async def test_cancel_while_fetching_the_new_word(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    (job, other) = await send_words(bot, p, ["lagra", "dos"])
    release, fetch = asyncio.Event(), p.enrich

    async def slow(job):
        await release.wait()
        return await fetch(job)

    p.enrich = slow
    await on_edit(tap(f"edit:{job.id}")[0], ctx(bot, p))
    await reply(p, bot, "largo", bot.next_id)
    assert states(p, [job, other]) == [State.RECEIVED, State.ENRICHED]  # the next word does not jump ahead
    replies = []
    message = reply_message("", None, replies)
    await cmd_cancel(SimpleNamespace(effective_message=message), ctx(bot, p, args=[str(job.id)]))
    release.set()
    await settle(p)
    assert replies == [f"🚫 Cancelled #{job.id}: largo"]
    assert states(p, [job, other]) == [State.CANCELLED, State.AWAITING_CHOICE]


async def test_a_restart_fetches_the_edited_word(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    (job,) = await send_words(bot, p, ["lagra :: c"])
    p.edit_word(p.store.get(job.id), "largo")  # and the bot stops here
    store = JobStore(p.settings.db_path)
    again = Pipeline(p.settings, store, None, http=None)
    again.check_before_picker = p.check_before_picker
    fetched = fake_enrich(again, source="DeepL")
    bot = FakeBot()
    await resume(SimpleNamespace(application=SimpleNamespace(bot=bot, bot_data={"pipeline": again})))
    await settle(again)
    assert fetched == ["largo"] and store.get(job.id).state is State.AWAITING_CHOICE
    store.close()


# --- → the base form ---


def answer(*definitions):
    return {"entries": [{"partOfSpeech": "verb", "senses": [{"definition": d} for d in definitions]}]}


@pytest.mark.parametrize("word, language, definitions, base", [
    ("llevando", "es", ["gerund of llevar"], "llevar"),
    ("levando", "pt", ["gerund of levar"], "levar"),
    ("llevándose", "es", ["gerund of llevar combined with se"], "llevar"),
    ("casas", "es", ["plural of casa", "second-person singular present indicative of casar"], "casa"),
    ("vino", "es", ["wine", "third-person singular preterite indicative of venir"], None),  # a word of its own
    ("lagra", "es", [], None),
    ("colour", "en", ["Commonwealth standard spelling of color."], None),  # a variant, not a form
])
@respx.mock
async def test_base_forms(word, language, definitions, base):
    route = respx.get(url__startswith=f"{dictionary.API}{language}/").respond(json=answer(*definitions))
    async with net.new_client() as client:
        assert await dictionary.base_form(client, word, language) == base
    assert route.called


def words_only(language="es"):
    config = replace(DECK.config, fields={"Word": ["word"]}) if language == "es" else ENGLISH
    return Deck(1, config, None)


@respx.mock
async def test_base_form_button(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    respx.get(f"{dictionary.API}es/llevando").respond(json=answer("gerund of llevar"))
    async with net.new_client() as p.http:
        job = await p.enrich(p.store.create(1, 2, "llevando", parse_entry("llevando", "es"), words_only()))
    assert job.base_form == "llevar"
    assert labels(choice_message(job)[1]) == ["✏️ Edit", "→ llevar", "✅ Add", "✖️ Cancel"]

    p.store.update(job.id, state=State.AWAITING_CHOICE, picker_message_id=50)
    fetched = fake_enrich(p, warnings=["shown"])
    update, answers = tap(f"base:{job.id}")
    await on_base_form(update, ctx(bot, p))
    await settle(p)
    job = p.store.get(job.id)
    assert answers == ["Fetching llevar…"] and fetched == ["llevar"]
    assert (job.word, job.base_form, job.state) == ("llevar", None, State.AWAITING_CHOICE)

    # A second tap, on the old message, does not touch the new word.
    update, answers = tap(f"base:{job.id}")
    await on_base_form(update, ctx(bot, p))
    assert answers[0] == "This one is already handled." and fetched == ["llevar"]


@respx.mock
async def test_no_button_when_the_lookup_fails_or_is_slow(real_pipeline, monkeypatch):  # noqa: F811
    p = real_pipeline
    route = respx.get(url__startswith=dictionary.API).mock(side_effect=httpx.ReadTimeout("slow"))
    entry = parse_entry("llevando", "es")
    async with net.new_client() as p.http:
        job = await p.enrich(p.store.create(1, 2, "llevando", entry, words_only()))
        assert (job.state, job.base_form, job.warnings) == (State.ENRICHED, None, [])

        async def hang(*args):
            await asyncio.sleep(60)

        monkeypatch.setattr(dictionary, "base_form", hang)
        monkeypatch.setattr(pipeline_mod, "BASE_FORM_TIMEOUT", 0.01)
        job = await p.enrich(p.store.create(1, 3, "llevando", entry, words_only()))
        assert (job.state, job.base_form) == (State.ENRICHED, None)
        # Several terms: no single word to replace them with, so nothing is asked.
        asked = route.call_count
        text = "casas, gatos"
        await p.enrich(p.store.create(1, 4, text, parse_entry(text, "es"), words_only()))
        assert route.call_count == asked


@respx.mock
async def test_english_meanings_give_the_base_form_without_a_second_request(real_pipeline):  # noqa: F811
    p = real_pipeline
    deck = Deck(1, replace(ENGLISH, fields={"Front": ["word"], "Back": ["definition"]}), None)
    went = respx.get(dictionary.URL + "went").respond(json=answer("simple past of go"))
    respx.get(dictionary.URL + "go").respond(json=answer("To move."))
    async with net.new_client() as p.http:
        job = await p.enrich(p.store.create(1, 2, "went", parse_entry("went", "en"), deck))
    assert job.base_form == "go" and went.call_count == 1


def test_database_from_before_base_forms(tmp_path):
    path = tmp_path / "bot.db"
    store = JobStore(path)
    job = store.create(1, 2, "gato", parse_entry("gato", "es"), DECK)
    store._db.execute("ALTER TABLE jobs DROP COLUMN base_form")
    store.close()
    store = JobStore(path)
    assert store.get(job.id).base_form is None
    store.close()
