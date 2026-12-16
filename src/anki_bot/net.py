"""Shared HTTP helpers (PLAN.md §7: 15 s timeout, one retry for 5xx and 429)."""

from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(15.0)
MAX_RETRY_WAIT = 10.0  # seconds; a longer Retry-After is not worth blocking a reply for


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True)


def _retry_wait(response: httpx.Response) -> float | None:
    """Seconds to wait before the single retry, or None if it should not be retried."""
    if response.status_code >= 500:
        return 1.0
    if response.status_code == 429:
        try:
            wait = float(response.headers.get("Retry-After", "1"))
        except ValueError:
            wait = 1.0
        return wait if wait <= MAX_RETRY_WAIT else None
    return None


async def get(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """GET with one retry for 5xx and 429. Raises httpx.HTTPStatusError on a final error."""
    response = await client.get(url, **kwargs)
    wait = _retry_wait(response)
    if wait is not None:
        log.info("%s answered %s; retrying in %.0f s", response.url.host, response.status_code, wait)
        await asyncio.sleep(wait)
        response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response
