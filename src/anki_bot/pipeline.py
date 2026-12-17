"""Job orchestration and state changes (PLAN.md §4–5). No Telegram code here.

RECEIVED ─enrich─▶ ENRICHED ─(picker sent)─▶ AWAITING_CHOICE ─choose─▶ READY ─try_add─▶ ADDED
A failed translation ends in FAILED, as does a note that Anki refuses.
"""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
from pathlib import Path

import httpx

from .anki import AnkiClient, AnkiError, AnkiUnavailable
from .config import Settings
from .images import compress, find_candidates, image_query
from .parser import slugify
from .store import Job, JobStore, State
from .translate import DeepLTranslator, TranslationError, translate_entry

log = logging.getLogger(__name__)


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        store: JobStore,
        translator: DeepLTranslator | None,
        http: httpx.AsyncClient,
    ):
        self.settings = settings
        self.store = store
        self.translator = translator
        self.http = http
        # One add at a time: a tap and the retry loop must not add the same job twice.
        self._add_lock = asyncio.Lock()

    def media_dir(self, job_id: int) -> Path:
        return self.settings.media_dir / str(job_id)

    # --- RECEIVED → ENRICHED ---

    async def enrich(self, job: Job) -> Job:
        """Translate and fetch pictures. Raises TranslationError after marking the job FAILED."""
        try:
            translation, source = await translate_entry(job.entry, self.translator)
        except TranslationError as exc:
            self.store.update(job.id, state=State.FAILED, error=str(exc))
            raise

        result = await find_candidates(
            self.http,
            image_query(translation, job.entry.terms[0].lookup),
            pexafy_key=self.settings.pexafy_api_key,
            pixabay_key=self.settings.pixabay_api_key,
        )
        folder = self.media_dir(job.id)
        folder.mkdir(parents=True, exist_ok=True)
        candidates = []
        for i, c in enumerate(result.candidates, start=1):
            name = f"cand_{i}"
            (folder / name).write_bytes(c.data)
            candidates.append({"file": name, "source": c.source, "url": c.url})

        return self.store.update(
            job.id,
            translation=translation,
            translation_source=source,
            image_candidates=candidates,
            warnings=[f"Pictures: {p}" for p in result.problems],
            state=State.ENRICHED,
        )

    def candidate_data(self, job: Job) -> list[bytes]:
        folder = self.media_dir(job.id)
        return [(folder / c["file"]).read_bytes() for c in job.image_candidates]

    # --- AWAITING_CHOICE → READY ---

    async def choose(self, job: Job, number: int | None) -> bool:
        """Record the tap: picture ``number`` (1-based) or None for Skip.

        Returns False if the job had already left AWAITING_CHOICE (a second tap).
        """
        if job.state is not State.AWAITING_CHOICE:
            return False
        chosen = None
        if number is not None:
            candidate = job.image_candidates[number - 1]
            folder = self.media_dir(job.id)
            data = (folder / candidate["file"]).read_bytes()
            picture = await asyncio.to_thread(
                compress, data, self.settings.image_max_side, self.settings.image_keep_max_kb
            )
            chosen = f"pic_{slugify(job.entry.terms[0].lookup)}_{job.id}.jpg"
            (folder / chosen).write_bytes(picture)
            log.info(
                "job %s: picture %s from %s, %d → %d bytes",
                job.id, number, candidate["source"], len(data), len(picture),
            )
        return self.store.transition(job.id, State.AWAITING_CHOICE, State.READY, chosen_image=chosen)

    # --- READY → ADDED ---

    async def try_add(self, job_id: int) -> Job | None:
        """Add a READY job to Anki. Returns the ADDED job, or None if it was not READY.

        Raises AnkiUnavailable (the job stays READY) or AnkiError (the job is FAILED).
        """
        async with self._add_lock:
            job = self.store.get(job_id)
            if job is None or job.state is not State.READY:
                return None
            try:
                note_id = await self._add_note(job)
            except AnkiUnavailable:
                raise
            except AnkiError as exc:
                self.store.update(job.id, state=State.FAILED, error=str(exc))
                raise
            job = self.store.update(job.id, state=State.ADDED, error=None)
        log.info("job %s: added note %s for %r", job.id, note_id, job.word)
        self.remove_media(job.id)
        return job

    async def _add_note(self, job: Job) -> int:
        s = self.settings
        async with AnkiClient(s.anki_connect_url) as anki:
            picture_file = None
            if job.chosen_image:
                data = (self.media_dir(job.id) / job.chosen_image).read_bytes()
                picture_file = await anki.store_media_file(job.chosen_image, data)
            return await anki.add_note(
                s.anki_deck,
                s.anki_note_type,
                note_fields(s, job, picture_file),
                allow_duplicate=job.allow_duplicate,
            )

    def remove_media(self, job_id: int) -> None:
        shutil.rmtree(self.media_dir(job_id), ignore_errors=True)


def note_fields(settings: Settings, job: Job, picture_file: str | None) -> dict[str, str]:
    """Anki fields are HTML, so the text is escaped. The last field is never written."""
    picture = f'<img src="{html.escape(picture_file)}">' if picture_file else ""
    return {
        settings.field_word: html.escape(job.word, quote=False),
        settings.field_translation: html.escape(job.translation or "", quote=False),
        settings.field_audio: " ".join(f"[sound:{f}]" for f in job.audio_files),
        settings.field_picture: picture,
    }


def format_summary(job: Job) -> str:
    text = (
        f"✅ Added: {job.word} — {job.translation}"
        f" · 🔊 {len(job.audio_files)}/{len(job.terms)}"
        f" · 🖼 {'yes' if job.chosen_image else 'no'}"
    )
    for warning in job.warnings:
        text += f"\n⚠️ {warning}"
    return text
