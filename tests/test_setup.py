"""/setup and the topics (PLAN.md §16.3–16.4)."""

from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, NetworkError

from anki_bot import setup as setup_mod
from anki_bot.anki import AnkiUnavailable
from anki_bot.bot import notify, on_text
from anki_bot.config import Settings
from anki_bot.decks import DeckConfig
from anki_bot.parser import parse_entry
from anki_bot.pipeline import Pipeline, note_fields
from anki_bot.setup import cmd_setup, on_setup, suggest_roles
from anki_bot.store import JobStore, State
from anki_bot.topics import inbox_thread, replied_message, topic_name
from deck_helpers import ENGLISH, SPANISH
from test_bot import FakeBot

pytestmark = pytest.mark.anyio

MODELS = {
    "Basic": ["Front", "Back"],
    "Picture Words": ["Word", "Translation", "Pronunciation", "Picture", "Extra"],
}
NOTES = {  # (deck, note type) → notes
    ("British English", "Basic"): [{"Front": "cat", "Back": "[sound:cat.mp3]"}] * 3,
    ("Spanish", "Picture Words"): [{"Word": "gato", "Translation": "cat", "Extra": ""}],
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeAnki:
    closed = False

    def __init__(self, url):
        pass

    async def __aenter__(self):
        if self.closed:
            raise AnkiUnavailable("closed")
        return self

    async def __aexit__(self, *exc):
        pass

    async def deck_names(self):
        return ["British English", "Harmonica", "Spanish"]

    async def model_names(self):
        return list(MODELS)

    async def model_field_names(self, model):
        return MODELS[model]

    async def find_notes(self, query):
        for (deck, model), notes in NOTES.items():
            if f'deck:"{deck}"' in query and f'note:"{model}"' in query:
                return [(deck, model, i) for i in range(len(notes))]
        return []

    async def notes_info(self, ids):
        return [
            {"fields": {n: {"value": v} for n, v in NOTES[deck, model][i].items()}} for deck, model, i in ids
        ]


class TopicBot(FakeBot):
    def __init__(self, topics=True, **fail):
        super().__init__(**fail)
        self.topics = topics
        self.next_thread = 1000

    async def get_me(self):
        return SimpleNamespace(has_topics_enabled=self.topics, username="test_bot")

    async def do_api_request(self, endpoint, api_kwargs):
        await self._call("do_api_request", endpoint, api_kwargs)
        self.topics = api_kwargs["has_topics_enabled"]

    async def create_forum_topic(self, chat_id, name):
        await self._call("create_forum_topic", chat_id, name)
        self.next_thread += 1
        return SimpleNamespace(message_thread_id=self.next_thread)

    async def edit_forum_topic(self, chat_id, thread, name):
        await self._call("edit_forum_topic", chat_id, (thread, name))

    async def delete_forum_topic(self, chat_id, thread):
        await self._call("delete_forum_topic", chat_id, thread)

    async def pin_chat_message(self, *a, **k):
        await self._call("pin_chat_message", *a, **k)

    def made(self, name):
        return [a[1] for n, a, _ in self.calls if n == name]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_mod, "AnkiClient", FakeAnki)
    monkeypatch.setattr(FakeAnki, "closed", False)
    settings = Settings.from_env({"DATA_DIR": str(tmp_path)})
    store = JobStore(settings.db_path)
    pipeline = Pipeline(settings, store, None, http=None)
    yield Chat(pipeline)
    store.close()


