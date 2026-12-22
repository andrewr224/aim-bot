"""One word at a time per topic (PLAN.md §17)."""

import asyncio
from types import SimpleNamespace

import pytest

from anki_bot import bot as bot_mod
from anki_bot.anki import AnkiUnavailable
from anki_bot.bot import (
    advance,
    cmd_cancel,
    format_queue,
    on_cancel_choice,
    on_add,
    on_duplicate,
    queue_word,
    resume,
    retry_ready,
)
from anki_bot.decks import DeckConfig
from anki_bot.parser import parse_entry
from anki_bot.pipeline import Match, Pipeline
from anki_bot.store import Deck, JobStore, State
from anki_bot.translate import TranslationError
from deck_helpers import DECK
from test_bot import FakeBot, anyio_backend, real_pipeline, tap  # noqa: F401

pytestmark = pytest.mark.anyio

# A deck with only a word and a translation (PLAN.md §17.3).
TWO_FIELDS = Deck(1, DeckConfig("Words", "Basic", "es", {"Front": ["word"], "Back": ["translation"]}), None)


def fake_enrich(p, fail=(), source="you", warnings=()):
    """Fetching without the network: no pictures, no audio. Words in ``fail`` raise."""
    fetched = []

    async def enrich(job):
        fetched.append(job.word)
        if job.word in fail:
            p.store.transition(job.id, State.RECEIVED, State.FAILED, error="DeepL is down")
            raise TranslationError("DeepL is down")
        p.store.transition(
            job.id, State.RECEIVED, State.ENRICHED, translation="x", translation_source=source,
            warnings=list(warnings),
        )
        return p.store.get(job.id)

    p.enrich = enrich
    return fetched


async def settle(p):
    """Let every background fetch, and the queue moves after it, finish."""
    while p.tasks:
        await asyncio.gather(*list(p.tasks))


async def send_words(bot, p, words, thread_id=None, deck=DECK):
    jobs = []
    for n, word in enumerate(words):
        job = p.store.create(1, 10 + n, word, parse_entry(word, "es"), deck, thread_id)
        await queue_word(bot, p, job)
        jobs.append(job)
    await settle(p)
    return jobs


def states(p, jobs):
    return [p.store.get(j.id).state for j in jobs]


def choices(bot):
    """Texts of the choice messages sent (they carry buttons)."""
    return [args[1] for name, args, kwargs in bot.calls if name == "send_message" and "reply_markup" in kwargs]


def ctx(bot, p, **extra):
    return SimpleNamespace(bot=bot, bot_data={"pipeline": p}, **extra)


@pytest.fixture
def no_anki(real_pipeline, monkeypatch):  # noqa: F811
    """Anki answers every add: the note is ADDED."""
    added = []

    async def try_add(job_id):
        added.append(job_id)
        return real_pipeline.store.update(job_id, state=State.ADDED)

    real_pipeline.try_add = try_add
    return added


