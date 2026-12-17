import sqlite3
from datetime import UTC, datetime

import pytest

from anki_bot.parser import parse_entry
from anki_bot.store import JobStore, State, forvo_day


@pytest.fixture
def store(tmp_path):
    s = JobStore(tmp_path / "bot.db")
    yield s
    s.close()


def new_job(store, text="la alacena, la despensa = pantry"):
    return store.create(chat_id=1, message_id=10, raw_text=text, entry=parse_entry(text))


def test_create_and_get(store):
    job = new_job(store)
    assert job.id == 1
    assert job.state is State.RECEIVED
    assert job.word == "la alacena, la despensa"
    assert job.terms == [["la alacena", "alacena"], ["la despensa", "despensa"]]
    assert job.entry.english == "pantry"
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
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone() == (2,)


def test_forvo_day_starts_at_22_utc():
    assert forvo_day(datetime(2026, 12, 17, 21, 59, tzinfo=UTC)) == "2026-12-17"
    assert forvo_day(datetime(2026, 12, 17, 22, 0, tzinfo=UTC)) == "2026-12-18"


def test_forvo_requests_are_counted_per_day(store):
    before = datetime(2026, 12, 17, 21, 0, tzinfo=UTC)
    after = datetime(2026, 12, 17, 22, 30, tzinfo=UTC)
    assert [store.count_forvo_request(before) for _ in range(3)] == [1, 2, 3]
    assert store.count_forvo_request(after) == 1
