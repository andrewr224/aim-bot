import base64
import io
import json
import re
from dataclasses import replace

import httpx
import pytest
import respx
from PIL import Image

from anki_bot import pipeline as pipeline_mod
from anki_bot.anki import AnkiError, AnkiUnavailable
from anki_bot.config import Settings
from anki_bot.images import Candidate, SearchResult
from anki_bot.parser import parse_entry
from deck_helpers import DECK, ENGLISH, SPANISH
from anki_bot.pipeline import (
    DuplicateFound,
    Match,
    Pipeline,
    AddFailed,
    duplicate_query,
    job_tag,
    format_summary,
    note_fields,
)
from anki_bot.decks import DeckConfig
from anki_bot.store import Deck, JobStore, State
from anki_bot.translate import TranslationError

ANKI = "http://anki.test:8765"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def jpeg(size=(1200, 800)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "teal").save(buf, "JPEG")
    return buf.getvalue()


FAKE_RESULTS = 7


class FakeTranslator:
    def __init__(self, fail=False):
        self.fail = fail

    async def translate(self, texts, source, target, context=None):
        if self.fail:
            raise TranslationError("DeepL quota for this month is used up.")
        return [f"the {t.split()[-1]}-en" for t in texts]


@pytest.fixture
def settings(tmp_path):
    return Settings.from_env({"DATA_DIR": str(tmp_path), "ANKI_CONNECT_URL": ANKI})


@pytest.fixture
def make_pipeline(settings, monkeypatch):
    stores = []
    searches = []

    async def fake_find(client, query, *, pexafy_key, pixabay_key, paging=None, seen=()):
        # A catalogue of FAKE_RESULTS pictures per query, 3 per batch.
        searches.append(query)
        offset = (paging or {}).get("fake", {}).get("offset", 0)
        urls = [f"https://img.test/{query}/{i}" for i in range(offset, min(offset + 3, FAKE_RESULTS))]
        urls = [u for u in urls if u not in seen]
        end = offset + 3
        return SearchResult(
            candidates=[Candidate(u, "Pexels", jpeg()) for u in urls],
            problems=["Pixabay rate limit reached"],
            paging={"fake": {"offset": end, "done": end >= FAKE_RESULTS}},
        )

    monkeypatch.setattr(pipeline_mod, "find_candidates", fake_find)

    def make(translator=None):
        store = JobStore(settings.db_path)
        stores.append(store)
        p = Pipeline(settings, store, translator or FakeTranslator(), http=None)
        p.searches = searches
        return p

    yield make
    for s in stores:
        s.close()


def intake(p, text="la alacena, la despensa"):
    return p.store.create(1, 10, text, parse_entry(text, "es"), DECK)


def anki_mock(add_result=1234, add_error=None, existing=None, tagged=None, fields=None):
    """AnkiConnect fake.

    ``existing`` maps note id → (Word, Translation), found by Word searches.
    ``tagged`` lists note ids found by a job-tag search (an earlier add that timed out).
    """
    calls = []
    existing = existing or {}
    tagged = tagged or []

    def handler(request):
        body = json.loads(request.content)
        action = body["action"]
        if action not in ("deckNames", "modelNames", "modelFieldNames"):  # the check before each add
            calls.append(body)
        if action == "addNote" and add_error:
            return httpx.Response(200, json={"result": None, "error": add_error})
        if action == "findNotes" and body["params"]["query"].startswith("tag:"):
            result = list(tagged)
        elif action == "findNotes":
            result = list(existing)
        elif action == "notesInfo":
            result = [
                {"noteId": i, "fields": {
                    "Word": {"value": existing[i][0], "order": 0},
                    "Translation": {"value": existing[i][1], "order": 1},
                }}
                for i in body["params"]["notes"]
            ]
        elif action == "deckNames":
            result = ["Spanish", "British English"]
        elif action == "modelNames":
            result = ["Picture Words", "Basic"]
        elif action == "modelFieldNames":
            result = fields or ["Word", "Translation", "Pronunciation", "Picture", "Front", "Back"]
        elif action == "storeMediaFile":
            result = body["params"]["filename"]
        elif action == "removeTags":
            result = None
        else:
            result = add_result
        return httpx.Response(200, json={"result": result, "error": None})

    respx.post(ANKI).mock(side_effect=handler)
    return calls


async def test_enrich_translates_and_saves_candidates(make_pipeline):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    assert job.state is State.ENRICHED
    assert (job.translation, job.translation_source) == ("alacena-en, despensa-en", "DeepL")
    assert p.searches == ["alacena-en"]
    assert [c["file"] for c in job.image_candidates] == ["cand_0_1", "cand_0_2", "cand_0_3"]
    assert p.candidate_data(job) == [jpeg()] * 3
    assert job.warnings == ["Pictures: Pixabay rate limit reached"]


async def test_failed_translation_marks_job_failed(make_pipeline):
    p = make_pipeline(FakeTranslator(fail=True))
    job = intake(p, "gato")
    with pytest.raises(TranslationError):
        await p.enrich(job)
    job = p.store.get(job.id)
    assert job.state is State.FAILED
    assert "quota" in job.error


