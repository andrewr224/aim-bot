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


async def test_note_with_picture():
    import io

    from PIL import Image

    from anki_bot.bot import PendingJob, add_to_anki
    from anki_bot.images import compress
    from anki_bot.parser import parse_entry

    settings = Settings.from_env()
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), "orange").save(buf, "PNG")
    picture = compress(buf.getvalue(), settings.image_max_side, settings.image_keep_max_kb)

    job = PendingJob(
        id=f"{int(time.time()) % 10**8:08d}", entry=parse_entry(f"la prueba {time.time()}"),
        translation="test", candidates=[], problems=[], chat_id=0, message_id=0,
    )
    note_id = await add_to_anki(settings, job, picture)
    async with AnkiClient(settings.anki_connect_url) as anki:
        info = (await anki.notes_info([note_id]))[0]
        value = info["fields"][settings.field_picture]["value"]
        name = value.split('"')[1]
        try:
            assert name.startswith("pic_prueba-") and name.endswith(f"_{job.id}.jpg")
            assert value == f'<img src="{name}">'
            assert await anki.invoke("retrieveMediaFile", filename=name), "picture missing from media"
        finally:
            if not os.environ.get("ANKI_LIVE_KEEP"):
                await anki.delete_notes([note_id])
                await anki.invoke("deleteMediaFile", filename=name)
