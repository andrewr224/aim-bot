from types import SimpleNamespace

import pytest
import logging

from telegram.error import BadRequest, NetworkError
from telegram.ext import ApplicationHandlerStop

from anki_bot import bot as bot_mod
from anki_bot.bot import format_entry, guard, on_add, on_error
from anki_bot.config import Settings
from anki_bot.parser import parse_entry
from deck_helpers import DECK

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def ctx():
    return SimpleNamespace(
        bot=SimpleNamespace(id=99), bot_data={"settings": Settings.from_env({"ALLOWED_USER_ID": "42"})}
    )


def update_from(user_id):
    user = SimpleNamespace(id=user_id, username="x") if user_id is not None else None
    return SimpleNamespace(effective_user=user)


async def test_guard_lets_allowed_user_through():
    await guard(update_from(42), ctx())


@pytest.mark.parametrize("user_id", [7, None])
async def test_guard_stops_everyone_else(user_id):
    with pytest.raises(ApplicationHandlerStop):
        await guard(update_from(user_id), ctx())


async def test_guard_drops_the_bots_own_notices_quietly(caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(ApplicationHandlerStop):
        await guard(update_from(99), ctx())
    assert caplog.records == []


def test_format_entry_escapes_html():
    text = format_entry(parse_entry("la <b>casa</b>", "es"), "house & home", "you")
    assert text.startswith("<b>la &lt;b&gt;casa&lt;/b&gt;</b> → house &amp; home <i>(you)</i>")
    assert "lookup <i>&lt;b&gt;casa&lt;/b&gt;</i>" in text


def test_format_entry_shows_lookups_only_without_an_article():
    assert format_entry(parse_entry("gato", "es"), "cat", "DeepL") == "<b>gato</b> → cat <i>(DeepL)</i>"
    text = format_entry(parse_entry("la mesa, silla", "es"), None, None)
    assert text == "<b>la mesa, silla</b>\n• la mesa → lookup <i>mesa</i>"


def test_callback_data_fits_telegram_limit():
    assert len("pick:9999999999:9999:4".encode()) <= 64


class StaleQuery:
    """A tap whose acknowledgement Telegram refuses, as after a network drop."""

    def __init__(self, data):
        self.data = data

    async def answer(self, *args):
        raise BadRequest("Query is too old and response timeout expired or query id is invalid")

    async def edit_message_reply_markup(self, markup):
        raise BadRequest("Message to edit not found")


class FakePipeline:
    def __init__(self, approve_result):
        self.approve_result = approve_result
        self.store = SimpleNamespace(
            open_prompts=lambda job_id: [], get=lambda job_id: SimpleNamespace(id=job_id, state=None)
        )
        self.busy = set()

    def approve(self, job):
        self.approved = job.id
        return self.approve_result


async def test_late_add_tap_still_adds_the_note(monkeypatch, caplog):
    added = []

    async def fake_add(bot, pipeline, job_id, *, tell_if_closed):
        added.append((job_id, tell_if_closed))

    async def nothing(bot, pipeline, job):
        pass

    monkeypatch.setattr(bot_mod, "add_job", fake_add)
    monkeypatch.setattr(bot_mod, "after_choice", nothing)
    monkeypatch.setattr(bot_mod, "clear_messages", nothing)
    pipeline = FakePipeline(approve_result=True)
    update = SimpleNamespace(callback_query=StaleQuery("add:5"))
    context = SimpleNamespace(bot=None, bot_data={"pipeline": pipeline})

    with caplog.at_level(logging.WARNING):
        await on_add(update, context)
    assert pipeline.approved == 5
    assert added == [(5, True)]
    assert "could not answer the tap: Query is too old" in caplog.text


async def test_late_repeat_add_does_not_raise(monkeypatch):
    async def fail_add(*args, **kwargs):
        raise AssertionError("a repeat tap must not add")

    monkeypatch.setattr(bot_mod, "add_job", fail_add)
    update = SimpleNamespace(callback_query=StaleQuery("add:5"))
    await on_add(update, SimpleNamespace(bot=None, bot_data={"pipeline": FakePipeline(False)}))


async def test_network_errors_are_one_line(caplog):
    with caplog.at_level(logging.WARNING):
        await on_error(None, SimpleNamespace(error=NetworkError("httpx.ConnectError: name resolution")))
    (record,) = caplog.records
    assert record.levelno == logging.WARNING and record.exc_info is None


async def test_other_errors_keep_their_traceback(caplog):
    with caplog.at_level(logging.WARNING):
        await on_error(None, SimpleNamespace(error=BadRequest("Can't parse entities")))
    (record,) = caplog.records
    assert record.levelno == logging.ERROR and record.exc_info is not None


def test_duplicate_question_escapes_html():
    from anki_bot.bot import duplicate_keyboard, format_duplicates
    from anki_bot.pipeline import Match

    text = format_duplicates("el <gato>", [Match("el gato", "cat & co"), Match("gatos", "")])
    assert text == (
        "⚠️ Already in Anki:\n1. <b>el gato</b> — cat &amp; co\n2. <b>gatos</b>\n\n"
        "Add <b>el &lt;gato&gt;</b> anyway?"
    )
    assert "Anki already has a note" in format_duplicates("gato", [])
    buttons = duplicate_keyboard(123456789).inline_keyboard[0]
    assert [b.callback_data for b in buttons] == ["dup_yes:123456789", "dup_no:123456789"]


def test_queue_lists_states_and_errors(tmp_path):
    from anki_bot.bot import format_queue
    from anki_bot.store import JobStore, State

    store = JobStore(tmp_path / "x.db")
    a = store.create(1, 2, "el <gato>", parse_entry("el <gato>", "es"), DECK)
    store.update(a.id, state=State.READY)
    b = store.create(1, 3, "perro", parse_entry("perro", "es"), DECK)
    store.update(b.id, state=State.FAILED, error="DeepL failed")
    text = format_queue(store.list([State.READY, State.FAILED]))
    assert text == (
        "<b>Queue</b>\n"
        f"#{a.id} el &lt;gato&gt; — waiting for Anki\n"
        f"#{b.id} perro — failed: DeepL failed\n"
        "\n/cancel &lt;id&gt; removes one."
    )
    assert format_queue([]) == "Nothing in the queue."
    store.close()


@pytest.mark.parametrize("args", [[], ["x"], ["1", "2"]])
async def test_cancel_usage(args):
    from anki_bot.bot import cmd_cancel

    sent = []

    async def reply_text(text, **kwargs):
        sent.append(text)

    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
    await cmd_cancel(update, SimpleNamespace(args=args, bot_data={}))
    assert sent == ["Usage: /cancel <id>. /queue shows the ids."]


def test_every_state_has_a_label():
    from anki_bot.bot import STATE_LABELS
    from anki_bot.store import State

    assert set(STATE_LABELS) == set(State)


@pytest.mark.parametrize("text", ["/", " / gato", "/foo"])
async def test_slash_text_is_never_a_word(text):
    from anki_bot.bot import on_text

    sent = []

    async def reply_text(reply, **kwargs):
        sent.append(reply)

    message = SimpleNamespace(text=text, reply_text=reply_text)
    # No pipeline in bot_data: reaching the job store would raise KeyError.
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot_data={}))
    assert len(sent) == 1 and sent[0].startswith("Unknown command.")


