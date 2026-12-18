"""Manual test against a running Anki. Run with: ANKI_LIVE=1 pytest tests/test_anki_live.py

Uses ANKI_DECK / ANKI_NOTE_TYPE from the environment or .env. Adds a text-only
note and deletes it again, unless ANKI_LIVE_KEEP=1.
"""

import os
import time

import pytest

from anki_bot.anki import AnkiClient, check_deck
from anki_bot.config import Settings
from anki_bot.decks import DeckConfig
from anki_bot.store import Deck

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
        assert await check_deck(anki, DeckConfig.from_settings(settings)) == []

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


async def test_note_with_picture(tmp_path):
    """The full READY → ADDED path: picture compressed, stored and linked in the note."""
    import io
    from dataclasses import replace

    from PIL import Image

    from anki_bot.parser import parse_entry
    from anki_bot.pipeline import Pipeline
    from anki_bot.store import JobStore, State

    settings = replace(Settings.from_env(), data_dir=tmp_path)
    store = JobStore(settings.db_path)
    pipeline = Pipeline(settings, store, translator=None, http=None)

    text = f"la prueba{int(time.time())} = test"
    job = store.create(0, 0, text, parse_entry(text, "es"), Deck(1, DeckConfig.from_settings(settings), None))
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), "orange").save(buf, "PNG")
    pipeline.media_dir(job.id).mkdir(parents=True)
    (pipeline.media_dir(job.id) / "cand_1").write_bytes(buf.getvalue())
    job = store.update(
        job.id, translation="test", state=State.AWAITING_CHOICE,
        image_candidates=[{"file": "cand_1", "source": "test", "url": ""}],
    )
    assert await pipeline.choose(job, 1)
    job = await pipeline.try_add(job.id)
    assert job.state is State.ADDED

    async with AnkiClient(settings.anki_connect_url) as anki:
        note_ids = await anki.find_notes(f'deck:"{settings.anki_deck}" "{settings.field_word}:{job.word}"')
        assert len(note_ids) == 1
        value = (await anki.notes_info(note_ids))[0]["fields"][settings.field_picture]["value"]
        name = value.split('"')[1]
        try:
            assert value == f'<img src="{job.chosen_image}">' and name == job.chosen_image
            assert await anki.invoke("retrieveMediaFile", filename=name), "picture missing from media"
        finally:
            if not os.environ.get("ANKI_LIVE_KEEP"):
                await anki.delete_notes(note_ids)
                await anki.invoke("deleteMediaFile", filename=name)
    store.close()
