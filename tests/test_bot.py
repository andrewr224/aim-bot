from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from anki_bot.bot import PendingJob, format_entry, format_summary, guard, note_fields, picker_keyboard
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


def job(word="la alacena, la despensa", translation="cupboard, pantry"):
    return PendingJob(
        id="ab12cd34", entry=parse_entry(word), translation=translation,
        candidates=[], problems=[], chat_id=1, message_id=2,
    )


def test_picker_keyboard_numbers_and_skip():
    kb = picker_keyboard("ab12cd34", 3).inline_keyboard
    assert [b.text for b in kb[0]] == ["1", "2", "3"]
    assert kb[0][2].callback_data == "pick:ab12cd34:3"
    assert [(b.text, b.callback_data) for b in kb[1]] == [("Skip", "skip:ab12cd34")]


def test_picker_keyboard_without_pictures():
    kb = picker_keyboard("ab12cd34", 0).inline_keyboard
    assert [[b.text for b in row] for row in kb] == [["Skip → add without picture"]]


def test_callback_data_fits_telegram_limit():
    assert len("pick:ab12cd34:4".encode()) <= 64


def test_note_fields_escape_html_and_skip_last_field():
    settings = Settings.from_env({})
    fields = note_fields(settings, job("el <gato>", "cat & dog"), "pic_gato_ab12cd34.jpg")
    assert fields == {
        "Word": "el &lt;gato&gt;",
        "Translation": "cat &amp; dog",
        "Pronunciation": "",
        "Picture": '<img src="pic_gato_ab12cd34.jpg">',
    }
    assert note_fields(settings, job(), None)["Picture"] == ""


def test_summary():
    j = job()
    j.problems = ["Pictures: Pexafy quota for this month is used up"]
    assert format_summary(j, True) == (
        "✅ Added: la alacena, la despensa — cupboard, pantry · 🔊 0/2 · 🖼 yes\n"
        "⚠️ Pictures: Pexafy quota for this month is used up"
    )
