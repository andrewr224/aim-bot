"""Lists of words and comments (PLAN.md §19)."""

from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from anki_bot.bot import list_reply, on_text, process
from anki_bot.decks import DeckConfig
from anki_bot.parser import parse_entry, parse_message
from anki_bot.pipeline import format_summary, note_fields, nothing_to_approve
from anki_bot.store import Deck, JobStore, State
from deck_helpers import DECK, SPANISH
from test_bot import FakeBot, anyio_backend, real_pipeline  # noqa: F401
from test_queue import fake_enrich, settle

pytestmark = pytest.mark.anyio

WITH_COMMENT = DeckConfig(
    "Spanish", "Picture Words", "es",
    {**SPANISH.fields, "Gender, Personal Connection, Extra Info (Back side)": ["comment"]},
)


def text_message(text, replies, entities=(), fail_quote=False):
    async def reply_text(reply, **kwargs):
        params = kwargs.get("reply_parameters")
        if fail_quote and params is not None and params.quote:
            raise BadRequest("Bad Request: quote not found")
        replies.append((reply, params))

    return SimpleNamespace(
        text=text, chat_id=1, message_id=77, message_thread_id=None, reply_to_message=None,
        reply_text=reply_text, entities=tuple(entities),
    )


async def send(p, bot, text, **kwargs):
    replies = []
    message = text_message(text, replies, **kwargs)
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    await settle(p)
    return replies


