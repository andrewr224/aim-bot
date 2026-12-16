"""Manual test against a running Anki. Run with: ANKI_LIVE=1 pytest tests/test_anki_live.py

Uses ANKI_DECK / ANKI_NOTE_TYPE from the environment or .env. Adds a text-only
note and deletes it again, unless ANKI_LIVE_KEEP=1.
"""

import os
import time

import pytest

from anki_bot.anki import AnkiClient, check_setup
from anki_bot.config import Settings

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not os.environ.get("ANKI_LIVE"), reason="set ANKI_LIVE=1 to run"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_text_only_note():
    settings = Settings.from_env()
    async with AnkiClient(settings.anki_connect_url) as anki:
        assert await anki.version() >= 6
        assert await check_setup(anki, settings) == []

        word = f"prueba {int(time.time())}"
        note_id = await anki.add_note(
            settings.anki_deck,
            settings.anki_note_type,
            {
                settings.field_word: word,
                settings.field_translation: "test",
                settings.field_audio: "",
                settings.field_picture: "",
            },
        )
        try:
            found = await anki.find_notes(f'deck:"{settings.anki_deck}" "{settings.field_word}:{word}"')
            assert found == [note_id]
            info = (await anki.notes_info([note_id]))[0]
            assert info["fields"][settings.field_word]["value"] == word
        finally:
            if not os.environ.get("ANKI_LIVE_KEEP"):
                await anki.delete_notes([note_id])
