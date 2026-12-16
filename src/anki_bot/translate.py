"""Translation for the Translation field (PLAN.md §4.1)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable

import deepl

from .parser import Entry

log = logging.getLogger(__name__)

_LEADING_ARTICLE = re.compile(r"^(?:the|a|an)\s+(?=\S)", re.IGNORECASE)


class TranslationError(RuntimeError):
    """DeepL failed. str(error) is safe to show the user."""


def clean_translations(texts: Iterable[str]) -> str:
    """Strip a leading English article, drop case-insensitive duplicates, join with ', '."""
    seen: set[str] = set()
    out: list[str] = []
    for text in texts:
        text = _LEADING_ARTICLE.sub("", text.strip()).strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return ", ".join(out)


class DeepLTranslator:
    """ES → EN-US through the official SDK. The SDK is blocking, so calls run in a thread."""

    def __init__(self, api_key: str):
        # PLAN §7: 15 s timeout, one retry.
        self._client = deepl.DeepLClient(
            api_key, max_retries=1, timeout_s=15.0, send_platform_info=False
        )

    async def translate(self, texts: list[str]) -> list[str]:
        try:
            results = await asyncio.to_thread(
                self._client.translate_text, texts, source_lang="ES", target_lang="EN-US"
            )
        except deepl.QuotaExceededException as exc:
            raise TranslationError("DeepL quota for this month is used up.") from exc
        except deepl.AuthorizationException as exc:
            raise TranslationError("DeepL rejected the API key.") from exc
        except deepl.DeepLException as exc:
            raise TranslationError(f"DeepL failed: {exc}") from exc
        return [r.text for r in results]


async def translate_entry(entry: Entry, translator: DeepLTranslator) -> tuple[str, str]:
    """Return (translation, source) where source is 'you' or 'DeepL'.

    Each term is translated with its article, which helps DeepL pick the noun sense.
    """
    if entry.english:
        return entry.english, "you"
    texts = await translator.translate([t.original for t in entry.terms])
    log.info("DeepL: %r -> %r", entry.word, texts)
    translation = clean_translations(texts)
    if not translation:
        raise TranslationError("DeepL returned an empty translation.")
    return translation, "DeepL"