async def test_a_list_becomes_one_job_per_line(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    text = "el gato = cat\n\nperro: dog\n= cat\nel gato = cat\naño :: a comment"
    replies = await send(p, bot, text)
    assert replies == [("📥 3 words queued.\n⚠️ Couldn't read line 4: = cat", None)]
    jobs = p.store.list(State)
    assert [(j.raw_text, j.line_number, j.message_id) for j in jobs] == [
        ("el gato = cat", 1, 77), ("perro: dog", 3, 77), ("año :: a comment", 6, 77),
    ]
    assert [j.entry.comment for j in jobs] == [None, None, "a comment"]
    assert [j.state for j in jobs] == [State.AWAITING_CHOICE, State.ENRICHED, State.ENRICHED]

    # The choice message quotes the word's own line in the list.
    (_, _, kwargs) = next(c for c in bot.calls if c[0] == "send_message")
    params = kwargs["reply_parameters"]
    assert (params.message_id, params.quote, params.quote_position) == (77, "el gato = cat", 0)
    assert jobs[2].quote_position == len("el gato = cat\n\nperro: dog\n= cat\nel gato = cat\n")

    # Reloaded, each job reads its own line.
    store = JobStore(p.settings.db_path)
    assert store.get(jobs[1].id).entry.translation == "dog"
    store.close()


async def test_a_single_line_is_as_before(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    assert await send(p, bot, "gato = cat") == []
    (job,) = p.store.list(State)
    assert (job.raw_text, job.line_number, job.quote_position) == ("gato = cat", None, None)
    (_, _, kwargs) = next(c for c in bot.calls if c[0] == "send_message")
    assert kwargs["reply_parameters"].quote is None
    replies = await send(p, bot, ": cat")
    assert replies[0][0].startswith("I couldn't find a word.")


async def test_more_than_50_words_points_at_the_rest(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    text = "\n".join(f"palabra{n}" for n in range(1, 56))
    ((reply, params),) = await send(p, bot, text)
    assert reply == (
        "📥 50 words queued.\n"
        "⚠️ Only the first 50 words were queued. The rest starts at line 51:\n"
        "<b>palabra51</b>\n"
        "Send the rest again from there."
    )
    assert (params.quote, params.quote_position) == ("palabra51", text.index("palabra51"))
    assert len(p.store.list(State)) == 50


async def test_a_refused_quote_is_dropped(real_pipeline):  # noqa: F811
    p = real_pipeline
    fake_enrich(p)

    class NoQuotes(FakeBot):
        async def _call(self, name, *args, **kwargs):
            params = kwargs.get("reply_parameters")
            if params is not None and params.quote:
                raise BadRequest("Bad Request: QUOTE_TEXT_INVALID")
            return await super()._call(name, *args, **kwargs)

    bot = NoQuotes()
    text = "\n".join(f"palabra{n}" for n in range(1, 52))
    replies = await send(p, bot, text, fail_quote=True)
    assert replies[0][0].startswith("📥 50 words queued.") and replies[0][1] is None
    first = p.store.list(State)[0]
    assert first.state is State.AWAITING_CHOICE and first.quote_position is None


async def test_formatted_messages_are_not_quoted(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    await send(p, bot, "gato\nperro", entities=[SimpleNamespace(type="bold", offset=0, length=4)])
    assert [j.quote_position for j in p.store.list(State)] == [None, None]


def test_list_reply_without_any_word():
    reply = list_reply(parse_message("= a\n: b", "es"))
    assert reply.startswith("📥 0 words queued.\n⚠️ Couldn't read line 1: = a\n⚠️ Couldn't read line 2: : b\n\n")
    assert "Several words go one per line" in reply


# --- comments (PLAN.md §19.3) ---


def comment_job(p, text, config=WITH_COMMENT):
    return p.store.create(1, 2, text, parse_entry(text, "es"), Deck(1, config, None))


def test_comment_goes_to_its_field_escaped(real_pipeline):  # noqa: F811
    job = comment_job(real_pipeline, "el gato: cat: <informal> & cute")
    job = real_pipeline.store.update(job.id, translation="cat")
    fields = note_fields(job, None, [])
    assert fields["Gender, Personal Connection, Extra Info (Back side)"] == "&lt;informal&gt; &amp; cute"
    assert fields["Translation"] == "cat"
    assert format_summary(job).startswith("✅ Added: el gato → cat · 💬 <informal> & cute")


async def test_comment_in_the_choice_message(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = comment_job(p, "gato :: you <love> them")
    p.store.update(job.id, translation="cat", translation_source="DeepL", state=State.ENRICHED)
    await process(bot, p, p.store.get(job.id))
    _, args, _ = bot.calls[-1]
    assert args[1].startswith("<b>gato</b> → cat <i>(DeepL)</i>\n💬 you &lt;love&gt; them")


async def test_a_deck_without_the_role_warns_and_asks(real_pipeline, monkeypatch):  # noqa: F811
    from anki_bot import pipeline as pipeline_mod

    p = real_pipeline
    two_fields = DeckConfig("Words", "Basic", "es", {"Front": ["word"], "Back": ["translation"]})
    job = comment_job(p, "gato = cat = you love them", two_fields)
    async def given(entry, translator, deck, target=None):
        return entry.translation, "you"

    monkeypatch.setattr(pipeline_mod, "translate_entry", given)
    job = await p.enrich(job)
    assert job.warnings == ["This deck has no comment field: “you love them” is left out"]
    assert not nothing_to_approve(job)
    assert "💬" not in format_summary(job)
    assert note_fields(job, None, []) == {"Front": "gato", "Back": "cat"}


def test_the_comment_is_not_looked_up():
    entry = parse_entry("el gato = cat = la mascota", "es")
    assert [t.lookup for t in entry.terms] == ["gato"] and entry.translation == "cat"


async def test_a_file_sent_as_a_reply_to_the_list_goes_to_the_word_shown(real_pipeline):  # noqa: F811
    from anki_bot.bot import job_for_file

    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    await send(p, bot, "gato\nperro\nratón")
    reply = SimpleNamespace(reply_to_message=SimpleNamespace(message_id=77, forum_topic_created=None))
    job, problem = job_for_file(p, reply)
    assert (job.raw_text, problem) == ("gato", "")


async def test_the_list_is_queued_even_if_the_reply_fails(real_pipeline):  # noqa: F811
    from telegram.error import NetworkError

    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    replies = []
    message = text_message("\n".join(f"w{n}" for n in range(1, 53)), replies)

    async def down(*args, **kwargs):
        raise NetworkError("down")

    message.reply_text = down
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    await settle(p)
    assert p.store.list(State)[0].state is State.AWAITING_CHOICE


def test_many_unreadable_lines_keep_the_reply_short():
    reply = list_reply(parse_message("gato\n" + "\n".join(f"= {n}" * 50 for n in range(300)), "es"))
    assert reply.count("Couldn't read line") == 10 and "…and 290 more lines" in reply
    assert len(reply) < 4096
