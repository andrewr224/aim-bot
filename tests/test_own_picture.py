"""📎 Use my own: matching a file to a word and using it (PLAN.md §15.1)."""

from types import SimpleNamespace

import pytest
from telegram import ForceReply
from telegram.error import BadRequest, NetworkError

from anki_bot import bot as bot_mod
from anki_bot import media
from anki_bot.bot import on_add, on_file, on_own, on_search, on_select, on_text, retry_ready
from anki_bot.pipeline import Pipeline
from anki_bot.store import JobStore, State
from test_bot import FakeBot, anyio_backend, enriched_job, real_pipeline, tap  # noqa: F401

pytestmark = pytest.mark.anyio


class FileBot(FakeBot):
    async def get_file(self, file_id):
        if "get_file" in self.fail:
            raise self.fail["get_file"]

        async def download():
            return bytearray(f"data of {file_id}".encode())

        return SimpleNamespace(download_as_bytearray=download)


@pytest.fixture
def added(monkeypatch):
    jobs = []

    async def fake_add(bot, pipeline, job_id, *, tell_if_closed):
        jobs.append(job_id)

    monkeypatch.setattr(bot_mod, "add_job", fake_add)
    return jobs


@pytest.fixture(autouse=True)
def fake_prepare(monkeypatch):
    asked = []

    async def prepare(data, max_side, keep_max_kb, *, is_gif):
        asked.append(is_gif)
        if b"bad" in data:
            raise media.MediaError("I could not read that file as a GIF or video.")
        return b"webp:" + data, "webp"

    monkeypatch.setattr(media, "prepare", prepare)
    return asked


def context(p, **fail):
    return SimpleNamespace(bot=FileBot(**fail), bot_data={"pipeline": p})


def message(sent, kind="animation", file_id="f", reply_to=None, size=1000, group=None, mime=None):
    async def reply_text(text, **kwargs):
        sent.append(text)

    attached = SimpleNamespace(file_id=file_id, file_size=size, mime_type=mime)
    fields = dict.fromkeys(("animation", "video", "photo", "document"))
    fields[kind] = [SimpleNamespace(file_id="small"), attached] if kind == "photo" else attached
    replied = SimpleNamespace(message_id=reply_to) if reply_to else None
    return SimpleNamespace(effective_message=SimpleNamespace(
        **fields, media_group_id=group, reply_to_message=replied, reply_text=reply_text,
        chat_id=1, message_thread_id=None,
    ))


def word(p, text, message_id, picker_id):
    job = enriched_job(p, text)
    return p.store.update(
        job.id, state=State.AWAITING_CHOICE, message_id=message_id, picker_message_id=picker_id
    )


@pytest.mark.parametrize("kind, mime", [
    ("animation", None), ("video", None), ("photo", None), ("document", "image/gif"),
])
async def test_file_for_the_only_waiting_word(real_pipeline, added, fake_prepare, kind, mime):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)
    ctx = context(p)
    await on_file(message(sent, kind, mime=mime), ctx)
    after = p.store.get(job.id)
    assert fake_prepare == [kind == "animation"]
    # Selected, not added: ✅ Add approves it (PLAN.md §18.2).
    assert (after.state, added, sent) == (State.AWAITING_CHOICE, [], [])
    name = after.picture_choice[0]["file"]
    assert after.picture_choice[0]["own"] and name.startswith("pic_correr_") and name.endswith(".webp")
    assert (p.media_dir(job.id) / name).read_bytes() == b"webp:data of f"
    ((call, args, kwargs),) = [c for c in ctx.bot.calls if c[0] == "edit_message_text"]
    assert args[2] == 50 and "🖼 Your picture" in args[0]
    buttons = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "✓ Yours" in buttons and "📎 My own" in buttons
    assert not p.busy

    await on_add(tap(f"add:{job.id}")[0], ctx)
    after = p.store.get(job.id)
    assert added == [job.id] and after.state is State.READY and after.chosen_image == name


async def test_several_words_need_a_reply(real_pipeline, added):  # noqa: F811
    p, sent = real_pipeline, []
    a, b = word(p, "correr = to run", 10, 50), word(p, "saltar = to jump", 11, 51)
    await on_file(message(sent), context(p))
    assert added == [] and sent[0].startswith("Which word is this for?")
    await on_file(message(sent, reply_to=51), context(p))  # the choice message
    assert own_picture(p, b) and not own_picture(p, a)
    await on_file(message(sent, reply_to=10), context(p))  # the word itself
    assert own_picture(p, a)


async def test_button_prompt_and_reply_after_restart(real_pipeline, added):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)
    word(p, "saltar = to jump", 11, 51)
    ctx = context(p)
    await on_own(tap(f"own:{job.id}")[0], ctx)
    name, args, kwargs = ctx.bot.calls[0]
    assert "“correr”" in args[1] and isinstance(kwargs["reply_markup"], ForceReply)
    prompt_id = ctx.bot.next_id

    store = JobStore(p.settings.db_path)
    again = Pipeline(p.settings, store, None, http=None)
    # Words sent as a reply to it are neither a Forvo lookup nor a new entry.
    text = message(sent, reply_to=prompt_id).effective_message
    text.text = "perro"
    await on_text(SimpleNamespace(effective_message=text), context(again))
    assert sent == ["Reply to that message with a GIF, photo or video."]
    assert store.open_prompts(job.id) == [prompt_id]  # not answered yet
    ctx = context(again)
    await on_file(message(sent, reply_to=prompt_id), ctx)
    assert own_picture(again, job)
    assert ("delete_message", prompt_id) in ctx.bot.sent and store.open_prompts(job.id) == []
    store.close()


