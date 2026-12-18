import os

import deepl
import pytest

from anki_bot.parser import parse_entry
from deck_helpers import SPANISH
from anki_bot.translate import (
    DeepLTranslator,
    TranslationError,
    clean_translations,
    translate_entry,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (["the cupboard", "the pantry"], "cupboard, pantry"),
        (["the pantry", "The Pantry"], "pantry"),
        (["a cat"], "cat"),
        (["An apple", "an apple"], "apple"),
        (["to miss"], "to miss"),
        (["theater"], "theater"),  # "the" only as a whole word
        (["the"], "the"),  # lone article stays
        (["  the  dog  "], "dog"),
    ],
)
def test_clean_translations(texts, expected):
    assert clean_translations(texts) == expected


class FakeTranslator:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    async def translate(self, texts, source, target):
        self.calls.append((texts, source, target))
        if self.error:
            raise self.error
        return self.result


async def test_user_english_skips_deepl():
    fake = FakeTranslator(error=AssertionError("should not be called"))
    assert await translate_entry(parse_entry("el gato = cat", "es"), fake, SPANISH) == ("cat", "you")


async def test_deepl_gets_terms_with_articles():
    fake = FakeTranslator(result=["the cupboard", "the pantry"])
    result = await translate_entry(parse_entry("la alacena, la despensa", "es"), fake, SPANISH)
    assert fake.calls == [(["la alacena", "la despensa"], "ES", "EN-US")]
    assert result == ("cupboard, pantry", "DeepL")


async def test_empty_result_is_an_error():
    with pytest.raises(TranslationError):
        await translate_entry(parse_entry("gato", "es"), FakeTranslator(result=["  "]), SPANISH)


async def test_sdk_errors_become_translation_errors(monkeypatch):
    translator = DeepLTranslator("dummy:fx")

    def boom(*args, **kwargs):
        raise deepl.QuotaExceededException("quota")

    monkeypatch.setattr(translator._client, "translate_text", boom)
    with pytest.raises(TranslationError, match="quota"):
        await translator.translate(["gato"], "ES", "EN-US")


@pytest.mark.skipif(not os.environ.get("DEEPL_LIVE"), reason="set DEEPL_LIVE=1 to run")
async def test_live_deepl():
    from anki_bot.config import Settings

    translator = DeepLTranslator(Settings.from_env().require("deepl_api_key"))
    translation, source = await translate_entry(parse_entry("el gato", "es"), translator, SPANISH)
    assert source == "DeepL"
    assert translation.casefold() == "cat"