async def test_one_word_at_a_time_and_three_fetched_ahead(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fetched = fake_enrich(p)
    jobs = await send_words(bot, p, ["uno", "dos", "tres", "cuatro", "cinco", "seis"])
    assert states(p, jobs) == [State.AWAITING_CHOICE] + [State.ENRICHED] * 3 + [State.RECEIVED] * 2
    assert fetched == ["uno", "dos", "tres", "cuatro"]
    (text,) = choices(bot)
    assert text.startswith("<b>uno</b>") and "📥 5 more waiting" in text


async def test_next_word_after_a_choice(real_pipeline, no_anki):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fetched = fake_enrich(p)
    jobs = await send_words(bot, p, ["uno", "dos", "tres", "cuatro", "cinco"])
    await on_add(tap(f"add:{jobs[0].id}")[0], ctx(bot, p))
    await settle(p)
    assert no_anki == [jobs[0].id]
    assert states(p, jobs) == [State.ADDED, State.AWAITING_CHOICE] + [State.ENRICHED] * 3
    assert fetched == ["uno", "dos", "tres", "cuatro", "cinco"]
    assert "<b>dos</b>" in choices(bot)[-1] and "📥 3 more waiting" in choices(bot)[-1]


async def test_a_closed_anki_does_not_hold_up_the_queue(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)

    async def closed(job_id):
        raise AnkiUnavailable("closed")

    p.try_add = closed
    jobs = await send_words(bot, p, ["uno", "dos"])
    await on_add(tap(f"add:{jobs[0].id}")[0], ctx(bot, p))
    assert states(p, jobs) == [State.READY, State.AWAITING_CHOICE]
    assert ("send_message", "⏳ uno → x: waiting for Anki") in bot.sent


async def test_next_word_after_cancel_button_and_command(real_pipeline):  # noqa: F811
    from deck_helpers import ENGLISH

    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    no_pictures = Deck(1, ENGLISH, None)  # Add / Cancel, no picker
    jobs = await send_words(bot, p, ["uno", "dos", "tres"], deck=no_pictures)
    await on_cancel_choice(tap(f"no:{jobs[0].id}")[0], ctx(bot, p))
    await settle(p)
    assert states(p, jobs) == [State.CANCELLED, State.AWAITING_CHOICE, State.ENRICHED]

    replies = []

    async def reply_text(text, **kwargs):
        replies.append(text)

    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
    await cmd_cancel(update, ctx(bot, p, args=[str(jobs[1].id)]))
    await settle(p)
    assert states(p, jobs) == [State.CANCELLED, State.CANCELLED, State.AWAITING_CHOICE]
    assert replies == [f"🚫 Cancelled #{jobs[1].id}: dos"]


async def test_cancelling_a_waiting_word_updates_the_count(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    jobs = await send_words(bot, p, ["uno", "dos", "tres"])
    assert "📥 2 more waiting" in choices(bot)[0]

    async def reply_text(text, **kwargs):
        pass

    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
    await cmd_cancel(update, ctx(bot, p, args=[str(jobs[2].id)]))
    edits = [args[0] for name, args, _ in bot.calls if name == "edit_message_text"]
    assert edits and "📥 1 more waiting" in edits[-1]
    assert p.store.get(jobs[0].id).state is State.AWAITING_CHOICE  # the current word stays


async def test_a_word_that_fails_to_fetch_leaves_the_queue(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, fail={"uno"})
    jobs = await send_words(bot, p, ["uno", "dos"])
    assert states(p, jobs) == [State.FAILED, State.AWAITING_CHOICE]
    assert any("DeepL is down" in text for _, text in bot.sent)


async def test_the_duplicate_question_is_a_turn(real_pipeline, no_anki):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)

    async def check(job):
        if job.word == "uno" and not job.allow_duplicate:
            p.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE)
            return [Match("uno", "one")]
        return []

    p.check_before_picker = check
    jobs = await send_words(bot, p, ["uno", "dos", "tres"])
    assert states(p, jobs) == [State.CONFIRM_DUPLICATE, State.ENRICHED, State.ENRICHED]
    assert choices(bot)[0].startswith("⚠️ Already in Anki")

    # Add anyway: the same word's picker comes next, then Cancel on a later one moves on.
    await on_duplicate(tap(f"dup_yes:{jobs[0].id}")[0], ctx(bot, p))
    assert states(p, jobs) == [State.AWAITING_CHOICE, State.ENRICHED, State.ENRICHED]
    assert "<b>uno</b>" in choices(bot)[-1]


async def test_cancel_on_the_duplicate_question_moves_on(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)

    async def check(job):
        if job.word == "uno":
            p.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE)
            return [Match("uno", "one")]
        return []

    p.check_before_picker = check
    jobs = await send_words(bot, p, ["uno", "dos"])
    await on_duplicate(tap(f"dup_no:{jobs[0].id}")[0], ctx(bot, p))
    assert states(p, jobs) == [State.CANCELLED, State.AWAITING_CHOICE]