class Chat:
    """The user's side: sends /setup and taps buttons by their label."""

    def __init__(self, pipeline):
        self.pipeline, self.store = pipeline, pipeline.store
        self.bot = TopicBot()
        self.context = SimpleNamespace(bot=self.bot, bot_data={"pipeline": pipeline})
        self.text, self.markup, self.alerts, self.message_id = "", None, [], 500
        self.edit_fails = False

    async def setup(self, thread=None):
        async def reply_text(text, **kwargs):
            self.text, self.markup = text, kwargs.get("reply_markup")
            self.message_id += 1
            return SimpleNamespace(message_id=self.message_id)

        message = SimpleNamespace(chat_id=1, message_thread_id=thread, reply_text=reply_text)
        await cmd_setup(SimpleNamespace(effective_message=message), self.context)

    def buttons(self):
        return {b.text: b.callback_data for row in self.markup.inline_keyboard for b in row}

    async def tap_data(self, data):
        chat = self

        class Query:
            message = SimpleNamespace(message_id=chat.message_id)

            async def answer(self, text=None, show_alert=False):
                if show_alert:
                    chat.alerts.append(text)

            async def edit_message_text(self, text, parse_mode=None, reply_markup=None):
                if chat.edit_fails:
                    raise BadRequest("Message to edit not found")
                chat.text, chat.markup = text, reply_markup

            async def edit_message_reply_markup(self, markup):
                chat.markup = markup

        query = Query()
        query.data = data
        await on_setup(SimpleNamespace(callback_query=query), self.context)

    async def tap(self, *labels):
        for label in labels:
            buttons = self.buttons()
            key = next((b for b in buttons if b.removeprefix("✓ ") == label), None)
            assert key, f"no button {label!r} in {list(buttons)}"
            assert len(buttons[key].encode()) <= 64
            await self.tap_data(buttons[key])

    def job(self, deck, state, text="cat", thread=None):
        job = self.store.create(1, 2, text, parse_entry(text, deck.config.language), deck, thread or deck.thread_id)
        return self.store.update(job.id, state=state)


async def test_add_a_deck_from_start_to_topic(env):
    env.bot.topics = False
    await env.setup()
    assert "No decks yet" in env.text
    await env.tap("➕ Add a deck", "British English")
    # Every note type is offered, the one in use first; none is chosen.
    assert list(env.buttons())[:2] == ["Basic (3 in this deck)", "Picture Words"]
    await env.tap("Basic (3 in this deck)")
    assert not any(b.startswith("✓") for b in env.buttons())  # the language is never guessed
    await env.tap("🇬🇧 English")
    roles = [[b.text for b in row] for row in env.markup.inline_keyboard[:8]]
    assert roles == [
        ["▾ Front"], ["✓ Word", "Translation", "Audio"], ["Picture", "Comment"], ["Definition", "Synonyms"],
        ["▾ Back"], ["Word", "Translation", "✓ Audio"], ["Picture", "Comment"], ["Definition", "Synonyms"],
    ]
    await env.tap("Next →", "United Kingdom")
    assert "Back ← audio" in env.text and env.store.decks() == []  # nothing saved yet
    await env.tap("✅ Save")

    (deck,) = env.store.decks()
    assert deck.config == DeckConfig(
        "British English", "Basic", "en", {"Front": ["word"], "Back": ["audio"]}, forvo_country="United Kingdom"
    )
    assert env.bot.topics is True
    assert env.bot.made("create_forum_topic") == ["📥 Inbox", "🇬🇧 British English"]
    assert (inbox_thread(env.store), deck.thread_id) == (1001, 1002)
    summary = [k for n, _, k in env.bot.calls if n == "send_message"][-1]
    assert summary["message_thread_id"] == 1002
    assert env.bot.made("pin_chat_message") == [deck.summary_message_id]
    assert "https://t.me/test_bot/1002" in env.text


async def test_other_note_type_keeps_old_words_in_the_duplicate_check(env):
    await env.setup()
    await env.tap("➕ Add a deck", "British English", "Picture Words", "🇬🇧 English", "Next →",
                  "Spanish", "Best rated", "✅ Save")
    (deck,) = env.store.decks()
    assert deck.config.note_type == "Picture Words"
    assert deck.config.other_word_fields == ("Front",)
    assert deck.config.word_fields == ["Word", "Front"]
    assert (deck.config.translate_to, deck.config.forvo_country) == ("ES", None)


async def test_steps_follow_the_fields_and_back(env):
    await env.setup()
    await env.tap("➕ Add a deck", "Harmonica", "Basic", "🇪🇸 Spanish")
    fields = [b.callback_data for b in env.markup.inline_keyboard[1]]
    await env.tap_data(fields[1])  # Front: Word + Translation
    await env.tap_data("set:role:1:word")  # the word moves to Back
    session = env.context.bot_data["setup"]
    assert session.fields == {"Front": ["translation"], "Back": ["word"]}
    await env.tap_data("set:role:0:translation")
    await env.tap("Next →")
    assert session.step == "fields" and "first field" in env.alerts[-1]
    await env.tap_data("set:role:0:word")
    await env.tap("Next →")
    assert session.step == "summary"  # no translation, no audio: nothing more to ask
    await env.tap("← Back", "← Back", "← Back", "← Back", "← Back")
    assert "No decks yet" in env.text


