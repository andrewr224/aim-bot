"""Words sent in the Inbox, and /queue per topic (PLAN.md §16.5)."""

from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

from anki_bot.bot import cmd_queue, on_cancel_choice, on_deck, on_text, retry_ready
from anki_bot.store import JobStore, State
from deck_helpers import ENGLISH, SPANISH
from test_bot import FakeBot, anyio_backend, real_pipeline, tap  # noqa: F401
from test_queue import fake_enrich, settle

pytestmark = pytest.mark.anyio

INBOX, ES, EN = 70, 77, 78


@pytest.fixture
def p(real_pipeline):  # noqa: F811
    """Two decks with topics, and the Inbox."""
    store = real_pipeline.store
    store.update_deck(1, SPANISH, ES)
    store.add_deck(ENGLISH, EN)
    store.set_value("inbox_thread", str(INBOX))
    fake_enrich(real_pipeline)
    return real_pipeline


def ctx(bot, p):
    return SimpleNamespace(bot=bot, bot_data={"pipeline": p})


async def send(bot, p, text, thread=INBOX, handler=on_text):
    replies = []

    async def reply_text(reply, **kwargs):
        replies.append(reply)

    message = SimpleNamespace(
        text=text, chat_id=1, message_id=9, message_thread_id=thread, reply_to_message=None,
        reply_text=reply_text, entities=(),
    )
    await handler(SimpleNamespace(effective_message=message), ctx(bot, p))
    await settle(p)
    return replies


async def choose(bot, p, job_id, deck_id):
    update, answers = tap(f"deck:{job_id}:{deck_id}")
    await on_deck(update, ctx(bot, p))
    await settle(p)
    return answers


def messages(bot, thread):
    return [(a[1], k) for n, a, k in bot.calls if n == "send_message" and k.get("message_thread_id") == thread]


def buttons(markup):
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


async def test_question_then_the_word_runs_in_its_topic(p):
    bot = FakeBot()
    assert await send(bot, p, "to <miss>") == []
    (job,) = p.store.list(State)
    ((text, kwargs),) = messages(bot, INBOX)
    assert text == "Which deck is <b>to &lt;miss&gt;</b> for?"
    assert buttons(kwargs["reply_markup"]) == [
        [("🇦🇷 Spanish", f"deck:{job.id}:1"), ("🇬🇧 British English", f"deck:{job.id}:2")],
        [("✖️ Cancel", f"no:{job.id}")],
    ]
    assert job.state is State.AWAITING_DECK and job.status_message_id == bot.next_id

    # A restart in between changes nothing.
    p.store.close()
    p.store = JobStore(p.settings.db_path)
    fake_enrich(p)
    question, bot.calls = job.status_message_id, []
    await choose(bot, p, job.id, 2)
    job = p.store.get(job.id)
    assert (job.deck, job.deck_id, job.thread_id, job.state) == (ENGLISH, 2, EN, State.AWAITING_CHOICE)
    assert job.entry.terms[0].lookup == "<miss>" == job.terms[0][1]  # read as English now
    (posted, _), (choice, kwargs) = messages(bot, EN)
    assert posted == "to <miss>" and choice.startswith("<b>to &lt;miss&gt;</b>")
    assert kwargs["reply_parameters"].message_id == job.message_id != 9
    assert messages(bot, INBOX) == []
    (edit,) = [a for n, a, _ in bot.calls if n == "edit_message_text"]
    assert edit == (f'to &lt;miss&gt; → <a href="https://t.me/test_bot/{EN}">🇬🇧 British English</a>', 1, question)
    assert job.status_message_id is None  # the word's own line will be in its topic

    assert (await choose(bot, p, job.id, 1))[0] == "This one is already handled."
    assert p.store.get(job.id).deck == ENGLISH and len(p.store.list(State)) == 1


async def test_several_words_can_wait_at_once(p):
    bot = FakeBot()
    await send(bot, p, "gato")
    await send(bot, p, "cat", thread=None)  # no topic counts as the Inbox
    first, second = p.store.list([State.AWAITING_DECK])
    await choose(bot, p, second.id, 2)
    assert p.store.get(first.id).state is State.AWAITING_DECK
    await choose(bot, p, first.id, 1)
    assert [j.thread_id for j in p.store.list([State.AWAITING_CHOICE])] == [ES, EN]


LIST = "\nel gato = cat\n= x\nto miss\ncasa"


async def test_a_list_gets_a_question_per_word(p):
    bot = FakeBot()
    assert await send(bot, p, LIST) == ["📥 3 words queued.\n⚠️ Couldn't read line 3: = x"]
    jobs = p.store.list([State.AWAITING_DECK])
    asked = messages(bot, INBOX)
    assert [t for t, _ in asked] == [f"Which deck is <b>{w}</b> for?" for w in ("el gato", "to miss", "casa")]
    quotes = [(k["reply_parameters"].quote, k["reply_parameters"].quote_position) for _, k in asked]
    assert quotes == [("el gato = cat", 1), ("to miss", 19), ("casa", 27)]

    await choose(bot, p, jobs[1].id, 2)
    await choose(bot, p, jobs[0].id, 1)
    gato, miss, casa = p.store.list(State)
    assert (gato.thread_id, miss.thread_id, casa.state) == (ES, EN, State.AWAITING_DECK)
    assert messages(bot, EN)[0][0] == "to miss" and miss.entry.terms[0].lookup == "miss"
    assert gato.entry.translation == "cat" and gato.quote_position is None  # its own message now
    assert gato.message_id != 9


