"""Decks for tests."""

from anki_bot.config import Settings
from anki_bot.decks import DeckConfig
from anki_bot.store import Deck

# Deck "Spanish", note type "Picture Words", as version 1 set it up.
SPANISH = DeckConfig.from_settings(Settings.from_env({"ANKI_DECK": "Spanish"}))
DECK = Deck(1, SPANISH, None)
# Only a word and its audio, like the British English deck.
ENGLISH = DeckConfig("British English", "Basic", "en", {"Front": ["word"], "Back": ["audio"]})
