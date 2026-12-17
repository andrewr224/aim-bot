import io
import os

import httpx
import pytest
import respx
from PIL import Image

from anki_bot import images, net
from anki_bot.images import (
    PEXAFY_URL,
    PIXABAY_URL,
    compress,
    find_candidates,
    image_query,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    async def instant(_):
        pass

    monkeypatch.setattr(net.asyncio, "sleep", instant)


def make_image(size, fmt="JPEG", mode="RGB", noise=False, **save) -> bytes:
    img = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode))) if noise else Image.new(mode, size, "red")
    buf = io.BytesIO()
    img.save(buf, fmt, **save)
    return buf.getvalue()


def info(data: bytes):
    with Image.open(io.BytesIO(data)) as img:
        return img.format, img.size, img.mode, img.info.get("progressive", 0)


# --- compression (§4.3) ---


def test_small_jpeg_is_kept_byte_for_byte():
    data = make_image((480, 300))
    assert compress(data) is data


def test_large_jpeg_is_resized_to_480_longest_side():
    out = compress(make_image((1280, 853)))
    fmt, size, mode, progressive = info(out)
    assert (fmt, size, mode) == ("JPEG", (480, 320), "RGB")
    assert progressive


def test_portrait_uses_longest_side():
    assert info(compress(make_image((600, 1200))))[1] == (240, 480)


def test_small_but_heavy_jpeg_is_recompressed():
    data = make_image((470, 470), noise=True, quality=100)
    assert len(data) > 60 * 1024
    out = compress(data)
    assert out is not data and len(out) < len(data)
    assert info(out)[1] == (470, 470)  # never upscaled


def test_quality_60_only_when_72_is_over_80_kb(monkeypatch):
    qualities = []
    real_save = images._save_jpeg

    def spy(img, quality):
        qualities.append(quality)
        return real_save(img, quality)

    monkeypatch.setattr(images, "_save_jpeg", spy)

    compress(make_image((1200, 900)))  # flat colour: tiny at quality 72
    assert qualities == [72]

    qualities.clear()
    # Noise compresses badly, so at 800 px it stays over 80 KB at quality 72.
    out = compress(make_image((1200, 900), noise=True, quality=95), max_side=800)
    assert qualities == [72, 60]
    assert info(out)[1] == (800, 600)


def test_small_png_with_alpha_becomes_white_backed_jpeg():
    out = compress(make_image((100, 100), fmt="PNG", mode="RGBA"))
    fmt, size, mode, _ = info(out)
    assert (fmt, size, mode) == ("JPEG", (100, 100), "RGB")


def test_thresholds_follow_settings():
    data = make_image((400, 300))
    assert info(compress(data, max_side=320))[1] == (320, 240)


# --- search ---


def test_image_query_uses_first_translation():
    assert image_query("cupboard, pantry", "alacena") == "cupboard"
    assert image_query(None, "alacena") == "alacena"
    assert image_query("  ", "alacena") == "alacena"


def pexafy_photo(n):
    return {"photo_id": str(n), "source": "Pexels", "urls": {"small": f"https://img.test/px{n}.jpg"}}


def pixabay_hit(n):
    return {"id": n, "webformatURL": f"https://img.test/pb{n}.jpg"}


def mock_downloads():
    respx.get(url__startswith="https://img.test/").mock(
        return_value=httpx.Response(200, content=make_image((400, 300)))
    )


@respx.mock
async def test_pixabay_fills_remaining_slots():
    pexafy = respx.get(PEXAFY_URL).mock(
        return_value=httpx.Response(200, json={"success": True, "data": [pexafy_photo(1), pexafy_photo(2)]})
    )
    pixabay = respx.get(PIXABAY_URL).mock(
        return_value=httpx.Response(200, json={"hits": [pixabay_hit(i) for i in range(3)]})
    )
    mock_downloads()
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key="pk", pixabay_key="xk")

    assert [c.source for c in result.candidates] == ["Pexels", "Pexels", "Pixabay", "Pixabay"]
    assert all(c.data for c in result.candidates)
    assert result.problems == []

    req = pexafy.calls.last.request
    assert req.headers["x-api-key"] == "pk"
    assert dict(req.url.params) == {"q": "cat", "per_page": "4", "orientation": "landscape"}
    params = dict(pixabay.calls.last.request.url.params)
    assert params["per_page"] == "3"  # Pixabay's minimum, though only 2 are used
    assert params["safesearch"] == "true"


@respx.mock
async def test_full_pexafy_page_skips_pixabay():
    respx.get(PEXAFY_URL).mock(
        return_value=httpx.Response(200, json={"data": [pexafy_photo(i) for i in range(4)]})
    )
    pixabay = respx.get(PIXABAY_URL)
    mock_downloads()
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key="pk", pixabay_key="xk")
    assert len(result.candidates) == 4
    assert not pixabay.called


@respx.mock
async def test_pexafy_quota_is_reported_and_pixabay_used():
    respx.get(PEXAFY_URL).mock(
        return_value=httpx.Response(
            429, json={"success": False, "error": {"code": "QUOTA_EXCEEDED", "message": "…"}}
        )
    )
    respx.get(PIXABAY_URL).mock(
        return_value=httpx.Response(200, json={"hits": [pixabay_hit(i) for i in range(4)]})
    )
    mock_downloads()
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key="pk", pixabay_key="xk")
    assert len(result.candidates) == 4
    assert result.problems == ["Pexafy quota for this month is used up"]


@respx.mock
async def test_server_error_is_retried_once():
    route = respx.get(PEXAFY_URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(200, json={"data": [pexafy_photo(1)]}),
        ]
    )
    mock_downloads()
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key="pk", pixabay_key=None)
    assert route.call_count == 2
    assert len(result.candidates) == 1


@respx.mock
async def test_broken_download_is_dropped():
    respx.get(PEXAFY_URL).mock(
        return_value=httpx.Response(200, json={"data": [pexafy_photo(1), pexafy_photo(2)]})
    )
    respx.get("https://img.test/px1.jpg").mock(return_value=httpx.Response(200, content=b"<html>"))
    respx.get("https://img.test/px2.jpg").mock(return_value=httpx.Response(200, content=make_image((10, 10))))
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key="pk", pixabay_key=None)
    assert [c.url for c in result.candidates] == ["https://img.test/px2.jpg"]


async def test_no_keys_means_no_candidates():
    async with net.new_client() as client:
        result = await find_candidates(client, "cat", pexafy_key=None, pixabay_key=None)
    assert result.candidates == [] and result.problems == []


@respx.mock
async def test_decompression_bomb_is_dropped(monkeypatch):
    monkeypatch.setattr(images.Image, "MAX_IMAGE_PIXELS", 10)  # anything bigger is a "bomb"
    respx.get("https://img.test/big.jpg").respond(content=make_image((100, 100)))
    async with httpx.AsyncClient() as client:
        result = await images._download(client, images.Candidate("https://img.test/big.jpg", "Pixabay"))
    assert result is None
