"""Picture candidates and compression (PLAN.md §4.3).

Pexafy is searched first, then Pixabay fills the remaining slots. Candidates are
downloaded into memory right away: Pixabay links expire, and Telegram is sent the bytes.
Both providers are paged (PLAN.md §13): More pictures carries on where the last
batch stopped, skipping URLs already shown for the job.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx
from PIL import Image, ImageOps

from . import net

log = logging.getLogger(__name__)

MAX_CANDIDATES = 4
PAGE_SIZE = 4  # results asked per request; fixed, so an offset maps to a page
MAX_PAGES_PER_BATCH = 2  # per provider, so one tap costs a bounded number of requests
PEXAFY_URL = "https://api.pexafy.com/api/v1/search/photos"
PIXABAY_URL = "https://pixabay.com/api/"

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


@dataclass(frozen=True)
class Page:
    candidates: list[Candidate]
    has_more: bool  # the provider has results after this page


@dataclass
class SearchResult:
    candidates: list[Candidate]
    problems: list[str]  # provider failures, for the summary
    # Where each provider stopped: {"pexafy": {"offset": 4, "done": False}, …}
    paging: dict[str, dict] = field(default_factory=dict)

    @property
    def exhausted(self) -> bool:
        """Every provider has nothing more for this query."""
        return all(state["done"] for state in self.paging.values())


def image_query(translation: str | None, fallback: str) -> str:
    """The first English translation, or the Spanish lookup form if there is none."""
    first = (translation or "").split(",")[0].strip()
    return first or fallback


async def search_pexafy(client: httpx.AsyncClient, api_key: str, query: str, page: int) -> Page:
    try:
        response = await net.get(
            client,
            PEXAFY_URL,
            params={"q": query, "per_page": PAGE_SIZE, "page": page, "orientation": "landscape"},
            headers={"x-api-key": api_key},
        )
        body = response.json()
        candidates = [
            Candidate(url=p["urls"]["small"], source=p.get("source") or "Pexafy")
            for p in body["data"]
        ]
        has_more = bool((body.get("pagination") or {}).get("has_more"))
        return Page(candidates, has_more)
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


async def search_pixabay(client: httpx.AsyncClient, api_key: str, query: str, page: int) -> Page:
    try:
        response = await net.get(
            client,
            PIXABAY_URL,
            params={
                "key": api_key,
                "q": query[:100],  # the API's limit
                "image_type": "photo",
                "safesearch": "true",
                "per_page": PAGE_SIZE,
                "page": page,
            },
        )
        body = response.json()
        candidates = [Candidate(url=h["webformatURL"], source="Pixabay") for h in body["hits"]]
        # totalHits is what the API lets us page through (at most 500 per query).
        return Page(candidates, page * PAGE_SIZE < int(body.get("totalHits", 0)))
    except httpx.HTTPStatusError as exc:
        status, text = exc.response.status_code, exc.response.text.lower()
        if status == 400 and "page" in text and "range" in text:
            return Page([], False)  # asked past the last page
        if status == 429:
            raise ImageSearchError("Pixabay rate limit reached") from exc
        if status in (400, 401, 403) and "key" in text:
            raise ImageSearchError("Pixabay rejected the API key") from exc
        raise ImageSearchError(f"Pixabay failed ({status})") from exc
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
    paging: dict[str, dict] | None = None,
    seen: Iterable[str] = (),
) -> SearchResult:
    """Search Pexafy, fill up from Pixabay, and download up to 4 pictures.

    ``paging`` is where an earlier batch for the same query stopped (from
    SearchResult.paging), and ``seen`` the URLs already shown for this job, which
    are skipped. Each provider is asked for at most MAX_PAGES_PER_BATCH pages.
    """
    found: list[Candidate] = []
    problems: list[str] = []
    seen_urls = set(seen)
    new_paging = {name: dict(state) for name, state in (paging or {}).items()}
    providers = [("pexafy", search_pexafy, pexafy_key), ("pixabay", search_pixabay, pixabay_key)]
    for name, search, key in providers:
        if key is None:
            continue
        state = new_paging.setdefault(name, {"offset": 0, "done": False})
        try:
            await _fill(client, search, key, query, state, found, seen_urls)
        except ImageSearchError as exc:
            log.warning("image search for %r: %s", query, exc)
            problems.append(str(exc))

    downloaded = await asyncio.gather(*(_download(client, c) for c in found))
    candidates = [c for c in downloaded if c is not None]
    log.info("image search for %r: %d candidates", query, len(candidates))
    return SearchResult(candidates=candidates, problems=problems, paging=new_paging)


async def _fill(client, search, key, query, state, found, seen_urls) -> None:
    """Take results from one provider into ``found`` until it holds 4.

    ``state["offset"]`` counts the provider's results already looked at, so a result
    that did not fit this batch comes first in the next one.
    """
    for _ in range(MAX_PAGES_PER_BATCH):
        if len(found) == MAX_CANDIDATES or state["done"]:
            return
        page_number, skip = divmod(state["offset"], PAGE_SIZE)
        page = await search(client, key, query, page_number + 1)
        for candidate in page.candidates[skip:]:
            if len(found) == MAX_CANDIDATES:
                return
            state["offset"] += 1
            if candidate.url not in seen_urls:
                seen_urls.add(candidate.url)
                found.append(candidate)
        if not page.has_more or len(page.candidates) < PAGE_SIZE:
            state["done"] = True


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