async def test_two_topics_run_side_by_side(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    a = await send_words(bot, p, ["uno", "dos"], thread_id=5)
    b = await send_words(bot, p, ["one", "two"], thread_id=6)
    assert states(p, a) == states(p, b) == [State.AWAITING_CHOICE, State.ENRICHED]
    threads = [kwargs["message_thread_id"] for name, _, kwargs in bot.calls if name == "send_message"]
    assert threads == [5, 6]


async def test_new_words_update_the_count(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    (first,) = await send_words(bot, p, ["uno"])
    assert "more waiting" not in choices(bot)[0]
    await send_words(bot, p, ["dos", "tres"])
    edits = [(args[2], args[0]) for name, args, _ in bot.calls if name == "edit_message_text"]
    picker = p.store.get(first.id).picker_message_id
    assert edits[-1][0] == picker and "📥 2 more waiting" in edits[-1][1]
    count = len(edits)
    await advance(bot, p, 1, None)  # nothing changed: no edit
    assert len([c for c in bot.calls if c[0] == "edit_message_text"]) == count


async def test_retry_loop_sends_no_word_out_of_turn(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    jobs = await send_words(bot, p, ["uno", "dos"])
    bot = FakeBot()
    await retry_ready(ctx(bot, p))
    assert bot.sent == []
    assert states(p, jobs) == [State.AWAITING_CHOICE, State.ENRICHED]


async def test_restart_picks_the_queue_up(real_pipeline):  # noqa: F811
    p = real_pipeline
    for n, word in enumerate(["uno", "dos", "tres"]):
        p.store.create(1, 10 + n, word, parse_entry(word, "es"), DECK)
    store = JobStore(p.settings.db_path)
    again = Pipeline(p.settings, store, None, http=None)
    again.check_before_picker = p.check_before_picker
    fetched = fake_enrich(again)
    bot = FakeBot()
    await resume(SimpleNamespace(application=SimpleNamespace(bot=bot, bot_data={"pipeline": again})))
    await settle(again)
    assert fetched == ["uno", "dos", "tres"]
    assert [j.state for j in store.list(State)] == [State.AWAITING_CHOICE, State.ENRICHED, State.ENRICHED]
    assert len(choices(bot)) == 1
    store.close()


async def test_typed_translation_with_nothing_to_choose_is_added_without_asking(real_pipeline, no_anki):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="you")
    jobs = await send_words(bot, p, ["uno = one", "dos = two"], deck=TWO_FIELDS)
    assert states(p, jobs) == [State.ADDED, State.ADDED]
    assert no_anki == [j.id for j in jobs]
    assert choices(bot) == []


async def test_deepl_translation_still_asks(real_pipeline, no_anki):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="DeepL")
    jobs = await send_words(bot, p, ["uno", "dos"], deck=TWO_FIELDS)
    assert states(p, jobs) == [State.AWAITING_CHOICE, State.ENRICHED]
    assert no_anki == []
    markup = [kw["reply_markup"] for name, _, kw in bot.calls if name == "send_message"][0]
    assert [b.text for b in markup.inline_keyboard[-1]] == ["✅ Add", "✖️ Cancel"]


async def test_a_warning_means_asking(real_pipeline, no_anki):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p, source="you", warnings=["something to read"])
    jobs = await send_words(bot, p, ["uno = one"], deck=TWO_FIELDS)
    assert states(p, jobs) == [State.AWAITING_CHOICE]