@respx.mock
async def test_pick_then_add(make_pipeline, settings):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    p.store.update(job.id, state=State.AWAITING_CHOICE)

    assert await p.choose(p.store.get(job.id), 2)
    job = p.store.get(job.id)
    assert job.state is State.READY
    assert re.fullmatch(rf"pic_alacena_{job.id}_[0-9a-f]{{8}}\.jpg", job.chosen_image)
    assert max(Image.open(p.media_dir(job.id) / job.chosen_image).size) == 480

    calls = anki_mock()
    added = await p.try_add(job.id)
    assert added.state is State.ADDED
    assert [c["action"] for c in calls] == [
        "findNotes", "findNotes", "findNotes", "storeMediaFile", "addNote", "removeTags"
    ]
    assert calls[0]["params"]["query"] == f"tag:{job_tag(job)}"
    assert calls[3]["params"]["deleteExisting"] is False
    note = calls[4]["params"]["note"]
    assert note["tags"] == ["telegram-bot", job_tag(job)]
    assert calls[5]["params"] == {"notes": [1234], "tags": job_tag(job)}
    assert note["fields"]["Picture"] == f'<img src="{job.chosen_image}">'
    assert note["fields"]["Translation"] == "alacena-en, despensa-en"
    assert base64.b64decode(calls[3]["params"]["data"])[:2] == b"\xff\xd8"
    assert not p.media_dir(job.id).exists()  # cleaned up after ADDED


async def test_second_tap_is_refused(make_pipeline):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    first = p.store.get(job.id)
    assert await p.choose(first, None)
    assert not await p.choose(p.store.get(job.id), 1)  # state is READY now
    assert not await p.choose(first, 1)  # a stale copy loses the race in SQL
    assert p.store.get(job.id).chosen_image is None


@respx.mock
async def test_anki_closed_keeps_job_ready_until_it_opens(make_pipeline):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    await p.choose(p.store.get(job.id), None)

    respx.post(ANKI).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(AnkiUnavailable):
        await p.try_add(job.id)
    assert p.store.get(job.id).state is State.READY

    respx.reset()
    calls = anki_mock()
    assert (await p.try_add(job.id)).state is State.ADDED
    assert [c["action"] for c in calls] == [
        "findNotes", "findNotes", "findNotes", "addNote", "removeTags"
    ]  # no picture to store
    assert await p.try_add(job.id) is None  # already added


@respx.mock
async def test_refused_note_fails_job(make_pipeline):
    p = make_pipeline()
    job = intake(p, "gato = cat")
    p.store.update(job.id, state=State.READY)
    anki_mock(add_error="deck was not found: Spanish")
    with pytest.raises(AnkiError):
        await p.try_add(job.id)
    job = p.store.get(job.id)
    assert job.state is State.FAILED and "deck" in job.error


async def test_restart_keeps_everything(make_pipeline, settings):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    p.store.close()

    p2 = make_pipeline()
    job = p2.store.get(job.id)
    assert job.state is State.AWAITING_CHOICE
    assert len(p2.candidate_data(job)) == 3
    assert await p2.choose(job, 1)


def test_note_fields_escape_html_and_list_sounds(settings, tmp_path):
    store = JobStore(tmp_path / "x.db")
    job = store.create(1, 2, "el <gato>", parse_entry("el <gato>", "es"), DECK)
    job = store.update(job.id, translation="cat & dog", audio_files=["a.mp3", "b.mp3"])
    assert note_fields(job, ["pic_gato_1.jpg"]) == {
        "Word": "el &lt;gato&gt;",
        "Translation": "cat &amp; dog",
        "Pronunciation": "[sound:a.mp3] [sound:b.mp3]",
        "Picture": '<img src="pic_gato_1.jpg">',
    }
    assert note_fields(job, None)["Picture"] == ""
    store.close()


def test_summary(tmp_path):
    """One line, plus a warning only for something left out (PLAN.md §18.3)."""
    from anki_bot import audio as au
    from anki_bot.pipeline import format_waiting

    store = JobStore(tmp_path / "x.db")
    text = "la alacena, la despensa"
    job = store.create(1, 2, text, parse_entry(text, "es"), DECK)
    job = store.update(
        job.id, translation="cupboard, pantry", chosen_image="p.jpg",
        warnings=["Pictures: Pexafy quota for this month is used up"],  # no longer matters
    )
    assert format_summary(job) == (
        "✅ Added: la alacena, la despensa → cupboard, pantry\n"
        "⚠️ No recording for la alacena, la despensa"
    )
    assert format_waiting(job) == "⏳ la alacena, la despensa → cupboard, pantry: waiting for Anki"
    # 🚫 No audio is the user's choice, not a gap; a term Forvo did not have is.
    chosen = au.no_audio(au.new_term("alacena", [{"id": 1, "username": "a", "country": "", "sex": "", "rate": 0}], "x"))
    job = store.update(job.id, audio=[chosen, au.new_term("despensa", [], "x")])
    assert format_summary(job) == (
        "✅ Added: la alacena, la despensa → cupboard, pantry\n⚠️ No recording for la despensa"
    )
    store.close()


