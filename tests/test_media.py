import io
import shutil
import subprocess

import pytest
from PIL import Image

from anki_bot import media
from anki_bot.media import MediaError, prepare, to_webp

pytestmark = pytest.mark.anyio
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def clip(path, seconds=2, size="480x360", source="testsrc2", sound=False) -> bytes:
    """A real video, with the codec every ffmpeg build has."""
    args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{source}=size={size}:rate=25:duration={seconds}"]
    if sound:
        args += ["-f", "lavfi", "-i", f"sine=duration={seconds}"]
    subprocess.run([*args, "-c:v", "mpeg4", str(path)], check=True)
    return path.read_bytes()


def gif(frames=4) -> bytes:
    images = [Image.new("RGB", (100, 60), (i * 60 % 256, i, 0)) for i in range(frames)]
    buf = io.BytesIO()
    images[0].save(buf, "GIF", save_all=True, append_images=images[1:], duration=200)
    return buf.getvalue()


def info(data):
    with Image.open(io.BytesIO(data)) as img:
        duration = 0
        for i in range(img.n_frames):
            img.seek(i)
            img.load()
            duration += img.info["duration"]
        return img.format, img.size, img.n_frames, img.info.get("loop"), duration


@needs_ffmpeg
async def test_video_becomes_a_small_looping_webp(tmp_path):
    data, ext = await prepare(clip(tmp_path / "a.mp4", sound=True), 480, 60)
    fmt, size, frames, loop, _ = info(data)
    assert (ext, fmt, size, loop) == ("webp", "WEBP", (320, 240), 0)
    assert frames > 10 and len(data) <= media.TARGET_BYTES


@needs_ffmpeg
async def test_long_video_is_cut(tmp_path):
    *_, duration = info(await to_webp(clip(tmp_path / "a.mp4", seconds=9, size="160x120")))
    assert 5500 <= duration <= 6500


@needs_ffmpeg
async def test_long_gif_is_not_cut(tmp_path):
    # Telegram sends a GIF as a video; a real .gif file is recognised by itself.
    data, _ = await prepare(clip(tmp_path / "a.mp4", seconds=9, size="160x120"), 480, 60, is_gif=True)
    assert 8500 <= info(data)[-1] <= 9500
    data, _ = await prepare(gif(frames=45), 480, 60)
    assert 8500 <= info(data)[-1] <= 9500


@needs_ffmpeg
async def test_gif_keeps_moving_and_is_not_enlarged():
    data, ext = await prepare(gif(), 480, 60)
    fmt, size, frames, _, _ = info(data)
    assert (ext, fmt, size) == ("webp", "WEBP", (100, 60)) and frames > 1


async def test_still_picture_is_compressed_as_before():
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), "teal").save(buf, "PNG")
    data, ext = await prepare(buf.getvalue(), 480, 60)
    with Image.open(io.BytesIO(data)) as img:
        assert (ext, img.format, img.size) == ("jpg", "JPEG", (480, 320))


@needs_ffmpeg
@pytest.mark.parametrize("data", [b"not a video", b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n"])
async def test_other_files_are_refused(data):
    with pytest.raises(MediaError, match="could not read"):
        await prepare(data, 480, 60)


async def test_second_attempt_and_size_limit(monkeypatch):
    sizes = {12: media.TARGET_BYTES + 1, 8: 1000}
    tried = []

    async def fake(source, target, fps, quality, seconds):
        tried.append(fps)
        return b"x" * sizes[fps]

    monkeypatch.setattr(media, "_convert", fake)
    assert len(await to_webp(b"v")) == 1000 and tried == [12, 8]
    tried.clear()
    sizes.update({12: media.MAX_BYTES + 2, 8: media.MAX_BYTES - 1})
    assert len(await to_webp(b"v")) == media.MAX_BYTES - 1 and tried == [12, 8]
    tried.clear()
    sizes.update({8: media.MAX_BYTES + 1, 6: 1000})
    assert len(await to_webp(b"v")) == 1000 and tried == [12, 8, 6]
    sizes[6] = media.MAX_BYTES + 1
    with pytest.raises(MediaError, match="too big"):
        await to_webp(b"v")


async def test_missing_ffmpeg_is_explained(monkeypatch):
    monkeypatch.setattr(media, "FFMPEG", "no-such-ffmpeg")
    with pytest.raises(MediaError, match="not installed"):
        await to_webp(b"v")


@needs_ffmpeg
async def test_slow_conversion_is_stopped(monkeypatch, tmp_path):
    data = clip(tmp_path / "a.mp4")
    monkeypatch.setattr(media, "FFMPEG_TIMEOUT", 0)
    with pytest.raises(MediaError, match="too long"):
        await to_webp(data)