def test_startup_jobs_run_however_late(tmp_path):
    from anki_bot.bot import build_application

    settings = Settings.from_env({
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "ALLOWED_USER_ID": "42",
        "DEEPL_API_KEY": "x:fx",
        "DATA_DIR": str(tmp_path),
    })
    app = build_application(settings)
    jobs = app.job_queue.scheduler.get_jobs()
    assert sorted(j.name for j in jobs) == ["resume", "retry_ready"]
    assert all(j.misfire_grace_time is None for j in jobs)
    app.bot_data["pipeline"].store.close()


# --- review fixes: Telegram failures ---


class FakeBot:
    """Records sends; ``fail`` maps a method name to the exception it raises."""

    def __init__(self, **fail):
        self.fail = fail
        self.sent = []
        self.calls = []  # (name, args, kwargs)
        self.next_id = 100
        self.username = "test_bot"

    async def _call(self, name, *args, **kwargs):
        error = self.fail.get(name)
        if error:
            raise error
        self.sent.append((name, args[1] if len(args) > 1 else None))
        self.calls.append((name, args, kwargs))
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_reply_markup(self, *a, **k):
        return await self._call("edit_message_reply_markup", *a, **k)

    async def edit_message_text(self, *a, **k):
        return await self._call("edit_message_text", *a, **k)

    async def delete_message(self, *a, **k):
        return await self._call("delete_message", *a, **k)

    async def delete_messages(self, *a, **k):
        return await self._call("delete_messages", *a, **k)

    async def send_audio(self, *a, **k):
        return await self._call("send_audio", *a, **k)

    async def send_media_group(self, *a, **k):
        await self._call("send_media_group", *a, **k)
        # One message per item, as Telegram does.
        first = self.next_id
        self.next_id += len(a[1]) - 1
        return [SimpleNamespace(message_id=first + n) for n in range(len(a[1]))]

    async def send_photo(self, *a, **k):
        return await self._call("send_photo", *a, **k)

    async def send_message(self, *a, **k):
        return await self._call("send_message", *a, **k)


@pytest.fixture
def real_pipeline(tmp_path):
    from anki_bot.pipeline import Pipeline
    from anki_bot.store import JobStore

    settings = Settings.from_env({"DATA_DIR": str(tmp_path)})
    store = JobStore(settings.db_path)
    store.seed_deck(DECK.config)
    p = Pipeline(settings, store, None, http=None)

    async def no_duplicates(job):
        return []

    p.check_before_picker = no_duplicates
    yield p
    store.close()


def enriched_job(p, text="gato = cat", pictures=2):
    from anki_bot.store import State

    job = p.store.create(1, 2, text, parse_entry(text, "es"), DECK)
    cands = []
    for i in range(1, pictures + 1):
        p._save(job.id, f"cand_{i}", b"jpeg")
        cands.append({"file": f"cand_{i}", "source": "Pexels", "url": "u"})
    return p.store.update(
        job.id, translation="cat", translation_source="you", image_candidates=cands, state=State.ENRICHED
    )