def test_queue_lists_each_topic_in_order(real_pipeline):  # noqa: F811
    p = real_pipeline
    spanish = Deck(1, DECK.config, 5)
    a, b, c, d = (p.store.create(1, n, w, parse_entry(w, "es"), spanish, 5) for n, w in enumerate("abcd"))
    e = p.store.create(1, 9, "one", parse_entry("one", "es"), TWO_FIELDS, 6)
    p.store.update(a.id, state=State.READY)
    p.store.update(b.id, state=State.ENRICHED)
    p.store.update(c.id, state=State.AWAITING_CHOICE)
    text = format_queue(p.store.list([State.RECEIVED, State.ENRICHED, State.AWAITING_CHOICE, State.READY]))
    assert text.split("\n") == [
        "<b>Queue</b>",
        "",
        "<b>🇦🇷 Spanish</b>",
        f"#{c.id} c — waiting for your choice",
        f"1. #{b.id} b — fetched, waiting its turn",
        f"2. #{d.id} d — waiting its turn",
        f"#{a.id} a — waiting for Anki",
        "",
        "<b>🇪🇸 Words</b>",
        f"1. #{e.id} one — waiting its turn",
        "",
        "/cancel &lt;id&gt; removes one.",
    ]


async def test_fetch_task_bug_fails_the_word_and_moves_on(real_pipeline, monkeypatch):  # noqa: F811
    """An unexpected error in the background fails that word only, without retrying it forever."""
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    real_fetch = bot_mod.fetch

    async def buggy(bot, pipeline, job_id):
        if pipeline.store.get(job_id).word == "uno":
            raise RuntimeError("boom")
        await real_fetch(bot, pipeline, job_id)

    monkeypatch.setattr(bot_mod, "fetch", buggy)
    jobs = await send_words(bot, p, ["uno", "dos"])
    assert states(p, jobs) == [State.FAILED, State.AWAITING_CHOICE] and not p.busy
    assert p.store.get(jobs[0].id).error == "RuntimeError: boom"


async def test_a_word_that_cannot_be_shown_fails_and_the_queue_moves_on(real_pipeline, monkeypatch):  # noqa: F811
    """Broken media raises outside Telegram: that word fails instead of blocking the topic."""
    p, bot = real_pipeline, FakeBot()
    fake_enrich(p)
    real_send = bot_mod.send_picker

    async def broken(bot, pipeline, job):
        if job.word == "uno":
            raise FileNotFoundError("cand_1")
        await real_send(bot, pipeline, job)

    monkeypatch.setattr(bot_mod, "send_picker", broken)
    jobs = await send_words(bot, p, ["uno", "dos"])
    assert states(p, jobs) == [State.FAILED, State.AWAITING_CHOICE]
    assert any("Something went wrong showing uno" in text for _, text in bot.sent)


async def test_shutdown_leaves_words_being_fetched_for_the_restart(real_pipeline):  # noqa: F811
    from anki_bot.bot import post_shutdown

    p, bot = real_pipeline, FakeBot()
    started = asyncio.Event()

    async def slow(job):
        started.set()
        await asyncio.sleep(60)

    p.enrich = slow
    job = p.store.create(1, 10, "uno", parse_entry("uno", "es"), DECK)
    await queue_word(bot, p, job)
    await started.wait()
    closed = []

    async def aclose():
        closed.append(True)

    p.store.close = lambda: None  # the fixture closes it
    await post_shutdown(SimpleNamespace(bot_data={"pipeline": p, "http": SimpleNamespace(aclose=aclose)}))
    assert closed and not p.tasks
    assert p.store.get(job.id).state is State.RECEIVED and not p.busy


def test_queue_names_jobs_without_a_deck(real_pipeline):  # noqa: F811
    p = real_pipeline
    a = p.store.create(1, 1, "uno", parse_entry("uno", "es"), DECK)
    b = p.store.create(1, 2, "dos", parse_entry("dos", "es"), DECK, 5)
    p.store._db.execute("UPDATE jobs SET deck_json = NULL WHERE id = ?", (a.id,))
    text = format_queue(p.store.list([State.RECEIVED]))
    assert "<b>No deck</b>" in text and f"#{b.id} dos" in text