def own_picture(p, job):
    return any(c.get("own") for c in p.store.get(job.id).picture_choice)


def deleted(ctx):
    return [args[1] for name, args, _ in ctx.bot.calls if name == "delete_message"]


async def test_new_prompt_replaces_the_old_one(real_pipeline):  # noqa: F811
    p, ctx = real_pipeline, context(real_pipeline)
    job, other = word(p, "correr = to run", 10, 50), word(p, "saltar = to jump", 11, 51)
    p.store.add_prompt(90, other.id, "own_picture", 0)
    p.store.add_prompt(91, job.id, "own_picture", 0)
    await on_search(tap(f"search:{job.id}")[0], ctx)
    assert deleted(ctx) == [91]
    search, = p.store.open_prompts(job.id)
    await on_own(tap(f"own:{job.id}")[0], ctx)
    assert deleted(ctx) == [91, search]
    assert len(p.store.open_prompts(job.id)) == 1 and p.store.open_prompts(other.id) == [90]


async def test_add_deletes_the_prompt(real_pipeline, added):  # noqa: F811
    p, ctx = real_pipeline, context(real_pipeline)
    job = word(p, "correr = to run", 10, 50)
    p.store.add_prompt(91, job.id, "own_picture", 0)
    await on_add(tap(f"add:{job.id}")[0], ctx)
    assert added == [job.id] and deleted(ctx) == [91]


async def test_missed_prompts_are_deleted_later(real_pipeline):  # noqa: F811
    p = real_pipeline
    done, waiting = word(p, "correr = to run", 10, 50), word(p, "saltar = to jump", 11, 51)
    p.store.update(done.id, state=State.ADDED, query_prompt_message_id=92)
    p.store.add_prompt(91, done.id, "own_picture", 0)
    p.store.add_prompt(93, waiting.id, "own_picture", 0)
    await retry_ready(context(p, delete_message=NetworkError("down")))
    assert p.store.open_prompts(done.id) == [91, 92]  # tried again next time
    ctx = context(p)
    await retry_ready(ctx)
    assert deleted(ctx) == [91, 92] and p.store.open_prompts(waiting.id) == [93]

    # One that Telegram refuses to delete is not tried forever.
    p.store.add_prompt(94, done.id, "own_picture", 0)
    await retry_ready(context(p, delete_message=BadRequest("message can't be deleted")))
    assert p.store.open_prompts(done.id) == []


async def test_nothing_waiting_or_still_fetching(real_pipeline, added):  # noqa: F811
    p, sent = real_pipeline, []
    await on_file(message(sent), context(p))
    job = enriched_job(p, "correr = to run")
    await on_file(message(sent), context(p))
    p.store.update(job.id, state=State.ADDED)
    await on_file(message(sent, reply_to=2), context(p))
    await on_file(message(sent, reply_to=777), context(p))
    assert added == []
    assert [s.split(".")[0] for s in sent] == [
        "No word is waiting for a picture",
        "Still fetching correr",
        "correr is not waiting for a picture (added)",
        "I can't tell which word this is for",
    ]


@pytest.mark.parametrize("kwargs, fail, reply", [
    ({"file_id": "bad"}, {}, "still waiting"),
    ({"size": 21 * 1024 * 1024}, {}, "20 MB"),
    ({"kind": "document", "mime": "application/pdf"}, {}, "only use a GIF"),
    ({}, {"get_file": NetworkError("down")}, "could not download"),
])
async def test_unusable_file_keeps_the_word_waiting(real_pipeline, added, kwargs, fail, reply):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)
    ctx = context(p, **fail)
    await on_file(message(sent, **kwargs), ctx)
    assert reply in sent[0] and added == [] and ctx.bot.sent == []
    assert p.store.get(job.id).state is State.AWAITING_CHOICE and not p.busy


async def test_album_uses_only_its_first_item(real_pipeline, added):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)
    ctx = context(p)
    for n in range(3):
        await on_file(message(sent, "photo", file_id=f"f{n}", group="g1"), ctx)
    assert sent == []
    assert (p.media_dir(job.id) / p.store.get(job.id).picture_choice[0]["file"]).read_bytes() == b"webp:data of f0"


async def test_a_second_file_joins_the_first_up_to_four(real_pipeline, added):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)
    ctx = context(p)
    for n in range(5):
        await on_file(message(sent, file_id=f"f{n}"), ctx)
    files = [(p.media_dir(job.id) / c["file"]).read_bytes() for c in p.store.get(job.id).picture_choice]
    assert files == [f"webp:data of f{n}".encode() for n in range(4)]
    assert sent == ["A card holds up to 4 pictures. Untick one first."]


async def test_cancel_during_the_conversion_wins(real_pipeline, added, monkeypatch):  # noqa: F811
    p, sent = real_pipeline, []
    job = word(p, "correr = to run", 10, 50)

    async def prepare(*args, **kwargs):
        p.store.update(job.id, state=State.CANCELLED)
        p.remove_media(job.id)
        return b"x", "webp"

    monkeypatch.setattr(media, "prepare", prepare)
    await on_file(message(sent), context(p))
    assert added == [] and not p.media_dir(job.id).exists()


async def test_tap_during_the_conversion_is_held_back(real_pipeline, added):  # noqa: F811
    p = real_pipeline
    job = word(p, "correr = to run", 10, 50)
    p.busy.add(job.id)
    await on_select(tap(f"pick:{job.id}:0:1")[0], context(p))
    await on_add(tap(f"add:{job.id}")[0], context(p))
    sent = []
    await on_file(message(sent), context(p))
    assert added == [] and "Still fetching" in sent[0]
