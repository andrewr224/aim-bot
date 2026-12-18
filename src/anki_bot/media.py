"""The user's own GIF, photo or video, made ready for a card (PLAN.md §15.1–15.2).

Still pictures are compressed like any other (images.py). Anything that moves
becomes an animated WebP: Telegram delivers GIFs as silent MP4s, which Anki does
not play reliably inside a card, while an animated WebP works in a plain <img>.
"""

from __future__ import annotations

import asyncio
import io
import logging
import tempfile
from pathlib import Path

from PIL import Image

from .images import compress

log = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
FFMPEG_TIMEOUT = 30  # seconds
MAX_SECONDS = 6
MAX_SIDE = 320
TARGET_BYTES = 400 * 1024  # above this, try again smaller
MAX_BYTES = 1024 * 1024  # above this, give up
ATTEMPTS = ((12, 60), (8, 40))  # (frames per second, WebP quality)
# Only plain video and GIF files: formats such as playlists can point at other files.
INPUT_FORMATS = "mov,matroska,webm,gif"


class MediaError(ValueError):
    """The file cannot be used. str(error) is safe to show the user."""


async def prepare(data: bytes, max_side: int, keep_max_kb: int) -> tuple[bytes, str]:
    """(bytes for Anki, file extension). ``max_side`` and ``keep_max_kb`` are for still
    pictures, as in images.compress. Raises MediaError if the file cannot be used."""
    if await asyncio.to_thread(_is_still, data):
        try:
            return await asyncio.to_thread(compress, data, max_side, keep_max_kb), "jpg"
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            log.warning("own picture unusable: %s", exc)
            raise MediaError("I could not read that picture.") from exc
    return await to_webp(data), "webp"


def _is_still(data: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return getattr(img, "n_frames", 1) == 1
    except Image.DecompressionBombError as exc:
        raise MediaError("That picture is too large.") from exc
    except (OSError, SyntaxError, ValueError):
        return False  # not a picture: a video, or something ffmpeg will refuse


async def to_webp(data: bytes) -> bytes:
    """The first seconds of a video or GIF as a small, silent, looping WebP."""
    with tempfile.TemporaryDirectory(prefix="anki-bot-") as folder:
        source = Path(folder) / "in"
        source.write_bytes(data)
        best: bytes | None = None
        for fps, quality in ATTEMPTS:
            out = await _convert(source, Path(folder) / f"out{fps}.webp", fps, quality)
            if best is None or len(out) < len(best):
                best = out
            if len(best) <= TARGET_BYTES:
                break
    if len(best) > MAX_BYTES:
        raise MediaError("That clip is too big for a card, even after shrinking it. Try a shorter or calmer one.")
    return best


async def _convert(source: Path, target: Path, fps: int, quality: int) -> bytes:
    scale = f"scale='min({MAX_SIDE},iw)':'min({MAX_SIDE},ih)':force_original_aspect_ratio=decrease"
    args = [
        "-nostdin", "-v", "error", "-y",
        "-protocol_whitelist", "file", "-format_whitelist", INPUT_FORMATS,
        "-t", str(MAX_SECONDS), "-i", str(source),
        "-map", "0:v:0", "-an", "-vf", f"fps={fps},{scale}",
        "-c:v", "libwebp_anim", "-quality", str(quality), "-loop", "0", str(target),
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            FFMPEG, *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
    except OSError as exc:
        log.error("cannot run ffmpeg: %s", exc)
        raise MediaError("ffmpeg is not installed, so I can only use still pictures.") from exc
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), FFMPEG_TIMEOUT)
    except TimeoutError as exc:
        raise MediaError("Converting that clip took too long.") from exc
    finally:
        if process.returncode is None:  # timed out, or the bot is stopping
            process.kill()
            await process.wait()
    if process.returncode != 0 or not target.exists() or not target.stat().st_size:
        log.warning("ffmpeg failed (%s): %s", process.returncode, stderr.decode(errors="replace").strip()[-500:])
        raise MediaError("I could not read that file as a GIF or video.")
    return target.read_bytes()