async def test_a_long_list_stopped_by_telegram_is_asked_later(p):
    bot, real_notify = FakeBot(), FakeBot.send_message

    async def limited(*args, **kwargs):
        if len(messages(bot, INBOX)) == 2:
            bot.tries = getattr(bot, "tries", 0) + 1
            raise RetryAfter(30)
        return await real_notify(bot, *args, **kwargs)

    bot.send_message = limited
    await send(bot, p, "a\nb\nc\nd\ne")
    assert bot.tries == 1  # it does not keep trying against the limit
    del bot.send_message
    await retry_ready(ctx(bot, p))
    assert [t for t, _ in messages(bot, INBOX)] == [f"Which deck is <b>{w}</b> for?" for w in "abcde"]


async def test_one_deck_takes_a_list_whole(p):
    p.store.remove_deck(2)
    bot = FakeBot()
    await send(bot, p, LIST)
    jobs = p.store.list(State)
    assert [(j.raw_text, j.line_number, j.quote_position, j.thread_id) for j in jobs] == [
        ("el gato = cat", 1, 0, ES), ("to miss", 3, 18, ES), ("casa", 4, 26, ES),
    ]
    assert len({j.message_id for j in jobs}) == 1
    sent = [t for t, _ in messages(bot, ES)]
    assert sent[:2] == [LIST.strip(), "📥 3 words queued.\n⚠️ Couldn't read line 2: = x"]
    ((text, _),) = messages(bot, INBOX)
    assert text.startswith("el gato + 2 more → ")


async def test_a_waiting_list_that_starts_with_an_unreadable_line_loads(p):
    p.store.remove_deck(2)
    bot = FakeBot(send_message=NetworkError("down"))  # so it cannot move yet
    await send(bot, p, "= x\ngato")
    (job,) = p.store.list([State.AWAITING_DECK])
    assert job.entry.word == job.word == "gato"


async def test_nothing_readable_asks_nothing(p):
    bot = FakeBot()
    assert (await send(bot, p, "= x"))[0].startswith("I couldn't find a word.")
    assert (await send(bot, p, "= x\n= y"))[0].startswith("📥 0 words queued.")
    assert p.store.list(State) == [] and bot.calls == []


async def test_one_deck_moves_without_asking(p):
    p.store.remove_deck(2)
    bot = FakeBot()
    await send(bot, p, "gato")
    (job,) = p.store.list(State)
    assert (job.thread_id, job.state) == (ES, State.AWAITING_CHOICE)
    ((text, kwargs),) = messages(bot, INBOX)
    assert text.startswith('gato → <a href="https://t.me/test_bot/77">') and "reply_markup" not in kwargs


async def test_cancel_edits_the_question(p):
    bot = FakeBot()
    await send(bot, p, "gato")
    (job,) = p.store.list(State)
    await on_cancel_choice(tap(f"no:{job.id}")[0], ctx(bot, p))
    assert p.store.get(job.id).state is State.CANCELLED
    assert bot.calls[-1][:2] == ("edit_message_text", ("🚫 Cancelled: gato", 1, job.status_message_id))


async def test_cancelled_while_moving(p):
    bot = FakeBot()
    await send(bot, p, "gato")
    (job,) = p.store.list(State)
    real_send = bot.send_message

    async def send_message(*args, **kwargs):
        await p.cancel(job.id)
        return await real_send(*args, **kwargs)

    bot.send_message = send_message
    await choose(bot, p, job.id, 1)
    assert p.store.get(job.id).state is State.CANCELLED
    assert bot.sent[-1] == ("delete_message", bot.next_id - 1)


async def test_problems_keep_the_word_waiting(p):
    bot = FakeBot()
    await send(bot, p, "gato")
    (job,) = p.store.list(State)
    bot.fail["send_message"] = NetworkError("down")
    answers = await choose(bot, p, job.id, 1)
    assert answers[0].startswith("Telegram did not take the word") and p.store.deck(1).thread_id == ES
    bot.fail["send_message"] = BadRequest("Message thread not found")
    answers = await choose(bot, p, job.id, 1)
    assert "topic was deleted" in answers[0] and p.store.deck(1).thread_id is None
    assert [b[0] for b in buttons(answers[-1][2])[0]] == ["🇬🇧 British English"]  # asked again
    p.store.remove_deck(2)
    assert "no longer set up" in (await choose(bot, p, job.id, 2))[0]
    assert p.store.get(job.id).state is State.AWAITING_DECK and not p.busy


async def test_unsent_question_is_asked_by_the_retry_loop(p):
    bot = FakeBot(send_message=NetworkError("down"))
    await send(bot, p, "gato")
    bot.fail.clear()
    await retry_ready(ctx(bot, p))
    await retry_ready(ctx(bot, p))
    assert [n for n, _ in bot.sent] == ["send_message"]


async def test_queue_per_topic(p):
    bot = FakeBot()
    await send(bot, p, "gato", thread=ES)
    await send(bot, p, "cat", thread=EN)
    await send(bot, p, "casa")
    (es,) = await send(bot, p, "/queue", thread=ES, handler=cmd_queue)
    assert "gato" in es and "cat " not in es and "casa" not in es
    (everything,) = await send(bot, p, "/queue", handler=cmd_queue)
    assert "<b>🇦🇷 Spanish</b>" in everything and "<b>🇬🇧 British English</b>" in everything
    assert "<b>📥 Inbox</b>\n#3 casa — waiting for its deck" in everything