async def test_second_tap_on_an_earlier_step_is_ignored(env):
    await env.setup()
    await env.tap("➕ Add a deck")
    await env.tap_data("set:pick:deck:0")
    await env.tap_data("set:pick:deck:0")
    assert env.context.bot_data["setup"].step == "type"


async def test_edit_renames_the_topic_and_updates_the_summary(env):
    deck_id = env.store.add_deck(SPANISH, 77)
    env.store.set_deck_summary(deck_id, 300)
    env.store.set_value("inbox_thread", "70")
    job = env.job(env.store.deck(deck_id), State.AWAITING_CHOICE)
    await env.setup(thread=77)  # in the deck's topic: straight to its settings
    assert "Which note type" in env.text
    assert "✓ Picture Words (1 in this deck)" in env.buttons()
    await env.tap("Picture Words (1 in this deck)", "🇪🇸 Spanish", "Next →", "English (American)", "Mexico", "✅ Save")
    deck = env.store.deck(deck_id)
    assert (deck.config.forvo_country, deck.thread_id) == ("Mexico", 77)
    assert env.bot.made("create_forum_topic") == []
    assert env.bot.made("edit_forum_topic") == [(77, "🇲🇽 Spanish")]
    assert [a[2] for n, a, _ in env.bot.calls if n == "edit_message_text"] == [300]
    assert env.store.get(job.id).deck == SPANISH  # a word in progress keeps the old settings


async def test_version_1_deck_gets_its_topic_on_edit(env):
    env.store.seed_deck(SPANISH)
    await env.setup()
    await env.tap("✏️ 🇦🇷 Spanish", "Picture Words (1 in this deck)", "🇪🇸 Spanish", "Next →",
                  "English (American)", "Argentina", "✅ Save")
    (deck,) = env.store.decks()
    assert deck.config == SPANISH and deck.thread_id == 1002


async def test_remove_deletes_the_topic_and_cancels_waiting_words(env):
    deck = env.store.deck(env.store.add_deck(ENGLISH, 77))
    other = env.store.deck(env.store.add_deck(SPANISH, 78))
    env.store.set_value("inbox_thread", "70")
    waiting, ready = env.job(deck, State.AWAITING_CHOICE), env.job(deck, State.READY)
    elsewhere = env.job(other, State.AWAITING_CHOICE)
    await env.setup()
    await env.tap_data(f"set:remove:{deck.id}")
    assert "1 unfinished word will be cancelled" in env.text and "notes stay" in env.text
    assert len(env.store.decks()) == 2
    env.edit_fails = True  # /setup was open in the deleted topic
    await env.tap("🗑 Remove and delete the topic")
    assert env.bot.made("delete_forum_topic") == [77]
    assert [d.id for d in env.store.decks()] == [other.id]
    assert env.store.get(waiting.id).state is State.CANCELLED
    assert env.store.get(elsewhere.id).state is State.AWAITING_CHOICE
    job = env.store.get(ready.id)
    assert (job.state, job.thread_id) == (State.READY, 70)
    name, args, kwargs = env.bot.calls[-1]
    assert "Removed" in args[1] and kwargs["message_thread_id"] == 70


async def test_failed_removal_changes_nothing(env):
    deck = env.store.deck(env.store.add_deck(ENGLISH, 77))
    job = env.job(deck, State.AWAITING_CHOICE)
    env.bot.fail["delete_forum_topic"] = NetworkError("down")
    await env.setup()
    await env.tap("🗑 Remove", "🗑 Remove and delete the topic")
    assert "⚠️ down" in env.text and "🗑 Remove and delete the topic" in env.buttons()
    assert env.store.deck(deck.id) and env.store.get(job.id).state is State.AWAITING_CHOICE
    env.bot.fail["delete_forum_topic"] = BadRequest("Message thread not found")  # already gone
    await env.tap("🗑 Remove and delete the topic")
    assert env.store.decks() == []


