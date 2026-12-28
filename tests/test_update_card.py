"""✏️ Update card: changing a card that is already in Anki (PLAN.md §28)."""

import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from PIL import Image

from anki_bot import card as cards
from anki_bot import media
from anki_bot.bot import (
    on_add, on_card_media, on_cancel_choice, on_duplicate, on_edit, on_more_translations, on_select, on_text,
    on_track, on_translation, on_undo, on_update_card, process, retry_ready,
)
from anki_bot.config import Settings
from anki_bot.parser import parse_entry
from anki_bot.pipeline import Pipeline
from anki_bot.store import JobStore, State
from deck_helpers import DECK, SPANISH
from test_bot import FakeBot, anyio_backend, picture_search, reply_message, tap  # noqa: F401

pytestmark = pytest.mark.anyio
ANKI = "http://anki.test:8765"


def image(size=(100, 80), kind="JPEG", noise=False):
    img = Image.effect_noise(size, 90).convert("RGB") if noise else Image.new("RGB", size, "orange")
    buf = io.BytesIO()
    img.save(buf, kind)
    return buf.getvalue()


class FakeAnki:
    """AnkiConnect with one collection that remembers what is written to it."""

    def __init__(self, **fields):
        self.notes = {7: {"Word": "el gato", "Translation": "cat", "Pronunciation": "", "Picture": "", **fields}}
        self.media, self.actions, self.closed, self.ignore_writes = {}, [], False, False

    def __call__(self, request):
        if self.closed:
            raise httpx.ConnectError("closed")
        body = json.loads(request.content)
        action, params = body["action"], body.get("params", {})
        self.actions.append(action)
        result = None
        if action == "findNotes":
            result = [] if params["query"].startswith("tag:") else list(self.notes)
        elif action == "notesInfo":
            result = [
                {"noteId": i, "modelName": "Picture Words", "fields": {k: {"value": v} for k, v in self.notes[i].items()}}
                if i in self.notes else {} for i in params["notes"]
            ]
        elif action == "retrieveMediaFile":
            data = self.media.get(params["filename"])
            result = base64.b64encode(data).decode() if data else False
        elif action == "storeMediaFile":
            self.media[params["filename"]] = base64.b64decode(params["data"])
            result = params["filename"]
        elif action == "updateNoteFields":
            if not self.ignore_writes:
                self.notes[params["note"]["id"]].update(params["note"]["fields"])
        else:
            raise AssertionError(f"unexpected {action}")
        return httpx.Response(200, json={"result": result, "error": None})


@pytest.fixture
def make(tmp_path):
    """make(anki, text) → (pipeline, bot, job): the duplicate question for ``text`` is on screen."""
    stores = []

    async def build(anki, text="gato = kitty", audio=False):
        respx.post(ANKI).mock(side_effect=anki)
        settings = Settings.from_env({"DATA_DIR": str(tmp_path), "ANKI_CONNECT_URL": ANKI})
        store = JobStore(settings.db_path)
        stores.append(store)
        store.seed_deck(SPANISH)
        p, bot = Pipeline(settings, store, None, http=None), FakeBot()
        entry = parse_entry(text, "es")
        job = store.create(1, 2, text, entry, DECK)
        cands = [{"file": f"cand_{i}", "source": "Pexels", "url": "u"} for i in (1, 2)]
        for c in cands:
            p._save(job.id, c["file"], image())
        terms = []
        if audio:
            options = [
                {"id": i, "username": f"u{i}", "country": "Argentina", "sex": "m", "tier": 0, "pathmp3": "x"}
                for i in (1, 2)
            ]
            files = {str(i): f"forvo_gato_1_{i}.mp3" for i in (1, 2)}
            for f in files.values():
                p._save(job.id, f, b"forvo")
            terms = [{"word": "gato", "fetched_at": "2026-12-28T00:00:00+00:00", "options": options, "batches": [[1, 2]],
                      "files": files, "ticked": 1, "no_audio": False, "album_ids": [], "error": None}]
        job = store.update(
            job.id, translation=entry.translation, translation_source="you", image_candidates=cands,
            audio=terms, state=State.ENRICHED,
        )
        await process(bot, p, job)
        assert store.get(job.id).state is State.CONFIRM_DUPLICATE
        return p, bot, store.get(job.id)

    yield build
    for s in stores:
        s.close()


