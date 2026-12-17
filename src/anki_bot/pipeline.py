"""Job orchestration and state changes (PLAN.md §4–5). No Telegram code here.

RECEIVED ─enrich─▶ ENRICHED ─(picker sent)─▶ AWAITING_CHOICE ─choose─▶ READY ─try_add─▶ ADDED

A duplicate found in ENRICHED moves the job to CONFIRM_DUPLICATE, and one found
just before the add moves it from READY to CONFIRM_DUPLICATE_READY. "Add anyway"
sends it back (ENRICHED or READY, with allow_duplicate set); "Cancel" ends in
CANCELLED. A failed translation ends in FAILED, as does a note that Anki refuses.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import forvo
from .anki import AnkiClient, AnkiError, AnkiUnavailable
from .config import Settings
from .images import compress, find_candidates, image_query
from .parser import slugify
from .store import UNFINISHED, Job, JobStore, State
from .translate import DeepLTranslator, TranslationError, translate_entry

log = logging.getLogger(__name__)

MAX_DUPLICATES_SHOWN = 5
_SEARCH_SPECIALS = re.compile(r'([\\*_":])')
_TAG = re.compile(r"<[^>]*>")


@dataclass(frozen=True)
class Match:
    """An existing note, as plain text."""

    word: str
    translation: str


class DuplicateFound(AnkiError):
    """The note is already in Anki; the job now waits for Add anyway / Cancel.

    ``matches`` is empty when Anki itself refused the note as a duplicate.
    """

    def __init__(self, matches: list[Match]):
        super().__init__("the note is already in Anki")
        self.matches = matches


def search_text(text: str) -> str:
    """Escape Anki search specials so they match themselves."""
    return _SEARCH_SPECIALS.sub(r"\\\1", text)


def duplicate_query(settings: Settings, lookup: str) -> str:
    """deck:"Spanish" note:"Picture Words" "Word:*alacena*" (PLAN.md §4.4)."""
    return (
        f'deck:"{search_text(settings.anki_deck)}" '
        f'note:"{search_text(settings.anki_note_type)}" '
        f'"{search_text(settings.field_word)}:*{search_text(lookup)}*"'
    )


def plain_text(field_html: str) -> str:
    """A field's HTML as one line of text: tags dropped, entities decoded, spaces squeezed."""
    return " ".join(html.unescape(_TAG.sub(" ", field_html)).split())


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
        """Translate, fetch audio and pictures. Raises TranslationError after marking the job FAILED.

        Forvo needs no translation, so it runs alongside translation and the image search.
        """
        audio_task = asyncio.create_task(self.fetch_audio(job))
        try:
            translation, source = await translate_entry(job.entry, self.translator)
        except TranslationError as exc:
            audio_task.cancel()
            self.store.update(job.id, state=State.FAILED, error=str(exc))
            raise

        result = await find_candidates(
            self.http,
            image_query(translation, job.entry.terms[0].lookup),
            pexafy_key=self.settings.pexafy_api_key,
            pixabay_key=self.settings.pixabay_api_key,
        )
        candidates = []
        for i, c in enumerate(result.candidates, start=1):
            name = f"cand_{i}"
            self._save(job.id, name, c.data)
            candidates.append({"file": name, "source": c.source, "url": c.url})

        audio_files, audio_warnings = await audio_task
        moved = self.store.transition(
            job.id,
            State.RECEIVED,
            State.ENRICHED,
            translation=translation,
            translation_source=source,
            audio_files=audio_files,
            image_candidates=candidates,
            warnings=audio_warnings + [f"Pictures: {p}" for p in result.problems],
        )
        if not moved:  # cancelled with /cancel while fetching
            self.remove_media(job.id)
        return self.store.get(job.id)

    async def fetch_audio(self, job: Job) -> tuple[list[str], list[str]]:
        """One Forvo mp3 per term, saved in the job's media folder.

        Returns (file names in term order, warnings). Never raises: a missing or
        failed recording only means the note has less audio.
        """
        key = self.settings.forvo_api_key
        if not key:
            return [], []
        results = await asyncio.gather(*(self._fetch_term_audio(job, t.lookup) for t in job.entry.terms))
        files: list[str] = []
        warnings: list[str] = []
        for name, warning, _ in results:
            if name and name not in files:
                files.append(name)
            if warning and warning not in warnings:
                warnings.append(warning)
        used = max(used for _, _, used in results)
        if used > forvo.WARN_ABOVE:
            warnings.append(f"Forvo: {used} of {forvo.DAILY_LIMIT} requests used today")
        return files, warnings

    async def _fetch_term_audio(self, job: Job, word: str) -> tuple[str | None, str | None, int]:
        """Returns (file name or None, warning or None, Forvo requests used today)."""
        s = self.settings
        used = self.store.count_forvo_request()
        try:
            recording = await forvo.find_recording(self.http, s.forvo_api_key, word, s.forvo_preferred_country)
            if recording is None:
                log.info("job %s: no Forvo recording for %r", job.id, word)
                return None, f"Audio: Forvo has no recording of “{word}”", used
            data = await forvo.download(self.http, recording)
        except forvo.ForvoError as exc:
            log.warning("job %s: Forvo for %r: %s", job.id, word, exc)
            return None, f"Audio: {exc}", used
        name = f"forvo_{slugify(word)}_{job.id}.mp3"
        self._save(job.id, name, data)
        log.info(
            "job %s: Forvo %r by %s (%s, rate %d), %d bytes",
            job.id, word, recording.username, recording.country, recording.rate, len(data),
        )
        return name, None, used

    def _save(self, job_id: int, name: str, data: bytes) -> None:
        """Write a media file, creating the folder (a /cancel may have just removed it)."""
        folder = self.media_dir(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)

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

    # --- duplicates ---

    async def find_duplicates(self, job: Job, anki: AnkiClient | None = None) -> list[Match]:
        """Notes in the deck whose Word contains one of the job's lookup forms.

        Raises AnkiUnavailable if Anki is closed.
        """
        if anki is None:
            async with AnkiClient(self.settings.anki_connect_url) as own:
                return await self.find_duplicates(job, own)
        ids: set[int] = set()
        for term in job.entry.terms:
            ids.update(await anki.find_notes(duplicate_query(self.settings, term.lookup)))
        if not ids:
            return []
        infos = await anki.notes_info(sorted(ids)[:MAX_DUPLICATES_SHOWN])
        s = self.settings
        return [
            Match(
                word=plain_text(i["fields"].get(s.field_word, {}).get("value", "")),
                translation=plain_text(i["fields"].get(s.field_translation, {}).get("value", "")),
            )
            for i in infos
        ]

    async def check_before_picker(self, job: Job) -> list[Match]:
        """Run the duplicate check on an ENRICHED job.

        Returns the matches and moves the job to CONFIRM_DUPLICATE if there are any.
        Returns [] when there is nothing to ask: no match, "Add anyway" already given,
        or Anki closed (the check then runs again just before the add).
        """
        if job.allow_duplicate:
            return []
        try:
            matches = await self.find_duplicates(job)
        except AnkiUnavailable:
            log.info("job %s: Anki closed; duplicate check deferred to the add", job.id)
            return []
        except AnkiError as exc:
            log.warning("job %s: duplicate check failed: %s", job.id, exc)
            return []
        if matches and self.store.transition(job.id, State.ENRICHED, State.CONFIRM_DUPLICATE):
            log.info("job %s: %d possible duplicate(s) in Anki", job.id, len(matches))
            return matches
        return []

    def decide_duplicate(self, job_id: int, add_anyway: bool) -> State | None:
        """Apply the answer to Add anyway / Cancel.

        Returns the new state (ENRICHED, READY or CANCELLED), or None if the job was
        not waiting for this answer (a second tap).
        """
        job = self.store.get(job_id)
        if job is None:
            return None
        back = {State.CONFIRM_DUPLICATE: State.ENRICHED, State.CONFIRM_DUPLICATE_READY: State.READY}
        if job.state not in back:
            return None
        if add_anyway:
            new = back[job.state]
            done = self.store.transition(job_id, job.state, new, allow_duplicate=True)
        else:
            new = State.CANCELLED
            done = self.store.transition(job_id, job.state, new)
        if not done:
            return None
        log.info("job %s: duplicate answer %s → %s", job_id, "add" if add_anyway else "cancel", new)
        if new is State.CANCELLED:
            self.remove_media(job_id)
        return new

    # --- READY → ADDED ---

    async def try_add(self, job_id: int) -> Job | None:
        """Add a READY job to Anki. Returns the ADDED job, or None if it was not READY.

        Raises AnkiUnavailable (the job stays READY), DuplicateFound (the job now
        waits in CONFIRM_DUPLICATE_READY) or AnkiError (the job is FAILED).
        """
        async with self._add_lock:
            job = self.store.get(job_id)
            if job is None or job.state is not State.READY:
                return None
            try:
                async with AnkiClient(self.settings.anki_connect_url) as anki:
                    # Checked again here: the check at intake is skipped while Anki is
                    # closed, and a note with the same word may have been added since.
                    if not job.allow_duplicate:
                        matches = await self.find_duplicates(job, anki)
                        if matches:
                            raise DuplicateFound(matches)
                    note_id = await self._add_note(job, anki)
            except AnkiUnavailable:
                raise
            except DuplicateFound:
                self._ask_duplicate_after_choice(job.id)
                raise
            except AnkiError as exc:
                if "duplicate" in str(exc).lower() and not job.allow_duplicate:
                    # Anki's own check (same Word in the deck) caught what ours missed.
                    self._ask_duplicate_after_choice(job.id)
                    raise DuplicateFound([]) from exc
                self.store.update(job.id, state=State.FAILED, error=str(exc))
                raise
            job = self.store.update(job.id, state=State.ADDED, error=None)
        log.info("job %s: added note %s for %r", job.id, note_id, job.word)
        self.remove_media(job.id)
        return job

    def _ask_duplicate_after_choice(self, job_id: int) -> None:
        self.store.transition(job_id, State.READY, State.CONFIRM_DUPLICATE_READY)
        log.info("job %s: found in Anki just before the add; asking", job_id)

    async def _add_note(self, job: Job, anki: AnkiClient) -> int:
        s = self.settings
        folder = self.media_dir(job.id)
        sound_files = [
            await anki.store_media_file(name, (folder / name).read_bytes())
            for name in job.audio_files
        ]
        picture_file = None
        if job.chosen_image:
            data = (folder / job.chosen_image).read_bytes()
            picture_file = await anki.store_media_file(job.chosen_image, data)
        return await anki.add_note(
            s.anki_deck,
            s.anki_note_type,
            note_fields(s, job, picture_file, sound_files),
            allow_duplicate=job.allow_duplicate,
        )

    # --- /cancel ---

    async def cancel(self, job_id: int) -> tuple[bool, Job | None]:
        """Cancel a job that is not ADDED or CANCELLED yet (FAILED ones too, to clear them).

        Returns (cancelled?, the job as it is now). Holds the add lock so a note
        being added right now is either finished first or not added at all.
        """
        async with self._add_lock:
            job = self.store.get(job_id)
            if job is None:
                return False, None
            cancellable = [*UNFINISHED, State.FAILED]
            if not self.store.transition(job_id, cancellable, State.CANCELLED):
                return False, job
        log.info("job %s: cancelled from %s", job_id, job.state)
        self.remove_media(job_id)
        return True, self.store.get(job_id)

    def remove_media(self, job_id: int) -> None:
        shutil.rmtree(self.media_dir(job_id), ignore_errors=True)


def note_fields(
    settings: Settings, job: Job, picture_file: str | None, sound_files: list[str] | None = None
) -> dict[str, str]:
    """Anki fields are HTML, so the text is escaped. The last field is never written.

    ``picture_file`` and ``sound_files`` are the names Anki stored the media under.
    One [sound:] per term; Anki plays them one after another.
    """
    picture = f'<img src="{html.escape(picture_file)}">' if picture_file else ""
    sounds = job.audio_files if sound_files is None else sound_files
    return {
        settings.field_word: html.escape(job.word, quote=False),
        settings.field_translation: html.escape(job.translation or "", quote=False),
        settings.field_audio: " ".join(f"[sound:{f}]" for f in sounds),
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
