import base64
import json

import httpx
import pytest
import respx

from anki_bot.anki import AnkiClient, AnkiError, AnkiUnavailable, check_deck
from anki_bot.config import Settings
from anki_bot.decks import DeckConfig

URL = "http://anki.test:8765"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def anki():
    async with AnkiClient(URL) as client:
        yield client


def reply(result=None, error=None):
    return httpx.Response(200, json={"result": result, "error": error})


def sent(route) -> dict:
    return json.loads(route.calls.last.request.content)


@respx.mock
async def test_invoke_sends_version_6(anki):
    route = respx.post(URL).mock(return_value=reply(6))
    assert await anki.version() == 6
    assert sent(route) == {"action": "version", "version": 6}


@respx.mock
async def test_error_field_raises(anki):
    respx.post(URL).mock(return_value=reply(error="model was not found: X"))
    with pytest.raises(AnkiError, match="model was not found") as info:
        await anki.model_field_names("X")
    assert not isinstance(info.value, AnkiUnavailable)


@respx.mock
async def test_connection_refused_is_unavailable(anki):
    respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(AnkiUnavailable):
        await anki.version()
    assert await anki.is_available() is False


@respx.mock
async def test_store_media_file_base64(anki):
    route = respx.post(URL).mock(return_value=reply("a.mp3"))
    assert await anki.store_media_file("a.mp3", b"\x00\xffID3") == "a.mp3"
    params = sent(route)["params"]
    assert params["filename"] == "a.mp3"
    assert base64.b64decode(params["data"]) == b"\x00\xffID3"


@respx.mock
async def test_add_note_payload(anki):
    route = respx.post(URL).mock(return_value=reply(42))
    fields = {"Word": "el gato", "Translation": "cat", "Pronunciation": "", "Picture": ""}
    assert await anki.add_note("test", "Picture Words", fields) == 42
    note = sent(route)["params"]["note"]
    assert note == {
        "deckName": "test",
        "modelName": "Picture Words",
        "fields": fields,
        "options": {"allowDuplicate": False, "duplicateScope": "deck"},
        "tags": ["telegram-bot"],
    }


@respx.mock
async def test_check_deck_reports_problems(anki):
    answers = {
        "deckNames": ["Default"],
        "modelNames": ["Picture Words"],
        "modelFieldNames": ["Word", "Translation", "Picture"],
    }

    def handler(request):
        return reply(answers[json.loads(request.content)["action"]])

    respx.post(URL).mock(side_effect=handler)
    settings = Settings.from_env({"ANKI_DECK": "test"})
    problems = await check_deck(anki, DeckConfig.from_settings(settings))
    assert problems == [
        "deck 'test' not found in Anki",
        "note type 'Picture Words' lacks fields: Pronunciation",
    ]