def ctx(bot, p, **extra):
    return SimpleNamespace(bot=bot, bot_data={"pipeline": p}, **extra)


async def press(handler, data, bot, p):
    update, answers = tap(data)
    await handler(update, ctx(bot, p))
    return answers


async def load(p, bot, job):
    await press(on_update_card, f"dup_upd:{job.id}:7", bot, p)
    return p.store.get(job.id)


async def save(p, bot, job):
    await press(on_add, f"add:{job.id}", bot, p)
    return p.store.get(job.id)


def buttons(bot):
    markup = [k["reply_markup"] for _, _, k in bot.calls if k.get("reply_markup") is not None][-1]
    return [b.text for row in markup.inline_keyboard for b in row]


# --- the fields ---


def rewrite(fields, deck=SPANISH, **changes):
    empty = dict(image_changes={}, sound_changes={}, new_images=[], new_sounds=[], new_translation=None, comment=None)
    return cards.rewrite(fields, deck, **{**empty, **changes})


@pytest.mark.parametrize("before, after", [
    ("cat", "kitty"),
    ("", "kitty"),
    ('<img src="a.jpg"><br>to&nbsp;hire', '<img src="a.jpg"><br>kitty'),
    ("<div>cat</div><div>(milk)</div>", "<div>kitty</div><div>(milk)</div>"),
    ('cat <img src="a.jpg">', 'kitty <img src="a.jpg">'),
    ('<img src="a.jpg">cat', '<img src="a.jpg"> kitty'),
    ("[sound:achoo.mp3]", "[sound:achoo.mp3]<br>kitty"),
])
def test_only_the_translation_line_changes(before, after):
    assert rewrite({"Translation": before}, new_translation="kitty") == {"Translation": after}


@pytest.mark.parametrize("before, changes, new, after", [
    ('<img src="a.jpg"><br><img src="b.gif">', {("Picture", 0): None}, [], '<img src="b.gif">'),
    ('<img src="a.jpg"><br><img src="b.gif">', {("Picture", 1): "b.webp"}, [], '<img src="a.jpg"><br><img src="b.webp">'),
    ('<img src="a.jpg"><br>to&nbsp;love', {("Picture", 0): None}, ["n.jpg"], 'to&nbsp;love <img src="n.jpg">'),
    ('<img src="a.jpg"><br>to&nbsp;love', {}, ["n.jpg"], '<img src="a.jpg"> <img src="n.jpg"><br>to&nbsp;love'),
    ("", {}, ["n.jpg", "m.jpg"], '<img src="n.jpg"> <img src="m.jpg">'),
    ("<br>", {}, ["n.jpg"], '<img src="n.jpg">'),
])
def test_pictures_are_edited_in_place(before, changes, new, after):
    assert rewrite({"Picture": before}, image_changes=changes, new_images=new) == {"Picture": after}


def test_recordings_and_comment():
    fields = {"Pronunciation": "[sound:a.mp3] / [sound:b.mp3]"}
    assert rewrite(fields, sound_changes={("Pronunciation", 1): None}, new_sounds=["n.mp3"]) == {
        "Pronunciation": "[sound:a.mp3] [sound:n.mp3] / "
    }
    assert rewrite({"Word": "Verdade?<br>[sound:a.mp3]"}, sound_changes={("Word", 0): None}) == {"Word": "Verdade?<br>"}
    from dataclasses import replace
    deck = replace(SPANISH, fields={**SPANISH.fields, "Extra": ["comment"]})
    assert rewrite({"Extra": "mine"}, deck, comment="a < b") == {"Extra": "mine<br>a &lt; b"}
    assert rewrite({"Extra": "mine<br>a &lt; b"}, deck, comment="a < b") == {}


def test_what_is_found_on_a_card():
    fields = {
        "Word": "Verdade?<br>[sound:w.mp3]", "Pronunciation": "[sound:clip.mkv]",
        "Translation": '<img src="a%20b.jpg"><br>to&nbsp;hire[sound:en.mp3]',
        "Picture": '<img alt="x" src=\'c&amp;d.gif\'><img src="https://x.test/e.jpg"><IMG SRC=f.png>',
    }
    found = [(p["field"], p["index"], p["src"]) for p in cards.pictures(fields, SPANISH)]
    assert found == [("Picture", 0, "c&d.gif"), ("Picture", 1, None), ("Picture", 2, "f.png"), ("Translation", 0, "a%20b.jpg")]
    assert cards.file_names("a%20b.jpg") == ["a%20b.jpg", "a b.jpg"]
    assert [(s["field"], s["src"]) for s in cards.sounds(fields, SPANISH)] == [("Word", "w.mp3")]
    assert cards.translation(fields, SPANISH) == "to hire"
    assert cards.translation({"Translation": '<img src="a.jpg">'}, SPANISH) is None


