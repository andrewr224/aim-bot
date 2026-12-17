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
