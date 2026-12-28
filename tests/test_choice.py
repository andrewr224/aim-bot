"""The choice message: select, then ✅ Add or ✖️ Cancel, and cleaning up (PLAN.md §18)."""

from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from anki_bot.anki import AnkiUnavailable
from anki_bot.bot import on_add, on_cancel_choice, on_duplicate, on_more, on_own, on_select, process, retry_ready
from anki_bot.pipeline import Match
from anki_bot.store import State
from test_bot import (  # noqa: F401
    FakeBot,
    anyio_backend,
    enriched_job,
    picture_search,
    real_pipeline,
    tap,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def fake_compress(monkeypatch):
    from anki_bot import pipeline as pipeline_mod

    monkeypatch.setattr(pipeline_mod, "compress", lambda data, side, kb: b"small:" + data)


def ctx(bot, p):
    return SimpleNamespace(bot=bot, bot_data={"pipeline": p})


def labels(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


async def shown_job(p, bot, text="gato = cat"):
    """A word whose album (2 pictures) and choice message are on screen."""
    job = enriched_job(p, text)
    await process(bot, p, job)
    return p.store.get(job.id)


async def test_no_picture_is_selected_by_default(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    _, args, kwargs = bot.calls[-1]
    assert args[1] == "<b>gato</b> → cat <i>(you)</i>\n\n🖼 No picture"
    assert labels(kwargs["reply_markup"]) == [
        ["1", "2", "✓ No picture"], ["🔍 Search", "📎 My own"], ["🌐 More translations"], ["✏️ Edit"], ["✅ Add", "✖️ Cancel"],
    ]
    assert job.state is State.AWAITING_CHOICE and job.picture_choice == []


async def test_a_tap_selects_and_add_adds(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    update, answers = tap(f"pick:{job.id}:0:2")
    await on_select(update, ctx(bot, p))
    job = p.store.get(job.id)
    assert job.state is State.AWAITING_CHOICE and [c["n"] for c in job.picture_choice] == [2]
    _, text, markup = answers[-1]
    assert "🖼 2" in text and labels(markup)[0] == ["1", "✓ 2", "No picture"]

    # A second picture joins it, in the order ticked; the same tap again unticks it.
    update, answers = tap(f"pick:{job.id}:0:1")
    await on_select(update, ctx(bot, p))
    assert "🖼 2, 1" in answers[-1][1] and labels(answers[-1][2])[0] == ["✓ 1", "✓ 2", "No picture"]
    update, answers = tap(f"pick:{job.id}:0:1")
    await on_select(update, ctx(bot, p))
    assert "🖼 2\n" in answers[-1][1] + "\n" and labels(answers[-1][2])[0] == ["1", "✓ 2", "No picture"]
    # No picture unticks them all, and changes nothing the second time.
    update, answers = tap(f"skip:{job.id}")
    await on_select(update, ctx(bot, p))
    assert "🖼 No picture" in answers[-1][1] and p.store.get(job.id).picture_choice == []
    update, answers = tap(f"skip:{job.id}")
    await on_select(update, ctx(bot, p))
    assert answers == [None]

    await on_select(tap(f"pick:{job.id}:0:1")[0], ctx(bot, p))
    added = []

    async def try_add(job_id):
        added.append(p.store.get(job_id).chosen_image)
        return p.store.update(job_id, state=State.ADDED)

    p.try_add = try_add
    await on_add(tap(f"add:{job.id}")[0], ctx(bot, p))
    folder = p.media_dir(job.id)
    assert (folder / added[0]).read_bytes() == b"small:jpeg"
    assert bot.sent[-1] == ("send_message", "✅ Added: gato → cat\n⚠️ No recording for gato")


async def test_selection_from_an_earlier_batch_is_kept(real_pipeline, picture_search):  # noqa: F811
    from test_bot import waiting_job

    p, bot = real_pipeline, FakeBot()
    job = waiting_job(p)
    await on_select(tap(f"pick:{job.id}:0:2")[0], ctx(bot, p))
    await on_more(tap(f"more:{job.id}")[0], ctx(bot, p))
    _, args, kwargs = bot.calls[-2]  # the new choice message, then the old one deleted
    assert "🖼 2 (earlier batch)" in args[1]
    assert labels(kwargs["reply_markup"])[0] == ["1", "2", "No picture"]  # no ✓ among them
    assert labels(kwargs["reply_markup"])[1] == ["✓ 2 (earlier)"]
    chosen = p.store.get(job.id).picture_choice[0]["file"]

    async def try_add(job_id):
        return p.store.update(job_id, state=State.ADDED)

    p.try_add = try_add
    await on_add(tap(f"add:{job.id}")[0], ctx(bot, p))
    job = p.store.get(job.id)
    assert job.chosen_image == chosen


async def test_pictures_from_several_batches(real_pipeline, picture_search):  # noqa: F811
    from test_bot import waiting_job

    p, bot = real_pipeline, FakeBot()
    job = waiting_job(p)
    await on_select(tap(f"pick:{job.id}:0:2")[0], ctx(bot, p))
    await on_more(tap(f"more:{job.id}")[0], ctx(bot, p))
    update, answers = tap(f"pick:{job.id}:1:2")  # the same number, another picture
    await on_select(update, ctx(bot, p))
    _, text, markup = answers[-1]
    assert "🖼 2 (earlier batch), 2" in text and labels(markup)[:2] == [["1", "✓ 2", "No picture"], ["✓ 2 (earlier)"]]

    unpick = markup.inline_keyboard[1][0].callback_data
    earlier, new = (p.media_dir(job.id) / c["file"] for c in p.store.get(job.id).picture_choice)
    for _ in range(2):  # a second tap changes nothing
        update, answers = tap(unpick)
        await on_select(update, ctx(bot, p))
        assert labels(answers[-1][2])[:2] == [["1", "✓ 2", "No picture"], ["🔄 More", "🔍 Search", "📎 My own"]]
    assert new.exists() and not earlier.exists()


async def test_at_most_four_pictures(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    full = [{"own": True, "file": f"pic_gato_1_{n}.webp"} for n in range(4)]
    p.store.update(job.id, picture_choice=full)
    for button in (f"pick:{job.id}:0:1", f"own:{job.id}"):
        update, answers = tap(button)
        await (on_own if button.startswith("own") else on_select)(update, ctx(bot, p))
        assert answers == ["A card holds up to 4 pictures. Untick one first."]
    assert p.store.get(job.id).picture_choice == full and p.store.open_prompts(job.id) == []


async def test_a_selection_from_before_several_pictures(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    p.store.update(job.id, picture_choice={"batch": 0, "n": 2, "file": "a.jpg"})
    assert p.store.get(job.id).picture_choice == [{"batch": 0, "n": 2, "file": "a.jpg"}]
    p.store.update(job.id, picture_choice={})
    assert p.store.get(job.id).picture_choice == []


async def test_a_tap_on_a_picker_from_before_batches_selects(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    update, answers = tap(f"pick:{job.id}:1")  # pick:<job>:<n>, as sent before milestone 11
    await on_select(update, ctx(bot, p))
    assert [c["n"] for c in p.store.get(job.id).picture_choice] == [1]
    assert labels(answers[-1][2])[-1] == ["✅ Add", "✖️ Cancel"]  # the old message gets Add


async def test_add_deletes_the_words_messages(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    album = [101, 102]  # FakeBot numbers the 2 pictures, then the choice message 103
    assert set(album) <= set(job.message_ids) and job.picker_message_id == 103
    p.store.add_messages(job.id, [200])  # e.g. "No more pictures"

    async def closed(job_id):
        raise AnkiUnavailable("closed")

    p.try_add = closed
    await on_add(tap(f"add:{job.id}")[0], ctx(bot, p))
    (deleted,) = [args for name, args, _ in bot.calls if name == "delete_messages"]
    assert deleted == (1, [101, 102, 103, 200])
    job = p.store.get(job.id)
    assert job.message_ids == [] and job.state is State.READY
    assert bot.sent[-1] == ("send_message", "⏳ gato → cat: waiting for Anki")
    status = job.status_message_id

    # Anki opens: the ⏳ line becomes the ✅ line.
    async def opened(job_id):
        return p.store.update(job_id, state=State.ADDED)

    p.try_add = opened
    bot = FakeBot()
    await retry_ready(ctx(bot, p))
    assert bot.calls == [("edit_message_text", ("✅ Added: gato → cat\n⚠️ No recording for gato", 1, status), {})]


async def test_cancel_deletes_and_leaves_one_line(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    await on_cancel_choice(tap(f"no:{job.id}")[0], ctx(bot, p))
    assert p.store.get(job.id).state is State.CANCELLED
    assert [name for name, _ in bot.sent][-2:] == ["delete_messages", "send_message"]
    assert bot.sent[-1] == ("send_message", "🚫 Cancelled: gato")


async def test_refused_delete_removes_the_buttons(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = await shown_job(p, bot)
    bot.fail["delete_messages"] = BadRequest("message can't be deleted for everyone")
    await on_cancel_choice(tap(f"no:{job.id}")[0], ctx(bot, p))
    assert ("edit_message_reply_markup", 103) in bot.sent
    assert bot.sent[-1] == ("send_message", "🚫 Cancelled: gato")


async def test_answered_duplicate_question_is_deleted(real_pipeline):  # noqa: F811
    p, bot = real_pipeline, FakeBot()
    job = enriched_job(p)

    async def found(job):
        p.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE)
        return [Match("gato", "cat")]

    p.check_before_picker = found
    await process(bot, p, job)
    question = bot.next_id
    assert question in p.store.get(job.id).message_ids
    update, answers = tap(f"dup_no:{job.id}")
    await on_duplicate(update, ctx(bot, p))
    assert "deleted" in answers
    assert bot.sent[-1] == ("send_message", "🚫 Cancelled: gato")


async def test_deck_without_pictures_has_no_picture_rows(real_pipeline):  # noqa: F811
    from test_bot import plain_job

    p, bot = real_pipeline, FakeBot()
    job = plain_job(p)
    await process(bot, p, job)
    _, args, kwargs = bot.calls[-1]
    assert "🖼" not in args[1]
    assert labels(kwargs["reply_markup"]) == [["✏️ Edit"], ["✅ Add", "✖️ Cancel"]]