async def test_network_error_on_picker_leaves_job_for_the_retry(real_pipeline):
    """#5: the job stays ENRICHED, and the retry loop sends the picker again."""
    from anki_bot.bot import process, retry_ready
    from anki_bot.store import State

    p = real_pipeline
    job = enriched_job(p)
    await process(FakeBot(send_media_group=NetworkError("down")), p, job)
    assert p.store.get(job.id).state is State.ENRICHED
    assert not p.busy

    bot = FakeBot()
    await retry_ready(SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    assert [name for name, _ in bot.sent] == ["send_media_group", "send_message"]
    assert p.store.get(job.id).state is State.AWAITING_CHOICE


async def test_refused_pictures_fall_back_to_skip_only(real_pipeline):
    from anki_bot.bot import process
    from anki_bot.store import State

    p = real_pipeline
    job = enriched_job(p)
    bot = FakeBot(send_media_group=BadRequest("IMAGE_PROCESS_FAILED"))
    await process(bot, p, job)
    ((name, text),) = bot.sent
    assert name == "send_message" and "Telegram refused them (IMAGE_PROCESS_FAILED)" in text
    assert p.store.get(job.id).state is State.AWAITING_CHOICE


async def test_refused_picker_fails_the_job(real_pipeline):
    from anki_bot.bot import process
    from anki_bot.store import State

    p = real_pipeline
    job = enriched_job(p, pictures=0)

    class RefusesKeyboard(FakeBot):
        async def send_message(self, chat_id, text, **kwargs):
            if "reply_markup" in kwargs:
                raise BadRequest("Can't parse entities")
            self.sent.append(("send_message", text))

    bot = RefusesKeyboard()
    await process(bot, p, job)
    job = p.store.get(job.id)
    assert job.state is State.FAILED and "Can't parse entities" in job.error
    assert "Telegram refused the pictures for gato" in bot.sent[0][1]


async def test_unsent_duplicate_question_is_asked_again(real_pipeline):
    from anki_bot.bot import process
    from anki_bot.pipeline import Match
    from anki_bot.store import State

    p = real_pipeline
    job = enriched_job(p)

    async def found(job):
        p.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE)
        return [Match("gato", "cat")]

    p.check_before_picker = found
    await process(FakeBot(send_message=NetworkError("down")), p, job)
    assert p.store.get(job.id).state is State.ENRICHED  # the retry loop will ask again


async def test_fetch_error_is_reported(real_pipeline):
    """#3: the user hears about an unexpected fetch error."""
    from anki_bot.bot import process
    from anki_bot.store import State

    p = real_pipeline
    job = p.store.create(1, 2, "gato = cat", parse_entry("gato = cat", "es"), DECK)

    async def broken(job):
        p.store.update(job.id, state=State.FAILED, error="RuntimeError: boom")
        raise RuntimeError("boom")

    p.enrich = broken
    bot = FakeBot()
    await process(bot, p, job)
    assert bot.sent == [("send_message", "⚠️ Something went wrong fetching gato: RuntimeError: boom\nPlease send it again.")]