SPEAKERS = [("ar1", "Argentina", "m"), ("ar2", "Argentina", "f"), ("cl1", "Chile", "m"),
            ("es1", "Spain", "f"), ("mx1", "Mexico", "m"), ("ar3", "Argentina", "m"), ("pe1", "Peru", "f")]


def forvo_items(word):
    """7 recordings per word, ids unique per word, Forvo's rate falling."""
    base = sum(map(ord, word)) * 100
    return [
        {"id": base + n, "username": u, "country": c, "sex": s, "rate": 10 - n, "num_votes": 0,
         "pathmp3": f"https://audio.test/{word}/{u}.mp3?v=1"}
        for n, (u, c, s) in enumerate(SPEAKERS)
    ]


@pytest.fixture
def forvo_pipeline(tmp_path, monkeypatch):
    """A pipeline with a Forvo key; 'despensa' has no recording, 'roto' fails.

    ``p.expired`` holds mp3 URLs that answer 403 (stale links).
    """
    from anki_bot import forvo

    settings = Settings.from_env(
        {"DATA_DIR": str(tmp_path), "ANKI_CONNECT_URL": ANKI, "FORVO_API_KEY": "k"}
    )
    asked = []
    expired = set()
    version = {"v": 1}

    async def fake_find(client, key, word, language):
        asked.append(word)
        if word == "roto":
            raise forvo.ForvoError("Forvo daily request limit reached")
        if word == "despensa":
            return []
        items = forvo_items(word)
        for i in items:
            i["pathmp3"] = i["pathmp3"].replace("?v=1", f"?v={version['v']}")
        return forvo.recordings(items)

    async def fake_download(client, url):
        if url in expired:
            raise forvo.LinkExpired("Forvo download failed (403)")
        return b"ID3" + url.encode()

    async def fake_images(client, query, **kwargs):
        return SearchResult(candidates=[], problems=[])

    monkeypatch.setattr(forvo, "find_recordings", fake_find)
    monkeypatch.setattr(forvo, "download", fake_download)
    monkeypatch.setattr(pipeline_mod, "find_candidates", fake_images)
    store = JobStore(settings.db_path)
    p = Pipeline(settings, store, FakeTranslator(), http=None)
    p.asked, p.expired, p.link_version = asked, expired, version
    yield p
    store.close()


def users(term, ids):
    from anki_bot import audio

    return [audio.option(term, i)["username"] for i in ids]


async def test_enrich_ranks_recordings_and_shows_three(forvo_pipeline):
    p = forvo_pipeline
    job = await p.enrich(intake(p, "la alacena, la despensa"))
    assert sorted(p.asked) == ["alacena", "despensa"]
    alacena, despensa = job.audio
    # Preferred country (Argentina) first, then the others by Forvo's rate.
    assert [o["username"] for o in alacena["options"]] == ["ar1", "ar2", "ar3", "cl1", "es1", "mx1", "pe1"]
    assert users(alacena, alacena["batches"][0]) == ["ar1", "ar2", "ar3"]
    assert len(alacena["files"]) == 3 and alacena["ticked"] == alacena["batches"][0][0]
    assert despensa["options"] == [] and despensa["batches"] == [] and despensa["error"] is None
    assert len(job.audio_files) == 1
    assert re.fullmatch(rf"forvo_alacena_{job.id}_[0-9a-f]{{8}}\.mp3", job.audio_files[0])
    assert (p.media_dir(job.id) / job.audio_files[0]).read_bytes() == b"ID3https://audio.test/alacena/ar1.mp3?v=1"
    assert job.warnings == []


async def test_ranking_uses_the_scores_at_the_start(forvo_pipeline):
    p = forvo_pipeline
    p.store.mark_added(0, "es", [("pe1", 1)] * 24 + [("ar1", -1)] * 30, 36)
    job = await p.enrich(intake(p, "gato"))
    (term,) = job.audio
    assert users(term, term["batches"][0]) == ["pe1", "ar2", "ar3"]  # ⭐⭐ first; ar1 hidden
    assert term["options"][-1]["username"] == "ar1" and term["options"][-1]["tier"] == -2


async def test_whole_phrase_is_one_lookup(forvo_pipeline):
    p = forvo_pipeline
    job = await p.enrich(intake(p, "echar de menos"))
    assert p.asked == ["echar de menos"]
    assert len(job.audio_files) == 1
    assert job.audio_files[0].startswith(f"forvo_echar-de-menos_{job.id}_")


async def test_forvo_failure_keeps_the_job_going(forvo_pipeline):
    p = forvo_pipeline
    job = await p.enrich(intake(p, "roto = broken"))
    assert job.state is State.ENRICHED
    assert job.audio_files == []
    assert job.audio[0]["error"] == "Forvo daily request limit reached"
    assert job.warnings == ["Audio: Forvo daily request limit reached"]


async def test_warns_when_daily_count_passes_450(forvo_pipeline):
    p = forvo_pipeline
    for _ in range(449):
        p.store.count_forvo_request()
    job = await p.enrich(intake(p, "la alacena, la mesa"))
    assert job.warnings == ["Forvo: 451 of 500 requests used today"]


