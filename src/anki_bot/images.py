"""Picture candidates and compression (PLAN.md §4.3).

Pexafy is searched first, then Pixabay fills the remaining slots. Candidates are
downloaded into memory right away: Pixabay links expire, and Telegram is sent the bytes.
"""

from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass, field

import httpx
from PIL import Image, ImageOps

from . import net

log = logging.getLogger(__name__)

MAX_CANDIDATES = 4
PEXAFY_URL = "https://api.pexafy.com/api/v1/search/photos"
PIXABAY_URL = "https://pixabay.com/api/"
PIXABAY_MIN_PER_PAGE = 3  # the API rejects smaller pages

JPEG_QUALITY = 72
JPEG_RETRY_QUALITY = 60
JPEG_RETRY_ABOVE_KB = 80


class ImageSearchError(RuntimeError):
    """One provider failed. str(error) is safe to show the user."""


@dataclass(frozen=True)
class Candidate:
    url: str
    source: str  # shown in the caption, e.g. "Pexels" or "Pixabay"
    data: bytes = field(default=b"", repr=False)


@dataclass
class SearchResult:
    candidates: list[Candidate]
    problems: list[str]  # provider failures, for the summary


def image_query(translation: str | None, fallback: str) -> str:
    """The first English translation, or the Spanish lookup form if there is none."""
    first = (translation or "").split(",")[0].strip()
    return first or fallback


async def search_pexafy(client: httpx.AsyncClient, api_key: str, query: str, n: int) -> list[Candidate]:
    try:
        response = await net.get(
            client,
            PEXAFY_URL,
            params={"q": query, "per_page": n, "orientation": "landscape"},
            headers={"x-api-key": api_key},
        )
        photos = response.json()["data"]
        return [
            Candidate(url=p["urls"]["small"], source=p.get("source") or "Pexafy")
            for p in photos[:n]
        ]
    except httpx.HTTPStatusError as exc:
        code = _pexafy_error_code(exc.response)
        if code == "QUOTA_EXCEEDED":
            raise ImageSearchError("Pexafy quota for this month is used up") from exc
        if exc.response.status_code in (401, 403):
            raise ImageSearchError("Pexafy rejected the API key") from exc
        raise ImageSearchError(f"Pexafy failed ({exc.response.status_code})") from exc
    except httpx.TransportError as exc:
        raise ImageSearchError("Pexafy could not be reached") from exc
    except httpx.HTTPError as exc:  # decoding errors, too many redirects, …
        raise ImageSearchError("Pexafy request failed") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise ImageSearchError("Pexafy sent an unexpected reply") from exc


def _pexafy_error_code(response: httpx.Response) -> str | None:
    try:
        return response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


async def search_pixabay(client: httpx.AsyncClient, api_key: str, query: str, n: int) -> list[Candidate]:
    try:
        response = await net.get(
            client,
            PIXABAY_URL,
            params={
                "key": api_key,
                "q": query[:100],  # the API's limit
                "image_type": "photo",
                "safesearch": "true",
                "per_page": max(n, PIXABAY_MIN_PER_PAGE),
            },
        )
        hits = response.json()["hits"]
        return [Candidate(url=h["webformatURL"], source="Pixabay") for h in hits[:n]]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise ImageSearchError("Pixabay rate limit reached") from exc
        if exc.response.status_code in (400, 401, 403) and "key" in exc.response.text.lower():
            raise ImageSearchError("Pixabay rejected the API key") from exc
        raise ImageSearchError(f"Pixabay failed ({exc.response.status_code})") from exc
    except httpx.TransportError as exc:
        raise ImageSearchError("Pixabay could not be reached") from exc
    except httpx.HTTPError as exc:
        raise ImageSearchError("Pixabay request failed") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise ImageSearchError("Pixabay sent an unexpected reply") from exc


async def _download(client: httpx.AsyncClient, candidate: Candidate) -> Candidate | None:
    try:
        response = await net.get(client, candidate.url)
        with Image.open(io.BytesIO(response.content)) as img:
            img.verify()
    except (httpx.HTTPError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        # DecompressionBombError: a huge image that would eat memory when opened.
        log.warning("dropping picture from %s: %s", candidate.source, exc)
        return None
    return Candidate(url=candidate.url, source=candidate.source, data=response.content)


async def find_candidates(
    client: httpx.AsyncClient,
    query: str,
    *,
    pexafy_key: str | None,
    pixabay_key: str | None,
) -> SearchResult:
    """Search Pexafy, fill up from Pixabay, and download up to 4 pictures."""
    found: list[Candidate] = []
    problems: list[str] = []
    providers = [(search_pexafy, pexafy_key), (search_pixabay, pixabay_key)]
    for search, key in providers:
        missing = MAX_CANDIDATES - len(found)
        if missing == 0 or key is None:
            continue
        try:
            found += await search(client, key, query, missing)
        except ImageSearchError as exc:
            log.warning("image search for %r: %s", query, exc)
            problems.append(str(exc))

    downloaded = await asyncio.gather(*(_download(client, c) for c in found))
    candidates = [c for c in downloaded if c is not None]
    log.info("image search for %r: %d candidates", query, len(candidates))
    return SearchResult(candidates=candidates, problems=problems)


def compress(data: bytes, max_side: int = 480, keep_max_kb: int = 60) -> bytes:
    """Shrink the chosen picture for Anki.

    A JPEG that is already small enough is kept as it is. Anything else is resized so
    its longest side is ``max_side`` and saved as a progressive JPEG at quality 72,
    or 60 if that is still over 80 KB.
    """
    with Image.open(io.BytesIO(data)) as img:
        if (
            img.format == "JPEG"
            and max(img.size) <= max_side
            and len(data) <= keep_max_kb * 1024
        ):
            return data
        img = ImageOps.exif_transpose(img)
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        img = _to_rgb(img)

    out = _save_jpeg(img, JPEG_QUALITY)
    if len(out) > JPEG_RETRY_ABOVE_KB * 1024:
        out = _save_jpeg(img, JPEG_RETRY_QUALITY)
    return out


def _to_rgb(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def _save_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()