async def test_save_problems_keep_the_setup_open(env):
    await env.setup()
    await env.tap("➕ Add a deck", "Harmonica", "Basic", "🇪🇸 Spanish", "Next →")
    env.bot.topics = False
    env.bot.fail["do_api_request"] = BadRequest("method not found")
    await env.tap("✅ Save")
    assert "@BotFather" in env.text and env.store.decks() == []
    env.bot.fail.clear()
    await env.tap("✅ Save")
    assert len(env.store.decks()) == 1


async def test_anki_closed_and_old_messages(env, monkeypatch):
    await env.setup()
    monkeypatch.setattr(FakeAnki, "closed", True)
    await env.tap("➕ Add a deck")
    assert env.alerts == ["Anki isn't open. Open it and try again."]
    env.context.bot_data.clear()  # a restart
    env.context.bot_data["pipeline"] = env.pipeline
    await env.tap("➕ Add a deck")
    assert "Run /setup again" in env.alerts[-1] and env.markup is None


def test_suggested_roles():
    names = MODELS["Picture Words"]
    assert suggest_roles(names, []) == {
        "Word": ["word"], "Translation": ["translation"], "Pronunciation": ["audio"], "Picture": ["picture"],
        "Extra": ["comment"],
    }
    # The user's own field name (PLAN.md §19.3).
    assert suggest_roles(["Word", "Gender, Personal Connection, Extra Info (Back side)"], [])[
        "Gender, Personal Connection, Extra Info (Back side)"
    ] == ["comment"]
    samples = [{"A": "gato", "B": '<div><img src="a.jpg"></div>', "C": "[sound:a.mp3] [sound:b.mp3]"}] * 2
    assert suggest_roles(["A", "B", "C"], samples) == {"A": ["word"], "B": ["picture"], "C": ["audio"]}


def test_topic_flag():
    assert topic_name(SPANISH) == "🇦🇷 Spanish"
    assert topic_name(ENGLISH) == "🇬🇧 British English"  # best rated: the language's flag


def test_topic_creation_is_not_a_reply():
    created = SimpleNamespace(forum_topic_created=object())
    real = SimpleNamespace(forum_topic_created=None)
    assert replied_message(SimpleNamespace(reply_to_message=created)) is None
    assert replied_message(SimpleNamespace(reply_to_message=real)) is real


async def test_word_goes_to_the_deck_of_its_topic(env, monkeypatch):
    from anki_bot import bot as bot_mod

    store, jobs = env.store, []

    async def fake_process(bot, pipeline, job):
        jobs.append(job)

    monkeypatch.setattr(bot_mod, "queue_word", fake_process)
    sent = []

    async def send(text, thread):
        async def reply_text(reply, **kwargs):
            sent.append(reply)

        message = SimpleNamespace(
            text=text, chat_id=1, message_id=9, message_thread_id=thread, reply_text=reply_text,
            reply_to_message=SimpleNamespace(message_id=thread, forum_topic_created=object()) if thread else None,
        )
        await on_text(SimpleNamespace(effective_message=message), env.context)

    await send("gato", None)
    assert sent == ["No deck is set up yet. Run /setup first."]
    store.seed_deck(SPANISH)
    await send("gato", None)  # one deck without a topic: works as in version 1
    assert (jobs[-1].deck, jobs[-1].thread_id) == (SPANISH, None)
    store.update_deck(1, SPANISH, 77)
    store.add_deck(ENGLISH, 78)
    await send("to miss", 78)
    assert (jobs[-1].deck, jobs[-1].thread_id, jobs[-1].entry.terms[0].lookup) == (ENGLISH, 78, "miss")
    await send("gato", 70)  # a topic of the user's own
    assert len(jobs) == 2 and sent[-1] == "This topic isn't linked to a deck. Run /setup to add one."

    await notify(env.bot, jobs[-1], "hello")
    assert env.bot.calls[-1][2]["message_thread_id"] == 78


async def test_ukrainian_as_the_translation(env):
    await env.setup()
    await env.tap("➕ Add a deck", "Spanish", "Picture Words (1 in this deck)", "🇪🇸 Spanish", "Next →",
                  "Ukrainian", "Best rated")
    assert "<b>Translate to:</b> Ukrainian" in env.text
    await env.tap("✅ Save")
    (deck,) = env.store.decks()
    assert deck.config.translate_to == "UK"
    job = env.store.update(env.job(deck, State.READY, "gato").id, translation="кіт")
    assert note_fields(job, None)["Translation"] == "кіт"
