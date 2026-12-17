"""Pronunciations from Forvo (PLAN.md §4.2).

One request per term: the whole lookup form ("echar de menos", "alacena").
Every recording is returned; audio.rank orders them (PLAN.md §14). The mp3
links expire after about two hours, so a list older than that is fetched again.

The API key is part of the URL path. Never log a request URL or an
httpx error from here: both would contain the key.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from . import net

log = logging.getLogger(__name__)

API_URL = (
    "https://apifree.forvo.com/key/{key}/format/json/action/word-pronunciations"
    "/word/{word}/language/es/order/rate-desc"
)
LANGUAGE = "es"  # the speaker ratings are kept per language
DAILY_LIMIT = 500
WARN_ABOVE = 450


class ForvoError(RuntimeError):
    """The request failed. str(error) is safe to show the user and contains no key."""


def recordings(items: list[dict]) -> list[dict]:
    """The usable recordings of a word-pronunciations reply, as plain dicts."""
    return [
        {
            "id": int(i["id"]),
            "username": i.get("username") or "",
            "country": i.get("country") or "",
            "sex": i.get("sex") or "",
            "rate": int(i.get("rate") or 0),
            "num_votes": int(i.get("num_votes") or 0),
            "pathmp3": i["pathmp3"],
        }
        for i in items
        if i.get("pathmp3") and i.get("id") is not None
    ]


def _error_message(response: httpx.Response) -> str:
    """Forvo answers errors with HTTP 400 and a JSON list like ["Limit/day reached."]."""
    try:
        body = response.json()
        text = str(body[0] if isinstance(body, list) and body else body)
    except ValueError:
        text = ""
    lowered = text.lower()
    if "incorrect domain" in lowered or "key" in lowered:
        return "Forvo rejected the API key"
    if "limit" in lowered:
        return "Forvo daily request limit reached"
    return f"Forvo failed ({response.status_code})"


async def find_recordings(client: httpx.AsyncClient, api_key: str, word: str) -> list[dict]:
    """Every usable recording of ``word``, in Forvo's order (best rated first)."""
    url = API_URL.format(key=quote(api_key, safe=""), word=quote(word, safe=""))
    try:
        response = await net.get(client, url)
        return recordings(response.json()["items"])
    except httpx.HTTPStatusError as exc:
        raise ForvoError(_error_message(exc.response)) from None
    except httpx.TransportError:
        raise ForvoError("Forvo could not be reached") from None
    except httpx.HTTPError:  # decoding errors, too many redirects, …
        raise ForvoError("Forvo request failed") from None
    except (ValueError, KeyError, TypeError):
        raise ForvoError("Forvo sent an unexpected reply") from None


class LinkExpired(ForvoError):
    """The mp3 link is no longer valid (403 or 404): fetch the list again."""


async def download(client: httpx.AsyncClient, mp3_url: str) -> bytes:
    try:
        response = await net.get(client, mp3_url)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (403, 404):
            raise LinkExpired(f"Forvo download failed ({status})") from None
        raise ForvoError(f"Forvo download failed ({status})") from None
    except httpx.TransportError:
        raise ForvoError("Forvo download could not be reached") from None
    except httpx.HTTPError:
        raise ForvoError("Forvo download failed") from None
    if not response.content:
        raise ForvoError("Forvo sent an empty recording")
    return response.content