async def waiting(p, text="gato = cat"):
    job = await p.enrich(intake(p, text))
    return p.store.update(job.id, state=State.AWAITING_CHOICE)


async def test_more_audio_tick_and_no_audio(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    step = await p.audio_more(job, 0)
    assert users(step.term, step.new_ids) == ["cl1", "es1", "mx1"]
    assert p.store.get(job.id).audio[0]["batches"] == job.audio[0]["batches"]  # not saved yet
    job = p.commit_audio(job, step, [301, 302, 303])
    term = job.audio[0]
    assert len(term["batches"]) == 2 and users(term, [term["ticked"]]) == ["cl1"]
    assert term["album_ids"] == [301, 302, 303]
    assert job.audio_files == [term["files"][str(term["ticked"])]]

    job = p.audio_tick(job, 0, 2)  # ar2, from the first batch
    assert users(job.audio[0], [job.audio[0]["ticked"]]) == ["ar2"]
    assert p.audio_tick(job, 0, 7) is None  # no track 7 yet
    job = p.audio_none(job, 0)
    assert job.audio_files == [] and job.audio[0]["no_audio"]


async def test_nothing_left_and_dropped_batch(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    for _ in range(2):
        job = p.commit_audio(job, step := await p.audio_more(job, 0), [])
    assert users(job.audio[0], step.new_ids) == ["pe1"]
    step = await p.audio_more(job, 0)
    assert step.new_ids == []

    job = await waiting(p, "perro = dog")
    step = await p.audio_more(job, 0)
    p.drop_audio(job, step)
    left = {f.name for f in p.media_dir(job.id).iterdir() if f.name.startswith("forvo")}
    assert left == set(job.audio[0]["files"].values())


async def test_other_word_starts_a_fresh_list(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p, "echar de menos = to miss")
    job = p.commit_audio(job, await p.audio_more(job, 0), [11])
    step = await p.audio_other_word(job, 0, "extrañar")
    assert step.new_word and p.asked[-1] == "extrañar"
    job = p.commit_audio(job, step, [21, 22, 23])
    term = job.audio[0]
    assert term["word"] == "extrañar" and len(term["batches"]) == 1 and term["album_ids"] == [21, 22, 23]
    assert job.audio_files[0].startswith(f"forvo_extranar_{job.id}_")

    step = await p.audio_other_word(job, 0, "despensa")  # Forvo has nothing
    assert step.new_ids == [] and step.term["options"] == []
    step = await p.audio_other_word(job, 0, "roto")  # Forvo fails
    assert step.new_ids == [] and step.warnings == ["Audio: Forvo daily request limit reached"]


async def test_stale_list_is_fetched_again(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    audio = job.audio
    audio[0]["fetched_at"] = "2026-01-01T00:00:00+00:00"
    job = p.store.update(job.id, audio=audio)
    p.link_version["v"] = 2
    before = p.store.count_forvo_request()
    step = await p.audio_more(job, 0)
    assert p.asked == ["gato", "gato"] and p.store.count_forvo_request() == before + 2  # the refresh counted
    name = step.term["files"][str(step.new_ids[0])]
    assert (p.media_dir(job.id) / name).read_bytes().endswith(b"?v=2")


async def test_refused_link_is_fetched_again_once(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    p.expired.update(f"https://audio.test/gato/{u}.mp3?v=1" for u in ("cl1", "es1"))
    p.link_version["v"] = 2
    step = await p.audio_more(job, 0)
    assert p.asked == ["gato", "gato"]
    assert users(step.term, step.new_ids) == ["cl1", "es1", "mx1"] and step.warnings == []

    # A link that stays refused after the refresh is left out.
    p.expired.add("https://audio.test/gato/pe1.mp3?v=2")
    job = p.commit_audio(job, step, [])
    step = await p.audio_more(job, 0)
    assert step.new_ids == [] and step.warnings == ["Audio: 1 recording(s) of “gato” could not be downloaded"]


async def test_batches_and_tick_survive_a_restart(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    job = p.audio_tick(p.commit_audio(job, await p.audio_more(job, 0), [5]), 0, 2)
    reopened = JobStore(p.settings.db_path)
    try:
        assert reopened.get(job.id).audio == job.audio
    finally:
        reopened.close()


@respx.mock
async def test_points_are_given_when_the_note_is_added(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p, "la alacena, la mesa = cupboard, table")
    job = p.commit_audio(job, await p.audio_more(job, 0), [])  # alacena: More once, cl1 ticked
    job = p.audio_tick(job, 1, 2)  # mesa: ar2
    await p.choose(job, None)
    anki_mock()
    await p.try_add(job.id)
    assert p.store.get(job.id).state is State.ADDED
    scores = p.store.speaker_scores("es")
    # alacena: ar1 ar2 ar3 passed, cl1 picked. mesa: ar2 picked.
    assert scores == {"ar1": -1, "ar2": 0, "ar3": -1, "cl1": 1}
    rows = {r["username"]: (r["picks"], r["passes"]) for r in p.store.speakers("es")}
    assert rows == {"ar1": (0, 1), "ar2": (1, 1), "ar3": (0, 1), "cl1": (1, 0)}


async def test_no_points_when_cancelled(forvo_pipeline):
    p = forvo_pipeline
    job = await waiting(p)
    job = p.commit_audio(job, await p.audio_more(job, 0), [])
    await p.cancel(job.id)
    assert p.store.speakers("es") == []


def test_scores_are_capped(tmp_path):
    store = JobStore(tmp_path / "x.db")
    store.mark_added(0, "es", [("a", 1)] * 40 + [("b", -1)] * 40, 36)
    assert store.speaker_scores("es") == {"a": 36, "b": -36}
    store.mark_added(0, "es", [("a", -1)] * 13, 36)
    assert store.speaker_scores("es")["a"] == 23  # tier 1 again after 13 points
    store.close()


async def test_no_key_means_no_requests(make_pipeline):
    p = make_pipeline()
    job = await p.enrich(intake(p))
    assert job.audio_files == []
    assert p.store.count_forvo_request() == 1  # nothing counted before


@respx.mock
async def test_add_uploads_audio_and_fills_pronunciation(forvo_pipeline):
    p = forvo_pipeline
    job = await p.enrich(intake(p, "la alacena, la mesa = cupboard, table"))
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    await p.choose(p.store.get(job.id), None)

    calls = anki_mock()
    await p.try_add(job.id)
    assert [c["action"] for c in calls] == [
        "findNotes", "findNotes", "findNotes", "storeMediaFile", "storeMediaFile", "addNote",
        "removeTags",
    ]
    names = [c["params"]["filename"] for c in calls[3:5]]
    assert names == job.audio_files
    assert names[0].startswith("forvo_alacena_") and names[1].startswith("forvo_mesa_")
    assert base64.b64decode(calls[3]["params"]["data"]).startswith(b"ID3")
    fields = calls[5]["params"]["note"]["fields"]
    assert fields["Pronunciation"] == f"[sound:{names[0]}] [sound:{names[1]}]"


# --- m8: duplicate check ---


def test_duplicate_query_is_whole_words_in_any_note_type():
    assert duplicate_query(SPANISH, "echar de menos") == (
        r'deck:"Spanish" ("Word:re:(?:^|\W)echar(?:\s|&nbsp;)+de(?:\s|&nbsp;)+menos(?:\W|$)")'
    )
    two = replace(SPANISH, deck="My_deck", other_word_fields=("Front", "Word"))
    assert duplicate_query(two, 'a.b"c') == (
        r'deck:"My\_deck" ("Word:re:(?:^|\W)a\.b\"c(?:\W|$)" OR "Front:re:(?:^|\W)a\.b\"c(?:\W|$)")'
    )


async def enriched(p, text="la alacena, la despensa"):
    return await p.enrich(intake(p, text))


@respx.mock
async def test_duplicate_before_picker_asks(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    calls = anki_mock(existing={7: ("la <b>alacena</b>", "cupboard &amp; shelf")})
    matches = await p.check_before_picker(job)
    assert matches == [Match("la alacena", "cupboard & shelf")]
    assert [c["params"]["query"] for c in calls if c["action"] == "findNotes"] == [
        duplicate_query(SPANISH, "alacena"),
        duplicate_query(SPANISH, "despensa"),
    ]
    assert p.store.get(job.id).state is State.CONFIRM_DUPLICATE


@respx.mock
async def test_no_duplicate_means_no_question(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    anki_mock()
    assert await p.check_before_picker(job) == []
    assert p.store.get(job.id).state is State.ENRICHED


@respx.mock
async def test_anki_closed_defers_the_check(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    respx.post(ANKI).mock(side_effect=httpx.ConnectError("refused"))
    assert await p.check_before_picker(job) == []
    assert p.store.get(job.id).state is State.ENRICHED


@respx.mock
async def test_add_anyway_before_picker_goes_back_and_skips_the_check(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    anki_mock(existing={7: ("alacena", "cupboard")})
    await p.check_before_picker(job)

    assert p.decide_duplicate(job.id, add_anyway=True) is State.ENRICHED
    job = p.store.get(job.id)
    assert job.allow_duplicate
    respx.reset()
    assert await p.check_before_picker(job) == []  # no Anki call: respx would refuse it
    assert p.decide_duplicate(job.id, add_anyway=False) is None  # second tap


@respx.mock
async def test_cancel_removes_media(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    anki_mock(existing={7: ("alacena", "cupboard")})
    await p.check_before_picker(job)
    assert p.decide_duplicate(job.id, add_anyway=False) is State.CANCELLED
    assert p.store.get(job.id).state is State.CANCELLED
    assert not p.media_dir(job.id).exists()


@respx.mock
async def test_duplicate_found_just_before_add(make_pipeline):
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    await p.choose(p.store.get(job.id), 1)

    calls = anki_mock(existing={7: ("el gato", "cat")})
    with pytest.raises(DuplicateFound) as info:
        await p.try_add(job.id)
    assert info.value.matches == [Match("el gato", "cat")]
    assert "addNote" not in [c["action"] for c in calls]
    job = p.store.get(job.id)
    assert job.state is State.CONFIRM_DUPLICATE_READY
    assert p.media_dir(job.id).exists()  # the chosen picture is kept for "Add anyway"
    assert await p.try_add(job.id) is None  # the retry loop leaves it alone

    assert p.decide_duplicate(job.id, add_anyway=True) is State.READY
    calls.clear()
    assert (await p.try_add(job.id)).state is State.ADDED
    assert [c["action"] for c in calls] == ["findNotes", "storeMediaFile", "addNote", "removeTags"]
    assert calls[2]["params"]["note"]["options"] == {"allowDuplicate": True, "duplicateScope": "deck"}


@respx.mock
async def test_anki_refusing_a_duplicate_asks_too(make_pipeline):
    p = make_pipeline()
    job = intake(p, "gato = cat")
    p.store.update(job.id, state=State.READY)
    anki_mock(add_error="cannot create note because it is a duplicate")
    with pytest.raises(DuplicateFound) as info:
        await p.try_add(job.id)
    assert info.value.matches == []
    assert p.store.get(job.id).state is State.CONFIRM_DUPLICATE_READY


# --- m9: /cancel ---


async def test_cancel_waiting_job_removes_media(make_pipeline):
    p = make_pipeline()
    job = await enriched(p)
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    cancelled, job = await p.cancel(job.id)
    assert cancelled and job.state is State.CANCELLED
    assert not p.media_dir(job.id).exists()
    assert not await p.choose(job, 1)  # an old keyboard tap does nothing now


async def test_cancel_clears_failed_but_not_added(make_pipeline):
    p = make_pipeline()
    failed = intake(p, "uno")
    p.store.update(failed.id, state=State.FAILED, error="DeepL failed")
    assert (await p.cancel(failed.id))[0]

    added = intake(p, "dos")
    p.store.update(added.id, state=State.ADDED)
    cancelled, job = await p.cancel(added.id)
    assert not cancelled and job.state is State.ADDED
    assert await p.cancel(999) == (False, None)


async def test_cancel_during_enrich_wins(make_pipeline, monkeypatch):
    p = make_pipeline()
    job = intake(p)
    original = pipeline_mod.find_candidates

    async def cancel_midway(*args, **kwargs):
        await p.cancel(job.id)
        return await original(*args, **kwargs)

    monkeypatch.setattr(pipeline_mod, "find_candidates", cancel_midway)
    job = await p.enrich(job)
    assert job.state is State.CANCELLED
    assert not p.media_dir(job.id).exists()


# --- review fixes ---


@respx.mock
async def test_add_that_timed_out_is_not_added_twice(make_pipeline):
    """#1: addNote reached Anki but its reply was lost; the retry finds the note by tag."""
    p = make_pipeline()
    job = intake(p, "gato = cat")
    p.store.update(job.id, state=State.READY)
    calls = anki_mock(existing={7: ("gato", "cat")}, tagged=[555])
    added = await p.try_add(job.id)
    assert added.state is State.ADDED
    assert [c["action"] for c in calls] == ["findNotes", "removeTags"]  # no duplicate question
    assert calls[1]["params"] == {"notes": [555], "tags": job_tag(job)}


def test_job_tags_differ_across_databases(tmp_path):
    a, b = JobStore(tmp_path / "a.db"), JobStore(tmp_path / "b.db")
    ja = a.create(1, 2, "gato", parse_entry("gato", "es"), DECK)
    jb = b.create(1, 2, "gato", parse_entry("gato", "es"), DECK)
    b.update(jb.id, created_at="2026-12-18T09:00:00+00:00")
    assert ja.id == jb.id
    assert job_tag(ja) != job_tag(b.get(jb.id))
    assert re.fullmatch(r"telegram-bot-job-1-\d{14}", job_tag(ja))
    a.close()
    b.close()


@respx.mock
async def test_missing_media_fails_only_that_job(make_pipeline):
    """#2: a broken READY job is marked FAILED instead of blocking the queue."""
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    await p.choose(p.store.get(job.id), 1)
    p.remove_media(job.id)
    anki_mock()
    with pytest.raises(AddFailed):
        await p.try_add(job.id)
    job = p.store.get(job.id)
    assert job.state is State.FAILED and job.error.startswith("FileNotFoundError")


async def test_unexpected_fetch_error_fails_the_job(make_pipeline, monkeypatch):
    """#3: any error while fetching ends in FAILED, and the audio task is not left running."""
    p = make_pipeline()

    async def boom(*args, **kwargs):
        raise RuntimeError("decompression bomb")

    monkeypatch.setattr(pipeline_mod, "find_candidates", boom)
    job = intake(p)
    with pytest.raises(RuntimeError):
        await p.enrich(job)
    job = p.store.get(job.id)
    assert job.state is State.FAILED and job.error == "RuntimeError: decompression bomb"


async def test_media_names_are_unique_per_file(forvo_pipeline):
    """#4: names never repeat, so Anki never overwrites another note's file."""
    p = forvo_pipeline
    first = await p.enrich(intake(p, "gato"))
    second = await p.enrich(intake(p, "gato"))
    assert first.audio_files[0] != second.audio_files[0]
    names = {pipeline_mod.media_name("pic", "gato", 1, "jpg") for _ in range(50)}
    assert len(names) == 50


async def test_unusable_picture_is_not_selected(make_pipeline):
    """A picture that cannot be compressed is refused at the tap; the selection stays."""
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    assert await p.select_picture(p.store.get(job.id), 1) is None
    (p.media_dir(job.id) / "cand_0_2").write_bytes(b"not an image")
    problem = await p.select_picture(p.store.get(job.id), 2)
    assert problem == "Picture 2 can't be used. Pick another one."
    job = p.store.get(job.id)
    assert job.state is State.AWAITING_CHOICE and [c["n"] for c in job.picture_choice] == [1]


async def test_selection_survives_a_new_batch(make_pipeline):
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    assert await p.select_picture(p.store.get(job.id), 1, 0) is None
    first = p.store.get(job.id).picture_choice[0]["file"]
    # A new batch arrives: its candidates replace batch 0's files.
    p.store.update(job.id, image_batch=1)
    for f in p.media_dir(job.id).glob("cand_0_*"):
        f.unlink()
    assert await p.select_picture(p.store.get(job.id), 1, 0) == "These pictures were replaced; pick one of the newest."
    assert p.approve(p.store.get(job.id))
    job = p.store.get(job.id)
    assert job.state is State.READY and job.chosen_image == first
    assert (p.media_dir(job.id) / first).exists()


async def test_no_picture_deletes_the_selected_file(make_pipeline):
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    await p.select_picture(p.store.get(job.id), 1)
    first = p.store.get(job.id).picture_choice[0]["file"]
    assert await p.select_picture(p.store.get(job.id), None) is None
    assert p.store.get(job.id).picture_choice == []
    assert not (p.media_dir(job.id) / first).exists()
    assert p.approve(p.store.get(job.id))
    assert p.store.get(job.id).chosen_image is None
    assert not p.approve(p.store.get(job.id))  # a second Add


@respx.mock
async def test_several_pictures_reach_the_note_in_the_order_ticked(make_pipeline):
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    for number in (2, 1):
        assert await p.select_picture(p.store.get(job.id), number) is None
    job = p.store.get(job.id)
    assert [c["n"] for c in job.picture_choice] == [2, 1]
    second, first = files = [c["file"] for c in job.picture_choice]
    assert p.approve(job)
    calls = anki_mock(existing={})
    await p.try_add(job.id)
    note = next(c["params"]["note"] for c in calls if c["action"] == "addNote")
    assert note["fields"]["Picture"] == f'<img src="{second}"> <img src="{first}">'
    assert set(files) <= {c["params"]["filename"] for c in calls if c["action"] == "storeMediaFile"}


async def test_unticking_deletes_only_that_file(make_pipeline):
    p = make_pipeline()
    job = await enriched(p, "gato = cat")
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    for number in (1, 2):
        await p.select_picture(p.store.get(job.id), number)
    first, second = (p.media_dir(job.id) / c["file"] for c in p.store.get(job.id).picture_choice)
    assert await p.select_picture(p.store.get(job.id), 1) is None
    assert [c["n"] for c in p.store.get(job.id).picture_choice] == [2]
    assert second.exists() and not first.exists()


# --- m15: the deck's fields decide what is fetched and filled ---


def intake_for(p, deck, text):
    return p.store.create(1, 10, text, parse_entry(text, deck.language), Deck(1, deck, None))


class RecordingTranslator(FakeTranslator):
    def __init__(self, fail=False):
        super().__init__(fail)
        self.calls = []
        self.contexts = []

    async def translate(self, texts, source, target, context=None):
        self.calls.append((texts, source, target))
        self.contexts.append(context)
        return await super().translate(texts, source, target)


@respx.mock
async def test_deck_with_word_and_audio_only(forvo_pipeline):
    p = forvo_pipeline
    p.translator = RecordingTranslator(fail=True)  # must not be needed
    job = await p.enrich(intake_for(p, ENGLISH, "to miss"))
    assert (job.state, job.translation, job.image_query, job.image_candidates) == (State.ENRICHED, None, None, [])
    assert p.translator.calls == [] and p.asked == ["miss"]
    p.store.update(job.id, state=State.AWAITING_CHOICE)
    assert await p.choose(p.store.get(job.id), None)
    calls = anki_mock(existing={})
    job = await p.try_add(job.id)
    note = next(c["params"]["note"] for c in calls if c["action"] == "addNote")
    assert (note["deckName"], note["modelName"]) == ("British English", "Basic")
    assert note["fields"] == {"Front": "to miss", "Back": f"[sound:{job.audio_files[0]}]"}
    assert format_summary(job) == "✅ Added: to miss"
    assert {r["language"] for r in p.store.speakers()} == {"en"}


async def test_no_audio_field_means_no_forvo(forvo_pipeline):
    deck = replace(SPANISH, fields={"Word": ["word"], "Translation": ["translation"]})
    job = await forvo_pipeline.enrich(intake_for(forvo_pipeline, deck, "gato"))
    assert (job.translation, job.audio, forvo_pipeline.asked) == ("gato-en", [], [])


@pytest.mark.parametrize("language, fields, target, text, query, targets", [
    # An English deck searches the word itself, whatever it is translated to.
    ("en", {"F": ["word"], "B": ["picture"]}, "EN-US", "the cat", "cat", []),
    ("en", {"F": ["word"], "B": ["picture", "translation"]}, "ES", "the cat", "cat", ["ES"]),
    # No translation field: translated for the search only, unless the user gave it.
    ("pt", {"F": ["word"], "B": ["picture"]}, "EN-US", "o gato", "gato-en", ["EN-US"]),
    ("pt", {"F": ["word"], "B": ["picture"]}, "EN-US", "o gato = cat", "cat", []),
    # Translated into English: the translation, as it is.
    ("es", {"F": ["word"], "B": ["picture", "translation"]}, "EN-GB", "el gato", "gato-en", ["EN-GB"]),
    ("es", {"F": ["word"], "B": ["picture"]}, "EN-US", "el gato = кіт", "кіт", []),
    # Translated into anything else: one more request, for the English.
    ("es", {"F": ["word"], "B": ["picture", "translation"]}, "UK", "el gato", "gato-en", ["UK", "EN-US"]),
])
async def test_what_pictures_are_searched_for(make_pipeline, language, fields, target, text, query, targets):
    translator = RecordingTranslator()
    p = make_pipeline(translator)
    deck = DeckConfig("D", "N", language, fields, translate_to=target)
    await p.enrich(intake_for(p, deck, text))
    assert p.searches == [query]
    assert [(source, t) for _, source, t in translator.calls] == [(language.upper(), t) for t in targets]


@pytest.mark.parametrize("target, source", [("UK", "UK"), ("PT-BR", "PT"), ("ES-419", "ES")])
async def test_own_translation_is_what_becomes_english(make_pipeline, target, source):
    translator = RecordingTranslator()
    p = make_pipeline(translator)
    deck = DeckConfig("D", "N", "es", {"F": ["word"], "B": ["picture", "translation"]}, translate_to=target)
    job = await p.enrich(intake_for(p, deck, "banco = лавка"))
    assert translator.calls == [(["лавка"], source, "EN-US")] and translator.contexts == ["banco"]
    assert p.searches == ["лавка-en"]
    assert (job.translation, job.translation_source) == ("лавка", "you")
    assert note_fields(job, None)["B"] == "лавка"


async def test_english_for_pictures_does_not_reach_the_note(make_pipeline):
    class Translator(FakeTranslator):
        async def translate(self, texts, source, target, context=None):
            return ["кіт" if target == "UK" else "the cat"]

    p = make_pipeline(Translator())
    deck = DeckConfig("D", "N", "es", {"F": ["word"], "B": ["picture", "translation"]}, translate_to="UK")
    job = await p.enrich(intake_for(p, deck, "el gato"))
    assert (job.translation, job.image_query, p.searches) == ("кіт", "cat", ["cat"])
    assert note_fields(job, None)["B"] == "кіт"


async def test_failed_english_searches_the_translation(make_pipeline):
    class Translator(FakeTranslator):
        async def translate(self, texts, source, target, context=None):
            if target == "UK":
                return ["кіт"]
            raise TranslationError("DeepL failed: timeout")

    p = make_pipeline(Translator())
    deck = DeckConfig("D", "N", "es", {"F": ["word"], "B": ["picture", "translation"]}, translate_to="UK")
    job = await p.enrich(intake_for(p, deck, "el gato"))
    assert job.state is State.ENRICHED and p.searches == ["кіт"]
    assert job.warnings[0] == "Pictures: not searched in English (DeepL failed: timeout)"


async def test_failed_search_translation_does_not_fail_the_job(make_pipeline):
    p = make_pipeline(FakeTranslator(fail=True))
    deck = DeckConfig("D", "N", "pt", {"F": ["word"], "B": ["picture"]})
    job = await p.enrich(intake_for(p, deck, "o gato"))
    assert job.state is State.ENRICHED and p.searches == ["gato"]
    assert "not searched in English" in job.warnings[0]


def test_fields_with_several_roles_or_none(tmp_path):
    store = JobStore(tmp_path / "x.db")
    deck = DeckConfig("D", "N", "en", {"Front": ["word"], "Back": ["audio", "picture"], "Extra": []})
    job = store.create(1, 2, "cat", parse_entry("cat", "en"), Deck(1, deck, None))
    job = store.update(job.id, audio_files=["a.mp3"])
    assert note_fields(job, ["p.jpg"]) == {"Front": "cat", "Back": '[sound:a.mp3] <img src="p.jpg">'}
    assert note_fields(job, None)["Back"] == "[sound:a.mp3]"
    store.close()


@respx.mock
async def test_renamed_field_stops_the_add(make_pipeline):
    """Anki would drop the field's content without an error."""
    p = make_pipeline()
    job = await p.enrich(intake(p))
    p.store.update(job.id, state=State.READY)
    calls = anki_mock(existing={}, fields=["Word", "Translation", "Sound", "Picture"])
    with pytest.raises(AnkiError, match="lacks fields: Pronunciation.*/setup"):
        await p.try_add(job.id)
    assert p.store.get(job.id).state is State.FAILED
    assert "addNote" not in [c["action"] for c in calls]
