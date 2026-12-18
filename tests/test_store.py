import sqlite3
from datetime import UTC, datetime

import pytest

from anki_bot.parser import parse_entry
from deck_helpers import DECK
from anki_bot.store import JobStore, State, forvo_day


@pytest.fixture
def store(tmp_path):
    s = JobStore(tmp_path / "bot.db")
    yield s
    s.close()


def new_job(store, text="la alacena, la despensa = pantry"):
    return store.create(chat_id=1, message_id=10, raw_text=text, entry=parse_entry(text, "es"), deck=DECK)


def test_create_and_get(store):
    job = new_job(store)
    assert job.id == 1
    assert job.state is State.RECEIVED
    assert job.word == "la alacena, la despensa"
    assert job.terms == [["la alacena", "alacena"], ["la despensa", "despensa"]]
    assert job.entry.translation == "pantry"
    assert (job.audio_files, job.image_candidates, job.warnings) == ([], [], [])
    assert job.chosen_image is None and job.allow_duplicate is False
    assert store.get(job.id) == job
    assert store.get(99) is None


def test_update_round_trips_json_and_state(store):
    job = new_job(store)
    cands = [{"file": "cand_1", "source": "Pexels", "url": "https://x/ñ.jpg"}]
    job = store.update(job.id, image_candidates=cands, warnings=["⚠ x"], state=State.ENRICHED)
    assert job.image_candidates == cands and job.warnings == ["⚠ x"]
    assert job.state is State.ENRICHED


def test_transition_only_from_expected_state(store):
    job = new_job(store)
    assert not store.transition(job.id, State.AWAITING_CHOICE, State.READY)
    assert store.get(job.id).state is State.RECEIVED
    assert store.transition(job.id, [State.RECEIVED, State.ENRICHED], State.AWAITING_CHOICE)
    assert store.transition(job.id, State.AWAITING_CHOICE, State.READY, chosen_image="p.jpg")
    # A second tap finds the job gone from AWAITING_CHOICE.
    assert not store.transition(job.id, State.AWAITING_CHOICE, State.READY, chosen_image=None)
    assert store.get(job.id).chosen_image == "p.jpg"


def test_list_by_state(store):
    a, b, c = new_job(store, "uno"), new_job(store, "dos"), new_job(store, "tres")
    store.update(b.id, state=State.READY)
    store.update(c.id, state=State.READY)
    assert [j.word for j in store.list([State.READY])] == ["dos", "tres"]
    assert [j.id for j in store.list([State.RECEIVED, State.READY])] == [a.id, b.id, c.id]


def test_survives_reopen(tmp_path):
    path = tmp_path / "bot.db"
    s = JobStore(path)
    job_id = new_job(s).id
    s.update(job_id, state=State.AWAITING_CHOICE)
    s.close()

    s = JobStore(path)
    assert s.get(job_id).state is State.AWAITING_CHOICE
    assert new_job(s).id == job_id + 1
    s.close()


def test_forvo_day_starts_at_22_utc():
    assert forvo_day(datetime(2026, 12, 17, 21, 59, tzinfo=UTC)) == "2026-12-17"
    assert forvo_day(datetime(2026, 12, 17, 22, 0, tzinfo=UTC)) == "2026-12-18"


def test_forvo_requests_are_counted_per_day(store):
    before = datetime(2026, 12, 17, 21, 0, tzinfo=UTC)
    after = datetime(2026, 12, 17, 22, 30, tzinfo=UTC)
    assert [store.count_forvo_request(before) for _ in range(3)] == [1, 2, 3]
    assert store.count_forvo_request(after) == 1


V2_JOBS = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    raw_text TEXT NOT NULL, word TEXT NOT NULL, translation TEXT, translation_source TEXT,
    terms_json TEXT NOT NULL DEFAULT '[]', audio_files_json TEXT NOT NULL DEFAULT '[]',
    image_candidates_json TEXT NOT NULL DEFAULT '[]', chosen_image TEXT,
    allow_duplicate INTEGER NOT NULL DEFAULT 0, warnings_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
INSERT INTO jobs (chat_id, message_id, raw_text, word, image_candidates_json, state, created_at, updated_at)
VALUES (1, 10, 'gato', 'gato', '[{"file": "cand_1", "source": "Pexels", "url": "u"}]',
        'AWAITING_CHOICE', '2026-12-17T10:00:00+00:00', '2026-12-17T10:00:00+00:00');
PRAGMA user_version = 2;
"""


def test_version_2_database_is_upgraded(tmp_path):
    """A job waiting for a picture before the upgrade keeps working after it."""
    path = tmp_path / "bot.db"
    old = sqlite3.connect(path)
    old.executescript(V2_JOBS)
    old.close()

    s = JobStore(path)
    job = s.get(1)
    assert job.state is State.AWAITING_CHOICE and job.image_candidates[0]["file"] == "cand_1"
    assert (job.image_query, job.image_paging, job.seen_urls, job.image_batch) == (None, {}, [], 0)
    assert job.picker_message_id is None
    s.update(1, picker_message_id=55)
    assert s.find_by_message(55).id == 1 and s.find_by_message(56) is None
    s.close()


def test_first_deck_comes_from_the_old_settings(tmp_path):
    """A version 1 database: its jobs get the deck, and it is made only once."""
    from dataclasses import replace

    from deck_helpers import SPANISH

    path = tmp_path / "old.db"
    s = JobStore(path)
    job = s.create(1, 10, "la casa", parse_entry("la casa", "es"), DECK)
    for column in ("deck_id", "deck_json", "thread_id"):
        s._db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
    s._db.execute("DROP TABLE decks")
    s._db.execute("PRAGMA user_version = 4")
    s.close()

    s = JobStore(path)
    s.seed_deck(SPANISH)
    (deck,) = s.decks()
    assert (deck.config, deck.thread_id) == (SPANISH, None)
    job = s.get(job.id)
    assert (job.deck, job.deck_id, job.thread_id) == (SPANISH, deck.id, None)
    s.close()

    s = JobStore(path)
    s.seed_deck(replace(SPANISH, deck="Other"))
    assert [d.config.deck for d in s.decks()] == ["Spanish"]
    s.close()
