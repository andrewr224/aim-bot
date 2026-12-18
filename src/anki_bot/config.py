"""Settings from the environment (and an optional .env file).

API keys are optional at load time and only checked when used, through
``Settings.require``, so tests and partial setups work without a full .env.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str | None
    allowed_user_id: int | None
    deepl_api_key: str | None
    forvo_api_key: str | None
    pexafy_api_key: str | None
    pixabay_api_key: str | None
    anki_connect_url: str
    # Version 1 kept its one deck here. Read once, to make the first deck (store.seed_deck);
    # since then /setup is the place for deck settings. None = no such deck.
    anki_deck: str | None
    forvo_preferred_country: str
    anki_note_type: str
    field_word: str
    field_translation: str
    field_audio: str
    field_picture: str
    image_max_side: int
    image_keep_max_kb: int
    data_dir: Path

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    def require(self, name: str):
        """Return a setting that must be set, e.g. ``require("deepl_api_key")``."""
        value = getattr(self, name)
        if value is None:
            raise ConfigError(f"{name.upper()} is not set")
        return value

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        if env is None:
            load_dotenv(override=False)
            env = os.environ

        def opt(key: str) -> str | None:
            value = env.get(key, "").strip()
            return value or None

        def get(key: str, default: str) -> str:
            return opt(key) or default

        def get_int(key: str, default: int | None) -> int | None:
            value = opt(key)
            if value is None:
                return default
            try:
                return int(value)
            except ValueError:
                raise ConfigError(f"{key} must be a whole number, got {value!r}") from None

        return cls(
            telegram_bot_token=opt("TELEGRAM_BOT_TOKEN"),
            allowed_user_id=get_int("ALLOWED_USER_ID", None),
            deepl_api_key=opt("DEEPL_API_KEY"),
            forvo_api_key=opt("FORVO_API_KEY"),
            forvo_preferred_country=get("FORVO_PREFERRED_COUNTRY", "Argentina"),
            pexafy_api_key=opt("PEXAFY_API_KEY"),
            pixabay_api_key=opt("PIXABAY_API_KEY"),
            anki_connect_url=get("ANKI_CONNECT_URL", "http://127.0.0.1:8765"),
            anki_deck=opt("ANKI_DECK"),
            anki_note_type=get("ANKI_NOTE_TYPE", "Picture Words"),
            field_word=get("FIELD_WORD", "Word"),
            field_translation=get("FIELD_TRANSLATION", "Translation"),
            field_audio=get("FIELD_AUDIO", "Pronunciation"),
            field_picture=get("FIELD_PICTURE", "Picture"),
            image_max_side=get_int("IMAGE_MAX_SIDE", 480),
            image_keep_max_kb=get_int("IMAGE_KEEP_MAX_KB", 60),
            data_dir=Path(get("DATA_DIR", "/data")).expanduser(),
        )