# --- the size limit ---


async def test_shrink_only_well_above_the_limit(monkeypatch):
    big = image((900, 700), "PNG", noise=True)
    small, ext = await media.shrink(big, 480, 60)
    assert ext == "jpg" and len(small) < len(big) and max(Image.open(io.BytesIO(small)).size) == 480
    # 60 KB is the limit and 90 KB the point where it is worth it.
    monkeypatch.setattr(media, "compress", lambda *a: b"small")
    padded = image() + b"\0" * (89 * 1024)
    assert len(padded) <= 90 * 1024 and await media.shrink(padded, 480, 60) is None
    assert await media.shrink(padded + b"\0" * 2048, 480, 60) == (b"small", "jpg")


async def test_shrink_keeps_an_animation_whole(monkeypatch):
    frames = [Image.new("RGB", (40, 40), (n, 0, 0)) for n in range(3)]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
    gif, asked = buf.getvalue(), []

    async def to_webp(data, seconds=6):
        asked.append(seconds)
        return b"webp"

    monkeypatch.setattr(media, "to_webp", to_webp)
    assert await media.shrink(gif, 480, 60) is None and asked == []
    assert await media.shrink(gif + b"\0" * (600 * 1024), 480, 60) == (b"webp", "webp") and asked == [None]

    async def fails(data, seconds=6):
        raise media.MediaError("no")

    monkeypatch.setattr(media, "to_webp", fails)
    assert await media.shrink(gif + b"\0" * (600 * 1024), 480, 60) is None


# --- in Telegram ---


@respx.mock
async def test_everything_starts_as_the_card_has_it(make):
    anki = FakeAnki(Picture='<img src="a.jpg"> <img src="b.jpg">', Pronunciation="[sound:s.mp3]")
    anki.media = {"a.jpg": image(), "b.jpg": image(), "s.mp3": b"mp3"}
    before = dict(anki.notes[7])
    p, bot, job = await make(anki, audio=True)
    assert buttons(bot) == ["✏️ Update card", "Add anyway", "Cancel"]
    job = await load(p, bot, job)
    assert job.state is State.AWAITING_CHOICE and job.translation == "cat"
    shown = buttons(bot)
    assert {"✓ 🔊 Card 1", "✓ Card 1", "✓ Card 2", "✓ cat", "kitty", "✅ Save"} <= set(shown)
    text = bot.calls[-1][1][1]
    assert "Updating the card <b>el gato</b>" in text and "🖼 Card 1, card 2" in text and "no audio" in text
    captions = [m.caption for name, args, _ in bot.calls if name == "send_media_group" for m in args[1]]
    assert captions[:2] == ["Card 1", "Card 2"]

    job = await save(p, bot, job)
    assert job.state is State.ADDED and anki.notes[7] == before
    assert "updateNoteFields" not in anki.actions and "addNote" not in anki.actions
    assert bot.calls[-1][1][1] == "✅ Updated: el gato · nothing to change"
    assert not p.media_dir(job.id).exists()


@respx.mock
async def test_changes_are_saved_and_undone(make):
    anki = FakeAnki(Picture='<img src="a.jpg"><br><img src="b.jpg">', Pronunciation="[sound:s.mp3]", Extra="mine")
    anki.media = {"a.jpg": image(), "b.jpg": image(), "s.mp3": b"mp3"}
    before = dict(anki.notes[7])
    p, bot, job = await make(anki, audio=True)
    await load(p, bot, job)
    await press(on_card_media, f"cardpic:{job.id}:0", bot, p)
    await press(on_select, f"pick:{job.id}:0:2", bot, p)
    await press(on_track, f"aud:{job.id}:0:2", bot, p)
    await press(on_translation, f"tr:{job.id}:1", bot, p)
    current = p.store.get(job.id)
    assert current.card["sounds"][0]["keep"] is False  # one recording or the other
    job = await save(p, bot, job)
    new_picture = job.chosen_image
    after = anki.notes[7]
    assert after["Picture"] == f'<img src="b.jpg"> <img src="{new_picture}">'
    assert after["Pronunciation"] == "[sound:forvo_gato_1_2.mp3]"
    assert (after["Translation"], after["Word"], after["Extra"]) == ("cat, kitty", "el gato", "mine")
    assert {"a.jpg", "s.mp3"} <= set(anki.media)  # never deleted
    assert buttons(bot) == ["↩️ Undo"]
    assert [(r["username"], r["score"]) for r in p.store.speakers()] == [("u2", 1)]

    answers = await press(on_undo, f"undo:{job.id}", bot, p)
    assert anki.notes[7] == before and "↩️ Undone: el gato" in answers[-1][1]
    assert (await press(on_undo, f"undo:{job.id}", bot, p)) == ["This one is already handled."]