async def test_broken_job_does_not_block_the_queue(real_pipeline):
    """#2: the retry loop reports the failed job and goes on to the next one."""
    from anki_bot.bot import retry_ready
    from anki_bot.pipeline import AddFailed
    from anki_bot.store import State

    p = real_pipeline
    first = p.store.create(1, 2, "uno", parse_entry("uno", "es"), DECK)
    second = p.store.create(1, 3, "dos", parse_entry("dos", "es"), DECK)
    for j in (first, second):
        p.store.update(j.id, state=State.READY)

    async def try_add(job_id):
        if job_id == first.id:
            p.store.update(job_id, state=State.FAILED)
            raise AddFailed("FileNotFoundError: cand_1")
        return p.store.update(job_id, state=State.ADDED, translation="two")

    p.try_add = try_add
    bot = FakeBot()
    tried, reachable = await retry_ready(SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    assert (tried, reachable) == (2, True)
    assert [text.split(":")[0] for _, text in bot.sent] == ["⚠️ uno", "✅ Added"]
    assert "uno: the note was not added: FileNotFoundError" in bot.sent[0][1]


# --- More pictures and Search for… (PLAN.md §13) ---


@pytest.fixture
def picture_search(monkeypatch):
    """A fake picture search: 5 pictures per query, 2 per batch."""
    from anki_bot import pipeline as pipeline_mod
    from anki_bot.images import Candidate, SearchResult

    queries = []

    async def fake_find(client, query, *, pexafy_key, pixabay_key, paging=None, seen=()):
        queries.append((query, paging))
        offset = (paging or {}).get("fake", {}).get("offset", 0)
        end = min(offset + 2, 5)
        urls = [f"https://img.test/{query}/{i}" for i in range(offset, end) if f"https://img.test/{query}/{i}" not in seen]
        return SearchResult(
            candidates=[Candidate(u, "Pexels", b"jpeg") for u in urls],
            problems=[],
            paging={"fake": {"offset": end, "done": end >= 5}},
        )

    monkeypatch.setattr(pipeline_mod, "find_candidates", fake_find)
    return queries


def waiting_job(p, picker_id=50):
    """A job whose first picker (batch 0, query 'cat', 2 of 5 pictures) is on screen."""
    from anki_bot.store import State

    job = enriched_job(p)
    return p.store.update(
        job.id,
        state=State.AWAITING_CHOICE,
        image_query="cat",
        image_paging={"fake": {"offset": 2, "done": False}},
        seen_urls=["https://img.test/cat/0", "https://img.test/cat/1"],
        picker_message_id=picker_id,
    )


def tap(data):
    answers = []

    class Query:
        def __init__(self):
            self.data = data

        async def answer(self, text=None, **kwargs):
            answers.append(text)

        async def edit_message_reply_markup(self, markup):
            answers.append(("markup", markup))

        async def edit_message_text(self, text, **kwargs):
            answers.append(("text", text, kwargs.get("reply_markup")))

        async def delete_message(self):
            answers.append("deleted")

    return SimpleNamespace(callback_query=Query()), answers


def reply_message(text, reply_to_id, sent):
    async def reply_text(reply, **kwargs):
        sent.append(reply)

    replied = SimpleNamespace(message_id=reply_to_id) if reply_to_id else None
    return SimpleNamespace(
        text=text, chat_id=1, message_id=999, message_thread_id=None, reply_to_message=replied, reply_text=reply_text
    )


def keyboard_rows(markup):
    return [[b.callback_data for b in row] for row in markup.inline_keyboard]


async def test_more_pictures_sends_the_next_batch(real_pipeline, picture_search):
    from anki_bot.bot import on_more

    p = real_pipeline
    job = waiting_job(p)
    old_files = [c["file"] for c in job.image_candidates]
    bot = FakeBot()
    update, answers = tap(f"more:{job.id}")
    await on_more(update, SimpleNamespace(bot=bot, bot_data={"pipeline": p}))

    assert picture_search == [("cat", {"fake": {"offset": 2, "done": False}})]
    names = [name for name, _, _ in bot.calls]
    assert names == ["send_media_group", "send_message", "delete_message"]
    _, picker_args, picker_kwargs = bot.calls[1]
    assert "Searched: <i>cat</i>" in picker_args[1]
    assert keyboard_rows(picker_kwargs["reply_markup"])[0] == [
        f"pick:{job.id}:1:1", f"pick:{job.id}:1:2", f"skip:{job.id}"
    ]
    # The old choice message (50) is deleted.
    assert bot.calls[2][1] == (1, 50)

    job = p.store.get(job.id)
    assert job.image_batch == 1 and job.picker_message_id == bot.next_id - 1
    assert [c["url"] for c in job.image_candidates] == ["https://img.test/cat/2", "https://img.test/cat/3"]
    assert len(job.seen_urls) == 4
    folder = p.media_dir(job.id)
    assert not any((folder / f).exists() for f in old_files)
    assert all((folder / c["file"]).exists() for c in job.image_candidates)


async def test_tap_on_older_batch_is_refused(real_pipeline, picture_search):
    from anki_bot.bot import on_more, on_select
    from anki_bot.store import State

    p = real_pipeline
    job = waiting_job(p)
    await on_more(tap(f"more:{job.id}")[0], SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    update, answers = tap(f"pick:{job.id}:0:1")
    await on_select(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert answers[0] == "These pictures were replaced; pick one of the newest."
    job = p.store.get(job.id)
    assert job.state is State.AWAITING_CHOICE and job.picture_choice == []


async def test_last_batch_hides_more_and_then_says_no_more(real_pipeline, picture_search):
    from anki_bot.bot import on_more

    p = real_pipeline
    job = waiting_job(p)
    context = SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p})
    await on_more(tap(f"more:{job.id}")[0], context)  # pictures 2, 3
    bot = FakeBot()
    context = SimpleNamespace(bot=bot, bot_data={"pipeline": p})
    await on_more(tap(f"more:{job.id}")[0], context)  # picture 4, the last
    rows = keyboard_rows(bot.calls[1][2]["reply_markup"])
    assert rows[-4:] == [[f"search:{job.id}", f"own:{job.id}"], [f"trmore:{job.id}"], [f"edit:{job.id}"], [f"add:{job.id}", f"no:{job.id}"]]  # no More

    # A late tap on an older More button: nothing new, the buttons stay.
    bot = FakeBot()
    before = p.store.get(job.id)
    await on_more(tap(f"more:{job.id}")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    assert bot.sent[0] == ("send_message", "No more pictures for “cat”.")
    after = p.store.get(job.id)
    assert (after.image_batch, after.image_candidates) == (before.image_batch, before.image_candidates)


async def test_search_prompt_reply_starts_a_new_search(real_pipeline, picture_search, tmp_path):
    """The reply works even after a restart between the prompt and the reply."""
    from anki_bot.bot import on_search, on_text
    from anki_bot.pipeline import Pipeline
    from anki_bot.store import JobStore

    p = real_pipeline
    job = waiting_job(p)
    bot = FakeBot()
    await on_search(tap(f"search:{job.id}")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    (name, args, kwargs), = bot.calls
    assert args[1] == "What should I search for?"
    assert kwargs["reply_markup"].input_field_placeholder == "e.g. kitchen cupboard"
    assert kwargs["reply_parameters"].message_id == 50  # under the picker
    prompt_id = bot.next_id

    # Restart: a new store and pipeline on the same database.
    p.store.close()
    p2 = Pipeline(p.settings, JobStore(p.settings.db_path), None, http=None)
    sent = []
    bot = FakeBot()
    message = reply_message("  kitchen   cupboard ", prompt_id, sent)
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=bot, bot_data={"pipeline": p2}))
    p.store = p2.store  # closed by the fixture

    assert picture_search[-1] == ("kitchen cupboard", None)  # page 1 of the new search
    job = p2.store.get(job.id)
    assert job.image_query == "kitchen cupboard" and job.image_batch == 1
    assert bot.calls[0][:2] == ("delete_message", (1, prompt_id))  # or Telegram keeps replying to it
    assert p2.store.open_prompts(job.id) == []
    assert "Searched: <i>kitchen cupboard</i>" in bot.calls[2][1][1]


async def test_reply_to_picker_is_a_search_too(real_pipeline, picture_search):
    from anki_bot.bot import on_text

    p = real_pipeline
    job = waiting_job(p, picker_id=77)
    message = reply_message("pantry", 77, [])
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert p.store.get(job.id).image_query == "pantry"


@pytest.mark.parametrize("reply_to", [None, 12345])
async def test_other_text_is_still_a_new_word(real_pipeline, picture_search, monkeypatch, reply_to):
    from anki_bot.bot import on_text

    p = real_pipeline
    job = waiting_job(p)
    started = []

    async def fake_process(bot, pipeline, new_job):
        started.append(new_job.word)

    monkeypatch.setattr(bot_mod, "queue_word", fake_process)
    message = reply_message("perro", reply_to, [])
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert started == ["perro"]
    assert p.store.get(job.id).image_query == "cat"
    assert picture_search == []


async def test_search_with_no_results_keeps_the_pictures(real_pipeline, monkeypatch):
    from anki_bot import pipeline as pipeline_mod
    from anki_bot.bot import on_text
    from anki_bot.images import SearchResult

    async def nothing(*args, **kwargs):
        return SearchResult(candidates=[], problems=["Pexafy rate limit"], paging={"fake": {"offset": 0, "done": True}})

    monkeypatch.setattr(pipeline_mod, "find_candidates", nothing)
    p = real_pipeline
    job = waiting_job(p)
    bot = FakeBot()
    await on_text(SimpleNamespace(effective_message=reply_message("xyzzy", 50, [])), SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    assert bot.sent == [("send_message", "No pictures found for “xyzzy”.\n⚠️ Pexafy rate limit")]
    after = p.store.get(job.id)
    assert (after.image_query, after.image_paging, after.image_batch) == ("cat", job.image_paging, 0)


async def test_failed_send_keeps_the_old_batch(real_pipeline, picture_search):
    from anki_bot.bot import on_more

    p = real_pipeline
    job = waiting_job(p)
    bot = FakeBot(send_media_group=NetworkError("down"))
    await on_more(tap(f"more:{job.id}")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    after = p.store.get(job.id)
    assert after.image_batch == 0 and after.image_paging == job.image_paging
    assert sorted(f.name for f in p.media_dir(job.id).iterdir()) == ["cand_1", "cand_2"]
    assert "did not take the new pictures" in bot.sent[0][1]


@pytest.mark.parametrize("data", ["pick:{id}:0:1", "add:{id}"])
async def test_pick_or_add_during_a_search_is_held_back(real_pipeline, data):
    from anki_bot.bot import on_add, on_select
    from anki_bot.store import State

    p = real_pipeline
    job = waiting_job(p)
    p.busy.add(job.id)
    update, answers = tap(data.format(id=job.id))
    handler = on_add if data.startswith("add") else on_select
    await handler(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert answers == ["Just a moment, still fetching…"]
    assert p.store.get(job.id).state is State.AWAITING_CHOICE


# --- choosing the audio (PLAN.md §14) ---


def recordings(word, n, start=1):
    countries = ["Argentina", "Chile", "Spain", "Mexico", "Peru", "Uruguay", "Cuba"]
    return [
        {"id": start + k, "username": f"{word}{k + 1}", "country": countries[k % len(countries)],
         "sex": "m" if k % 2 == 0 else "f", "rate": 10 - k, "num_votes": 0,
         "pathmp3": f"https://audio.test/{word}/{k}.mp3"}
        for k in range(n)
    ]


@pytest.fixture
def forvo_fake(monkeypatch):
    from anki_bot import forvo

    asked = []

    async def find(client, key, word, language):
        asked.append(word)
        return {"extrañar": recordings("ex", 2, 500), "nada": []}.get(word, recordings(word, 7, 900))

    async def download(client, url):
        return b"ID3" + url.encode()

    monkeypatch.setattr(forvo, "find_recordings", find)
    monkeypatch.setattr(forvo, "download", download)
    return asked


def audio_job(p, text="gato = cat", counts=(7,), state=None, picker_id=50):
    """A job with audio state per term (first batch shown) and 2 pictures."""
    from datetime import UTC, datetime

    from anki_bot import audio as au
    from anki_bot.pipeline import audio_files_of
    from anki_bot.store import State

    job = enriched_job(p, text)
    terms = []
    for (original, lookup), n in zip(job.terms, counts, strict=True):
        term = au.new_term(lookup, au.rank(recordings(lookup[:2], n, 100 * (len(terms) + 1)), {}, "Argentina"),
                           datetime.now(UTC).isoformat(timespec="seconds"))
        batch = au.next_batch(term)
        files = {}
        for o in batch:
            name = f"forvo_{o['id']}.mp3"
            p._save(job.id, name, b"ID3")
            files[str(o["id"])] = name
        terms.append(au.add_batch(term, batch, files))
    fields = {"audio": terms, "audio_files": audio_files_of(terms), "image_query": "cat",
              "image_paging": {"fake": {"offset": 2, "done": True}}}
    if state is not None:
        fields.update(state=state, picker_message_id=picker_id)
    return p.store.update(job.id, **fields)


def buttons(markup):
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


async def test_first_messages_audio_then_pictures_then_choice(real_pipeline):
    from anki_bot.bot import process
    from anki_bot.store import State

    p = real_pipeline
    job = audio_job(p, "la alacena, la mesa = cupboard, table", counts=(7, 1))
    bot = FakeBot()
    await process(bot, p, job)
    names = [name for name, _, _ in bot.calls]
    assert names == ["send_media_group", "send_audio", "send_media_group", "send_message"]

    tracks = bot.calls[0][1][1]
    assert [t.caption for t in tracks] == ["1 · al1 · 🇦🇷 Argentina · ♂", "2 · al2 · 🇨🇱 Chile · ♀", "3 · al3 · 🇪🇸 Spain · ♂"]
    assert {(t.title, t.performer) for t in tracks[:1]} == {("la alacena", "al1")}
    assert bot.calls[1][2]["title"] == "la mesa" and bot.calls[1][2]["caption"] == "1 · me1 · 🇦🇷 Argentina · ♂"

    text, markup = bot.calls[3][1][1], bot.calls[3][2]["reply_markup"]
    assert "🔊 <b>la alacena</b>: ✓ 1 · al1 🇦🇷" in text and "🔊 <b>la mesa</b>: ✓ 1 · me1 🇦🇷" in text
    rows = buttons(markup)
    assert rows[0] == [("🔍 la alacena: other word…", f"aword:{job.id}:0")]
    assert [b[0] for b in rows[1]] == ["✓ 1 al1 🇦🇷", "2 al2 🇨🇱", "3 al3 🇪🇸"]
    assert rows[1][1][1] == f"aud:{job.id}:0:2"
    assert [b[0] for b in rows[2]] == ["🔄 More audio", "🚫 No audio"]
    assert rows[3] == [("🔍 la mesa: other word…", f"aword:{job.id}:1")]
    assert [b[0] for b in rows[5]] == ["🚫 No audio"]  # only one recording
    assert rows[6][0][1] == f"pick:{job.id}:0:1"
    assert rows[-1] == [("✅ Add", f"add:{job.id}"), ("✖️ Cancel", f"no:{job.id}")]
    assert all(data != "noop" for row in rows for _, data in row)

    job = p.store.get(job.id)
    assert job.state is State.AWAITING_CHOICE and job.picker_message_id == bot.next_id
    assert [len(t["album_ids"]) for t in job.audio] == [3, 1]


async def test_tick_moves_in_place(real_pipeline):
    from anki_bot.bot import on_track
    from anki_bot.store import State

    p = real_pipeline
    job = audio_job(p, state=State.AWAITING_CHOICE)
    edits = []

    update, answers = tap(f"aud:{job.id}:0:3")

    async def edit_message_text(text, **kwargs):
        edits.append((text, kwargs["reply_markup"]))

    update.callback_query.edit_message_text = edit_message_text
    await on_track(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    job = p.store.get(job.id)
    assert job.audio_files == ["forvo_102.mp3"]
    text, markup = edits[0]
    assert "✓ 3 · ga3 🇪🇸" in text
    assert [b[0] for b in buttons(markup)[0]] == ["1 ga1 🇦🇷", "2 ga2 🇨🇱", "✓ 3 ga3 🇪🇸"]


async def test_no_audio_and_late_track_tap(real_pipeline):
    from anki_bot.bot import on_no_audio, on_track
    from anki_bot.store import State

    p = real_pipeline
    job = audio_job(p, state=State.AWAITING_CHOICE)
    update, _ = tap(f"anone:{job.id}:0")
    edits = []

    async def edit_message_text(text, **kwargs):
        edits.append(text)

    update.callback_query.edit_message_text = edit_message_text
    await on_no_audio(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert p.store.get(job.id).audio_files == [] and "🔊 <b>gato</b>: no audio" in edits[0]

    p.store.update(job.id, state=State.READY)
    update, answers = tap(f"aud:{job.id}:0:1")
    await on_track(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert answers[0] == "This one is already handled."


async def test_more_audio_appends_a_batch_and_moves_the_choice(real_pipeline, forvo_fake):
    from anki_bot.bot import on_more_audio
    from anki_bot.store import State

    p = real_pipeline
    p.settings = Settings.from_env({"DATA_DIR": str(p.settings.data_dir), "FORVO_API_KEY": "k"})
    job = audio_job(p, state=State.AWAITING_CHOICE)
    bot = FakeBot()
    await on_more_audio(tap(f"amore:{job.id}:0")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    names = [name for name, _, _ in bot.calls]
    assert names == ["send_media_group", "send_message", "delete_message"]
    assert [t.caption.split(" · ")[0] for t in bot.calls[0][1][1]] == ["4", "5", "6"]
    assert bot.calls[2][1] == (1, 50)

    rows = buttons(bot.calls[1][2]["reply_markup"])
    assert [b[0] for b in rows[0]] == ["1 ga1 🇦🇷", "2 ga2 🇨🇱", "3 ga3 🇪🇸"]
    assert [b[0] for b in rows[1]] == ["✓ 4 ga4 🇲🇽", "5 ga5 🇵🇪", "6 ga6 🇺🇾"]
    job = p.store.get(job.id)
    assert job.picker_message_id == bot.next_id - 1 and job.audio[0]["album_ids"] == [101, 102, 103]
    assert forvo_fake == []  # the list was fresh: no new Forvo request

    # The last one, then nothing more.
    await on_more_audio(tap(f"amore:{job.id}:0")[0], SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    bot = FakeBot()
    await on_more_audio(tap(f"amore:{job.id}:0")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    assert bot.sent == [("send_message", "No more recordings of “gato”.")]


async def test_other_word_reply_starts_fresh_numbering(real_pipeline, forvo_fake):
    """The prompt works after a restart, and the new word's album is numbered from 1."""
    from anki_bot.bot import on_other_word, on_text
    from anki_bot.pipeline import Pipeline
    from anki_bot.store import JobStore, State

    p = real_pipeline
    p.settings = Settings.from_env({"DATA_DIR": str(p.settings.data_dir), "FORVO_API_KEY": "k"})
    job = audio_job(p, "echar de menos = to miss", state=State.AWAITING_CHOICE)
    bot = FakeBot()
    await on_other_word(tap(f"aword:{job.id}:0")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p}))
    (_, args, kwargs), = bot.calls
    assert args[1] == "Which word should I look up on Forvo instead of “echar de menos”?"
    prompt_id = bot.next_id

    p.store.close()
    p2 = Pipeline(p.settings, JobStore(p.settings.db_path), None, http=None)
    p.store = p2.store
    bot = FakeBot()
    message = reply_message("extrañar", prompt_id, [])
    await on_text(SimpleNamespace(effective_message=message), SimpleNamespace(bot=bot, bot_data={"pipeline": p2}))
    assert forvo_fake == ["extrañar"]
    assert [t.caption.split(" · ")[0] for t in bot.calls[1][1][1]] == ["1", "2"]
    assert bot.calls[0][:2] == ("delete_message", (1, prompt_id))
    text = bot.calls[2][1][1]
    assert "🔊 <b>echar de menos</b> → <i>extrañar</i>: ✓ 1 · ex1 🇦🇷" in text
    job = p2.store.get(job.id)
    assert job.audio[0]["word"] == "extrañar" and len(job.audio[0]["batches"]) == 1

    # A word Forvo does not have: the old one stays.
    sent = []
    bot = FakeBot()
    await on_other_word(tap(f"aword:{job.id}:0")[0], SimpleNamespace(bot=bot, bot_data={"pipeline": p2}))
    prompt_id, bot = bot.next_id, FakeBot()
    await on_text(SimpleNamespace(effective_message=reply_message("nada", prompt_id, sent)), SimpleNamespace(bot=bot, bot_data={"pipeline": p2}))
    assert bot.sent[1:] == [("send_message", "No Forvo recording of “nada”.")]
    assert p2.store.get(job.id).audio[0]["word"] == "extrañar"


def test_choice_text_for_missing_recordings(real_pipeline):
    from anki_bot import audio as au
    from anki_bot.views import choice_message

    p = real_pipeline
    job = audio_job(p, "la alacena, la despensa", counts=(7, 0))
    audio = job.audio
    audio[1] = au.new_term("despensa", [], "x")
    text, markup = choice_message(p.store.update(job.id, audio=audio))
    assert "🔊 <b>la despensa</b>: No Forvo recording of “despensa”" in text
    assert buttons(markup)[3] == [("🔍 la despensa: other word…", f"aword:{job.id}:1")]
    assert buttons(markup)[4][0] == ("1", f"pick:{job.id}:0:1")  # no empty row for it
    audio[1] = au.new_term("despensa", [], "x", error="Forvo daily request limit reached")
    text, _ = choice_message(p.store.update(job.id, audio=audio))
    assert "🔊 <b>la despensa</b>: no recordings (Forvo daily request limit reached)" in text


def test_choice_without_audio_has_no_audio_rows(real_pipeline):
    from anki_bot.views import choice_message

    job = enriched_job(real_pipeline)
    text, markup = choice_message(job)
    assert "🔊" not in text
    assert buttons(markup)[0][0][1] == f"pick:{job.id}:0:1"


def test_hidden_batch_button(real_pipeline):
    from anki_bot import audio as au
    from anki_bot.views import audio_rows

    p = real_pipeline
    job = audio_job(p, counts=(4,))
    audio = job.audio
    audio[0]["options"][3]["tier"] = -2  # ga4 is blocked
    job = p.store.update(job.id, audio=audio)
    rows = audio_rows(job)
    assert [b.text for b in rows[1]] == ["👁 Show 1 hidden", "🚫 No audio", "🔍 Other word…"]
    assert rows[1][0].callback_data == f"ahidden:{job.id}:0"
    audio[0] = au.add_batch(audio[0], au.next_batch(audio[0], hidden=True), {"103": "x.mp3"})
    rows = audio_rows(p.store.update(job.id, audio=audio))
    assert rows[1][0].text == "✓ 4 ⛔ ga4 🇲🇽"  # the tick moves to the new batch


async def test_speakers_list_and_buttons(real_pipeline):
    from anki_bot.bot import cmd_speakers, on_speaker_button

    p = real_pipeline
    sent = []

    async def reply_text(text, **kwargs):
        sent.append((text, kwargs.get("reply_markup")))

    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
    context = SimpleNamespace(bot_data={"pipeline": p})
    await cmd_speakers(update, context)
    assert sent[0] == ("No speaker ratings yet. They are learned from the recordings you pick.", None)

    p.store.mark_added(0, "es", [("Orphneus", 1)] * 30 + [("meh", -1)] * 13 + [("new", 1)], 36)
    sent.clear()
    await cmd_speakers(update, context)
    text, markup = sent[0]
    assert text.splitlines()[:7] == [
        "<b>Spanish</b>",
        "<i>⭐⭐ Top</i>",
        "Orphneus: +30 · 30 picked · 0 passed",
        "<i>Neutral</i>",
        "new: +1 · 1 picked · 0 passed",
        "<i>▾ Disliked</i>",
        "meh: -13 · 0 picked · 13 passed",
    ]
    meh = next(r for r in p.store.speakers() if r["username"] == "meh")
    assert buttons(markup)[2] == [("⭐ meh", f"spk:p:{meh['id']}"), ("⛔ Block", f"spk:b:{meh['id']}"), ("↺ Reset", f"spk:r:{meh['id']}")]

    edits = []
    update, answers = tap(f"spk:b:{meh['id']}")

    async def edit_message_text(text, **kwargs):
        edits.append(text)

    update.callback_query.edit_message_text = edit_message_text
    await on_speaker_button(update, context)
    assert answers == ["meh blocked"]
    row = p.store.speaker(meh["id"])
    assert (row["score"], row["picks"], row["passes"]) == (-24, 0, 13)
    assert "<i>⛔ Hidden</i>\nmeh: -24" in edits[0]


async def test_tap_on_the_ticked_track_changes_nothing(real_pipeline):
    from anki_bot.bot import on_track
    from anki_bot.store import State

    p = real_pipeline
    job = audio_job(p, state=State.AWAITING_CHOICE)
    update, answers = tap(f"aud:{job.id}:0:1")

    async def no_edit(*args, **kwargs):
        raise AssertionError("nothing changed, so nothing to edit")

    update.callback_query.edit_message_text = no_edit
    await on_track(update, SimpleNamespace(bot=FakeBot(), bot_data={"pipeline": p}))
    assert answers == [None]


# --- m15: a deck without pictures ---


def plain_job(p, text="to miss"):
    from anki_bot.store import Deck, State
    from deck_helpers import ENGLISH

    job = p.store.create(1, 2, text, parse_entry(text, "en"), Deck(1, ENGLISH, None))
    return p.store.update(job.id, state=State.ENRICHED)


async def test_deck_without_pictures_asks_add_or_cancel(real_pipeline, monkeypatch):
    from anki_bot.bot import on_cancel_choice, on_search_reply, process
    from anki_bot.store import State

    p, bot = real_pipeline, FakeBot()
    added = []

    async def fake_add(bot, pipeline, job_id, *, tell_if_closed):
        added.append(job_id)

    monkeypatch.setattr(bot_mod, "add_job", fake_add)
    job, other = plain_job(p), plain_job(p, "cat")
    await process(bot, p, job)
    await process(bot, p, other)
    name, args, kwargs = bot.calls[0]
    assert name == "send_message" and args[1] == "<b>to miss</b>\n• to miss → lookup <i>miss</i>\n\n📥 1 more waiting"
    assert keyboard_rows(kwargs["reply_markup"]) == [[f"edit:{job.id}"], [f"add:{job.id}", f"no:{job.id}"]]

    sent = []
    await on_search_reply(bot, p, p.store.get(job.id), reply_message("dog", 101, sent))
    assert sent == ["This deck's notes have no picture."]

    context = SimpleNamespace(bot=bot, bot_data={"pipeline": p})
    await on_add(tap(f"add:{job.id}")[0], context)
    assert p.store.get(job.id).state is State.READY and added == [job.id]
    await on_cancel_choice(tap(f"no:{other.id}")[0], context)
    assert p.store.get(other.id).state is State.CANCELLED
