"""Thin async AnkiConnect client (PLAN.md §4.4–4.5). API version 6."""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from .decks import DeckConfig

log = logging.getLogger(__name__)

API_VERSION = 6
TIMEOUT = httpx.Timeout(15.0)


class AnkiError(RuntimeError):
    """AnkiConnect answered with an error (bad deck, duplicate, …)."""


class AnkiUnavailable(AnkiError):
    """AnkiConnect could not be reached: Anki is closed or the add-on is missing."""


class AnkiClient:
    def __init__(self, url: str, client: httpx.AsyncClient | None = None):
        self.url = url
        self._client = client or httpx.AsyncClient(timeout=TIMEOUT)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> AnkiClient:
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def invoke(self, action: str, **params: Any) -> Any:
        payload: dict[str, Any] = {"action": action, "version": API_VERSION}
        if params:
            payload["params"] = params
        try:
            response = await self._client.post(self.url, json=payload)
            response.raise_for_status()
            body = response.json()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            raise AnkiUnavailable(f"AnkiConnect not reachable at {self.url}: {exc}") from exc
        except ValueError as exc:
            raise AnkiUnavailable(f"AnkiConnect sent a non-JSON reply: {exc}") from exc

        if not isinstance(body, dict) or set(body) != {"result", "error"}:
            raise AnkiError(f"unexpected AnkiConnect reply: {body!r}")
        if body["error"] is not None:
            raise AnkiError(f"{action}: {body['error']}")
        return body["result"]

    # --- actions used by the bot ---

    async def version(self) -> int:
        return await self.invoke("version")

    async def is_available(self) -> bool:
        try:
            await self.version()
        except AnkiUnavailable:
            return False
        return True

    async def deck_names(self) -> list[str]:
        return await self.invoke("deckNames")

    async def model_names(self) -> list[str]:
        return await self.invoke("modelNames")

    async def model_field_names(self, model: str) -> list[str]:
        return await self.invoke("modelFieldNames", modelName=model)

    async def find_notes(self, query: str) -> list[int]:
        return await self.invoke("findNotes", query=query)

    async def notes_info(self, note_ids: list[int]) -> list[dict[str, Any]]:
        return await self.invoke("notesInfo", notes=note_ids)

    async def store_media_file(self, filename: str, data: bytes) -> str:
        """Store a file in Anki's media folder; returns the name Anki stored it under.

        deleteExisting=False: if the name is taken, Anki picks a new one instead of
        replacing a file another note uses.
        """
        return await self.invoke(
            "storeMediaFile",
            filename=filename,
            data=base64.b64encode(data).decode("ascii"),
            deleteExisting=False,
        )

    async def add_note(
        self,
        deck: str,
        model: str,
        fields: dict[str, str],
        *,
        allow_duplicate: bool = False,
        tags: list[str] | None = None,
    ) -> int:
        note = {
            "deckName": deck,
            "modelName": model,
            "fields": fields,
            "options": {"allowDuplicate": allow_duplicate, "duplicateScope": "deck"},
            "tags": tags if tags is not None else ["telegram-bot"],
        }
        return await self.invoke("addNote", note=note)

    async def retrieve_media_file(self, filename: str) -> bytes | None:
        """A file of Anki's media folder, or None if there is no such file."""
        data = await self.invoke("retrieveMediaFile", filename=filename)
        return base64.b64decode(data) if data else None

    async def update_note_fields(self, note_id: int, fields: dict[str, str]) -> None:
        """Replace these fields; the others, the tags and the review history stay."""
        await self.invoke("updateNoteFields", note={"id": note_id, "fields": fields})

    async def delete_notes(self, note_ids: list[int]) -> None:
        await self.invoke("deleteNotes", notes=note_ids)


async def check_deck(anki: AnkiClient, deck: DeckConfig) -> list[str]:
    """Check deck, note type and field names (§4.5). Returns problems; empty means OK.

    Raises AnkiUnavailable if Anki is not running.
    """
    problems: list[str] = []
    if deck.deck not in await anki.deck_names():
        problems.append(f"deck {deck.deck!r} not found in Anki")
    if deck.note_type not in await anki.model_names():
        problems.append(f"note type {deck.note_type!r} not found in Anki")
        return problems

    present = set(await anki.model_field_names(deck.note_type))
    missing = [f for f in deck.fields if f not in present]
    if missing:
        problems.append(f"note type {deck.note_type!r} lacks fields: {', '.join(missing)}")
    return problems