@respx.mock
async def test_undo_leaves_later_changes_alone(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    await load(p, bot, job)
    await press(on_translation, f"tr:{job.id}:1", bot, p)
    await save(p, bot, job)
    anki.closed = True
    assert "Open Anki first" in (await press(on_undo, f"undo:{job.id}", bot, p))[0]
    anki.closed = False
    anki.notes[7]["Translation"] = "by hand"
    assert "changed in Anki since" in (await press(on_undo, f"undo:{job.id}", bot, p))[0]
    assert anki.notes[7]["Translation"] == "by hand"


@respx.mock
async def test_a_big_picture_is_replaced_by_a_smaller_copy(make):
    anki = FakeAnki(Picture='<img src="big.png">')
    anki.media = {"big.png": image((900, 700), "PNG", noise=True)}
    original = anki.media["big.png"]
    p, bot, job = await make(anki)
    await load(p, bot, job)
    assert "🗜 Card 1:" in bot.calls[-1][1][1]
    await save(p, bot, job)
    (found,) = cards.pictures(anki.notes[7], SPANISH)
    assert found["src"].startswith("pic_gato_") and len(anki.media[found["src"]]) < len(original)
    assert anki.media["big.png"] == original


@respx.mock
async def test_what_cannot_be_read_stays(make):
    anki = FakeAnki(
        Picture='<img src="gone.jpg"><img src="https://x.test/w.jpg"><img src="a.jpg">', Pronunciation="[sound:gone.mp3]"
    )
    anki.media = {"a.jpg": image()}
    p, bot, job = await make(anki)
    job = await load(p, bot, job)
    assert len(job.card["pictures"]) == 1 and sum("stays as it is" in w for w in job.warnings) == 3
    await press(on_card_media, f"cardpic:{job.id}:0", bot, p)
    await save(p, bot, job)
    assert anki.notes[7]["Picture"] == '<img src="gone.jpg"><img src="https://x.test/w.jpg">'
    assert anki.notes[7]["Pronunciation"] == "[sound:gone.mp3]"


@respx.mock
async def test_a_picture_only_card_gets_no_translation_unasked(make):
    anki = FakeAnki(Translation="")
    p, bot, job = await make(anki)
    job = await load(p, bot, job)
    assert job.translation is None and "kitty" in buttons(bot)
    # A comment alone does not ask DeepL either: the translator here is None and would fail.
    await press(on_edit, f"edit:{job.id}", bot, p)
    message = reply_message("gato :: note", bot.next_id, [])
    await on_text(SimpleNamespace(effective_message=message), ctx(bot, p))
    assert p.store.get(job.id).translation is None and p.store.get(job.id).entry.comment == "note"


@respx.mock
async def test_the_offered_translation_can_be_ticked_and_unticked(make):
    anki = FakeAnki(Translation="")
    p, bot, job = await make(anki)
    await load(p, bot, job)
    for expected in ("kitty", None, "kitty"):
        await press(on_translation, f"tr:{job.id}:0", bot, p)
        assert p.store.get(job.id).translation == expected
    await save(p, bot, job)
    assert anki.notes[7]["Translation"] == "kitty"


@respx.mock
async def test_the_last_translation_of_a_card_stays_ticked(make):
    p, bot, job = await make(FakeAnki())
    await load(p, bot, job)
    assert "Tick another one first" in (await press(on_translation, f"tr:{job.id}:0", bot, p))[0]


@respx.mock
async def test_more_translations_keep_the_cards_own(make, monkeypatch):
    from anki_bot import dictionary

    p, bot, job = await make(FakeAnki())
    await load(p, bot, job)

    async def senses(*args):
        return [{"text": "a tool", "pos": "noun"}, {"text": "a pet", "pos": "noun"}]

    class Translator:
        async def translate(self, texts, source, target, context=None):
            return ["jack" if context == "a tool" else "cat"]

    monkeypatch.setattr(dictionary, "senses_of", senses)
    p.translator = Translator()
    await press(on_more_translations, f"trmore:{job.id}", bot, p)
    job = p.store.get(job.id)
    assert [o["text"] for o in job.translations["options"]] == ["cat", "kitty", "jack"]
    assert job.translations["ticked"] == [0] and job.translation == "cat"


@respx.mock
async def test_a_card_changed_meanwhile_is_not_overwritten(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    await load(p, bot, job)
    await press(on_translation, f"tr:{job.id}:1", bot, p)
    anki.notes[7]["Translation"] = "tomcat"
    job = await save(p, bot, job)
    assert job.state is State.CONFIRM_DUPLICATE_READY and anki.notes[7]["Translation"] == "tomcat"
    assert buttons(bot) == ["🔄 Load it again", "Cancel"]
    job = await load(p, bot, job)
    assert job.state is State.AWAITING_CHOICE
    assert [o["text"] for o in job.translations["options"]] == ["tomcat", "cat, kitty"]
    assert job.translation == "cat, kitty"  # what the user had chosen
    await save(p, bot, job)
    assert anki.notes[7]["Translation"] == "cat, kitty"


@respx.mock
async def test_anki_closed(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    anki.closed = True
    job = await load(p, bot, job)
    assert job.state is State.CONFIRM_DUPLICATE and "Open Anki first" in bot.calls[-1][1][1] and not p.busy
    anki.closed = False
    await load(p, bot, job)
    await press(on_translation, f"tr:{job.id}:1", bot, p)
    anki.closed = True
    job = await save(p, bot, job)
    assert job.state is State.READY and "waiting for Anki" in bot.calls[-1][1][1]
    anki.closed = False
    await retry_ready(ctx(bot, p))
    assert p.store.get(job.id).state is State.ADDED and anki.notes[7]["Translation"] == "cat, kitty"


@respx.mock
async def test_a_write_that_anki_drops_or_a_deleted_card_is_reported(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    await load(p, bot, job)
    await press(on_translation, f"tr:{job.id}:1", bot, p)
    anki.ignore_writes = True
    job = await save(p, bot, job)
    assert job.state is State.FAILED and "card was not updated" in bot.calls[-1][1][1]


@respx.mock
async def test_a_card_deleted_before_the_tap(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    anki.notes.clear()
    job = await load(p, bot, job)
    assert job.state is State.CONFIRM_DUPLICATE and "not in Anki any more" in bot.calls[-1][1][1]


@respx.mock
async def test_the_word_itself_comes_before_phrases(make):
    anki = FakeAnki()
    anki.notes = {
        3: {"Word": "gato por liebre", "Translation": "a rip-off", "Pronunciation": "", "Picture": ""}, **anki.notes,
    }
    p, bot, job = await make(anki)
    text = next(args[1] for name, args, _ in bot.calls if name == "send_message")
    assert text.index("el gato") < text.index("gato por liebre")
    assert buttons(bot) == ["✏️ Update 1", "✏️ Update 2", "Add anyway", "Cancel"]


@respx.mock
async def test_another_word_is_refused_and_cancel_changes_nothing(make):
    anki = FakeAnki()
    p, bot, job = await make(anki)
    await load(p, bot, job)
    await press(on_edit, f"edit:{job.id}", bot, p)
    sent = []
    await on_text(SimpleNamespace(effective_message=reply_message("perro", bot.next_id, sent)), ctx(bot, p))
    assert "can only be changed in Anki" in sent[0] and p.store.get(job.id).word == "gato"
    await press(on_cancel_choice, f"no:{job.id}", bot, p)
    assert p.store.get(job.id).state is State.CANCELLED and "updateNoteFields" not in anki.actions


@respx.mock
async def test_add_anyway_still_adds(make):
    p, bot, job = await make(FakeAnki())
    await press(on_duplicate, f"dup_yes:{job.id}", bot, p)
    assert p.store.get(job.id).state is State.AWAITING_CHOICE and "✅ Add" in buttons(bot)
