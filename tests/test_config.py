from pathlib import Path

import pytest

from anki_bot.config import ConfigError, Settings


def test_defaults_without_any_keys():
    s = Settings.from_env({})
    assert s.telegram_bot_token is None
    assert s.anki_connect_url == "http://127.0.0.1:8765"
    assert s.anki_deck == "Spanish"
    assert s.anki_note_type == "Picture Words"
    assert (s.field_word, s.field_translation, s.field_audio, s.field_picture) == (
        "Word",
        "Translation",
        "Pronunciation",
        "Picture",
    )
    assert s.forvo_preferred_country == "Argentina"
    assert (s.image_max_side, s.image_keep_max_kb) == (480, 60)
    assert s.db_path == Path("/data/bot.db")
    assert s.media_dir == Path("/data/media")


def test_values_from_env():
    s = Settings.from_env(
        {"ALLOWED_USER_ID": "12345", "DATA_DIR": "/tmp/x", "IMAGE_MAX_SIDE": "320", "DEEPL_API_KEY": "k"}
    )
    assert s.allowed_user_id == 12345
    assert s.db_path == Path("/tmp/x/bot.db")
    assert s.image_max_side == 320
    assert s.require("deepl_api_key") == "k"


def test_blank_values_use_defaults():
    s = Settings.from_env({"ANKI_DECK": "  ", "DEEPL_API_KEY": ""})
    assert s.anki_deck == "Spanish"
    assert s.deepl_api_key is None


def test_require_missing_key():
    with pytest.raises(ConfigError, match="FORVO_API_KEY"):
        Settings.from_env({}).require("forvo_api_key")


def test_bad_int():
    with pytest.raises(ConfigError, match="ALLOWED_USER_ID"):
        Settings.from_env({"ALLOWED_USER_ID": "abc"})
