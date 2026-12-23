"""The bot's topics in the private chat: one per managed deck, and the Inbox (PLAN.md §16.3)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable

from telegram import Bot, Message
from telegram.error import BadRequest, TelegramError

from . import audio as au
from .decks import DeckConfig
from .store import JobStore

log = logging.getLogger(__name__)

INBOX_KEY = "inbox_thread"
INBOX_NAME = "📥 Inbox"
INBOX_WELCOME = (
    "This is the Inbox. Send a word here and I ask which deck it is for; "
    "to skip the question, send it in its deck's topic.\n"
    "Messages about the bot itself appear here too. /setup adds and changes decks."
)
MAX_NAME = 128  # Telegram's limit for a topic name


class TopicsUnavailable(RuntimeError):
    """Topic mode is off and the bot could not switch it on. str(error) is for the user."""


async def best_effort(call: Awaitable, what: str) -> bool:
    """Await a cosmetic Telegram call; log a refusal in one line instead of failing."""
    try:
        await call
    except TelegramError as exc:
        log.warning("could not %s: %s", what, exc)
        return False
    return True


def flag(config: DeckConfig) -> str:
    """The preferred speakers' country, or the language's own flag."""
    return (au.flag(config.forvo_country) if config.has("audio") else "") or config.lang.flag


def topic_name(config: DeckConfig) -> str:
    return f"{flag(config)} {config.deck}"[:MAX_NAME]


def replied_message(message: Message) -> Message | None:
    """The message the user replied to. In a topic, every ordinary message looks like
    a reply to the one that created the topic, which does not count."""
    replied = message.reply_to_message
    if replied is not None and getattr(replied, "forum_topic_created", None):
        return None
    return replied


def is_missing_topic(exc: TelegramError) -> bool:
    text = str(exc).lower()
    return isinstance(exc, BadRequest) and ("thread not found" in text or "topic_id_invalid" in text)


async def ensure_topics(bot: Bot) -> None:
    """Switch topic mode on if needed. Users may not create or delete topics: a topic
    of their own would belong to no deck."""
    if (await bot.get_me()).has_topics_enabled:
        return
    try:
        # Bot API 10.5; python-telegram-bot has no method for it yet.
        await bot.do_api_request(
            "setMySettings",
            api_kwargs={"has_topics_enabled": True, "allows_users_to_create_topics": False},
        )
    except BadRequest as exc:
        log.warning("could not switch topics on: %s", exc)
        raise TopicsUnavailable(
            "I could not switch topics on. In @BotFather, open this bot's settings, "
            "turn on topics in private chats, then tap Save again."
        ) from exc
    log.info("topics switched on")


async def ensure_inbox(bot: Bot, store: JobStore, chat_id: int) -> int:
    """The Inbox's thread id; creates the topic the first time."""
    thread = store.get_value(INBOX_KEY)
    if thread is not None:
        return int(thread)
    topic = await bot.create_forum_topic(chat_id, INBOX_NAME)
    store.set_value(INBOX_KEY, str(topic.message_thread_id))
    await best_effort(
        bot.send_message(chat_id, INBOX_WELCOME, message_thread_id=topic.message_thread_id), "greet in the Inbox"
    )
    return topic.message_thread_id


def topic_link(username: str, thread_id: int) -> str:
    return f"https://t.me/{username}/{thread_id}"


def inbox_thread(store: JobStore) -> int | None:
    thread = store.get_value(INBOX_KEY)
    return int(thread) if thread is not None else None
