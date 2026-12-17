"""Pronunciations from Forvo (PLAN.md §4.2).

One request per term: the whole lookup form ("echar de menos", "alacena").
Recordings from the preferred country win; within a group the highest rate,
then the most votes, wins. The mp3 is downloaded at once because its link
expires after about two hours.

The API key is part of the URL path. Never log a request URL or an
httpx error from here: both would contain the key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from . import net

log = logging.getLogger(__name__)

API_URL = (
    "https://apifree.forvo.com/key/{key}/format/json/action/word-pronunciations"
    "/word/{word}/language/es/order/rate-desc"
)
DAILY_LIMIT = 500
WARN_ABOVE = 450


class ForvoError(RuntimeError):
    """The request failed. str(error) is safe to show the user and contains no key."""


@dataclass(frozen=True)
class Recording:
    mp3_url: str
    country: str
    username: str
    rate: int
    num_votes: int


def pick(items: list[dict], preferred_country: str) -> Recording | None:
    """The best recording from the preferred country, else the best overall.

    Ties keep Forvo's own order (rate-desc), since max() returns the first maximum.
    """
    recordings = [
        Recording(
            mp3_url=i["pathmp3"],
            country=i.get("country") or "",
            username=i.get("username") or "",
            rate=int(i.get("rate") or 0),
            num_votes=int(i.get("num_votes") or 0),
        )
        for i in items
        if i.get("pathmp3")
    ]
    if not recordings:
        return None
    wanted = preferred_country.strip().casefold()
    preferred = [r for r in recordings if r.country.casefold() == wanted]
    return max(preferred or recordings, key=lambda r: (r.rate, r.num_votes))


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


async def find_recording(
    client: httpx.AsyncClient, api_key: str, word: str, preferred_country: str
) -> Recording | None:
    url = API_URL.format(key=quote(api_key, safe=""), word=quote(word, safe=""))
    try:
        response = await net.get(client, url)
        return pick(response.json()["items"], preferred_country)
    except httpx.HTTPStatusError as exc:
        raise ForvoError(_error_message(exc.response)) from None
    except httpx.TransportError:
        raise ForvoError("Forvo could not be reached") from None
    except httpx.HTTPError:  # decoding errors, too many redirects, …
        raise ForvoError("Forvo request failed") from None
    except (ValueError, KeyError, TypeError):
        raise ForvoError("Forvo sent an unexpected reply") from None


async def download(client: httpx.AsyncClient, recording: Recording) -> bytes:
    try:
        response = await net.get(client, recording.mp3_url)
    except httpx.HTTPStatusError as exc:
        raise ForvoError(f"Forvo download failed ({exc.response.status_code})") from None
    except httpx.TransportError:
        raise ForvoError("Forvo download could not be reached") from None
    except httpx.HTTPError:
        raise ForvoError("Forvo download failed") from None
    if not response.content:
        raise ForvoError("Forvo sent an empty recording")
    return response.content
