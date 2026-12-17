from types import SimpleNamespace

import pytest
import logging

from telegram.error import BadRequest, NetworkError
from telegram.ext import ApplicationHandlerStop

from anki_bot import bot as bot_mod
from anki_bot.bot import format_entry, guard, on_choice, on_error, picker_keyboard
from anki_bot.config import Settings
from anki_bot.parser import parse_entry

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def ctx():
    return SimpleNamespace(bot_data={"settings": Settings.from_env({"ALLOWED_USER_ID": "42"})})


def update_from(user_id):
    user = SimpleNamespace(id=user_id, username="x") if user_id is not None else None
    return SimpleNamespace(effective_user=user)


async def test_guard_lets_allowed_user_through():
    await guard(update_from(42), ctx())


@pytest.mark.parametrize("user_id", [7, None])
async def test_guard_stops_everyone_else(user_id):
    with pytest.raises(ApplicationHandlerStop):
        await guard(update_from(user_id), ctx())


def test_format_entry_escapes_html():
    text = format_entry(parse_entry("la <b>casa</b>"), "house & home", "you")
    assert "&lt;b&gt;casa&lt;/b&gt;" in text
    assert "house &amp; home <i>(you)</i>" in text
    assert "lookup <i>&lt;b&gt;casa&lt;/b&gt;</i>" in text


def test_format_entry_shows_source():
    assert "cat <i>(DeepL)</i>" in format_entry(parse_entry("gato"), "cat", "DeepL")


def test_picker_keyboard_numbers_and_skip():
    kb = picker_keyboard(12, 3).inline_keyboard
    assert [b.text for b in kb[0]] == ["1", "2", "3"]
    assert kb[0][2].callback_data == "pick:12:3"
    assert [(b.text, b.callback_data) for b in kb[1]] == [("Skip", "skip:12")]


def test_picker_keyboard_without_pictures():
    kb = picker_keyboard(12, 0).inline_keyboard
    assert [[b.text for b in row] for row in kb] == [["Skip → add without picture"]]


def test_callback_data_fits_telegram_limit():
    assert len("pick:9999999999:4".encode()) <= 64


class StaleQuery:
    """A tap whose acknowledgement Telegram refuses, as after a network drop."""

    def __init__(self, data):
        self.data = data

    async def answer(self, *args):
        raise BadRequest("Query is too old and response timeout expired or query id is invalid")

    async def edit_message_reply_markup(self, markup):
        raise BadRequest("Message to edit not found")


class FakePipeline:
    def __init__(self, choose_result):
        self.choose_result = choose_result
        self.store = SimpleNamespace(get=lambda job_id: SimpleNamespace(id=job_id))

    async def choose(self, job, number):
        self.chosen = number
        return self.choose_result


async def test_late_tap_still_adds_the_note(monkeypatch, caplog):
    added = []

    async def fake_add(bot, pipeline, job_id, *, tell_if_closed):
        added.append((job_id, tell_if_closed))

    monkeypatch.setattr(bot_mod, "add_job", fake_add)
    pipeline = FakePipeline(choose_result=True)
    update = SimpleNamespace(callback_query=StaleQuery("pick:5:2"))
    context = SimpleNamespace(bot=None, bot_data={"pipeline": pipeline})

    with caplog.at_level(logging.WARNING):
        await on_choice(update, context)
    assert pipeline.chosen == 2
    assert added == [(5, True)]
    assert "could not answer the tap: Query is too old" in caplog.text


async def test_late_repeat_tap_does_not_raise(monkeypatch):
    async def fail_add(*args, **kwargs):
        raise AssertionError("a repeat tap must not add")

    monkeypatch.setattr(bot_mod, "add_job", fail_add)
    update = SimpleNamespace(callback_query=StaleQuery("skip:5"))
    await on_choice(update, SimpleNamespace(bot=None, bot_data={"pipeline": FakePipeline(False)}))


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
        "⚠️ Already in Anki:\n• <b>el gato</b> — cat &amp; co\n• <b>gatos</b>\n\n"
        "Add <b>el &lt;gato&gt;</b> anyway?"
    )
    assert "Anki already has a note" in format_duplicates("gato", [])
    buttons = duplicate_keyboard(123456789).inline_keyboard[0]
    assert [b.callback_data for b in buttons] == ["dup_yes:123456789", "dup_no:123456789"]


def test_queue_lists_states_and_errors(tmp_path):
    from anki_bot.bot import format_queue
    from anki_bot.store import JobStore, State

    store = JobStore(tmp_path / "x.db")
    a = store.create(1, 2, "el <gato>", parse_entry("el <gato>"))
    store.update(a.id, state=State.READY)
    b = store.create(1, 3, "perro", parse_entry("perro"))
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

    async def _call(self, name, *args, **kwargs):
        error = self.fail.get(name)
        if error:
            raise error
        self.sent.append((name, args[1] if len(args) > 1 else None))

    async def send_media_group(self, *a, **k):
        await self._call("send_media_group", *a, **k)

    async def send_photo(self, *a, **k):
        await self._call("send_photo", *a, **k)

    async def send_message(self, *a, **k):
        await self._call("send_message", *a, **k)


@pytest.fixture
def real_pipeline(tmp_path):
    from anki_bot.pipeline import Pipeline
    from anki_bot.store import JobStore

    settings = Settings.from_env({"DATA_DIR": str(tmp_path)})
    store = JobStore(settings.db_path)
    p = Pipeline(settings, store, None, http=None)

    async def no_duplicates(job):
        return []

    p.check_before_picker = no_duplicates
    yield p
    store.close()


def enriched_job(p, text="gato = cat", pictures=2):
    from anki_bot.store import State

    job = p.store.create(1, 2, text, parse_entry(text))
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
    job = p.store.create(1, 2, "gato = cat", parse_entry("gato = cat"))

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
    first = p.store.create(1, 2, "uno", parse_entry("uno"))
    second = p.store.create(1, 3, "dos", parse_entry("dos"))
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
    assert [text.split(":")[0] for _, text in bot.sent] == ["⚠️ The note was not added", "✅ Added"]
