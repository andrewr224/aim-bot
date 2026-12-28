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
import secrets
import shutil
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from . import audio as au
from . import card as cards
from . import dictionary, forvo, media
from .anki import AnkiClient, AnkiError, AnkiUnavailable, check_deck
from .config import Settings
from .decks import ENGLISH_ROLES, DeckConfig
from .images import SearchResult, compress, find_candidates, image_query
from .parser import Entry, entry_text, lookup_form, parse_entry, slugify
from .store import UNFINISHED, Job, JobStore, State
from .translate import DeepLTranslator, TranslationError, clean_translations, picture_english, translate_entry

log = logging.getLogger(__name__)

MAX_DUPLICATES_SHOWN = 5
MAX_DUPLICATES_READ = 200  # to put the exact matches first
ALREADY_HANDLED = "This one is already handled."
MAX_PICTURES = 4  # on one card
TOO_MANY_PICTURES = f"A card holds up to {MAX_PICTURES} pictures. Untick one first."
MEANINGS_ASKED = 24  # meanings sent to DeepL by More translations, one request each
DEEPL_AT_ONCE = 4
MAX_TRANSLATIONS = 10  # to choose from, with the one from before
BASE_FORM_TIMEOUT = 8.0  # seconds; the button is not worth holding a word up for
STALE_AFTER = timedelta(minutes=105)  # Forvo's mp3 links expire after about 2 h
_SEARCH_SPECIALS = re.compile(r'([\\*_":])')


@dataclass(frozen=True)
class Match:
    """An existing note, as plain text."""

    word: str
    translation: str
    # Set if ✏️ Update card can change it: it has the deck's note type.
    note_id: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class PictureBatch:
    """A batch of pictures from More pictures or Search for…, not yet shown."""

    number: int  # becomes the job's image_batch once shown
    query: str
    new_query: bool  # from Search for…, rather than More pictures
    candidates: list[dict[str, str]]  # as in Job.image_candidates
    paging: dict[str, dict]
    seen_urls: list[str]
    problems: list[str]
    exhausted: bool  # no provider has anything more for this query


@dataclass(frozen=True)
class AudioStep:
    """A batch of recordings for one term, downloaded but not yet shown."""

    index: int  # which term
    term: dict  # the term's audio state with the batch added
    new_ids: list[int]  # the batch; empty when nothing new was found
    warnings: list[str]
    new_word: bool  # from 🔍 Other word…, so the term's old tracks are gone


class AddFailed(AnkiError):
    """Something other than Anki went wrong while adding; the job is FAILED."""


class DuplicateFound(AnkiError):
    """The note is already in Anki; the job now waits for Add anyway / Cancel.

    ``matches`` is empty when Anki itself refused the note as a duplicate.
    """

    def __init__(self, matches: list[Match]):
        super().__init__("the note is already in Anki")
        self.matches = matches


class CardChanged(AnkiError):
    """The card to update was changed in Anki after its choice message was made."""


async def read_note(anki: AnkiClient, note_id: int) -> dict[str, str]:
    infos = await anki.notes_info([note_id])
    if not infos or not infos[0].get("fields"):
        raise AnkiError("that card is not in Anki any more")
    return {name: f["value"] for name, f in infos[0]["fields"].items()}


async def read_media(anki: AnkiClient, src: str | None) -> bytes | None:
    for name in cards.file_names(src) if src else []:
        data = await anki.retrieve_media_file(name)
        if data:
            return data
    return None


def same_fields(now: dict[str, str], fields: dict[str, str]) -> bool:
    """Whether the note has these fields. Anki may save accents in another Unicode form."""
    def norm(text: str) -> str:
        return unicodedata.normalize("NFC", text)

    return all(norm(now.get(name, "")) == norm(value) for name, value in fields.items())


async def write_note(anki: AnkiClient, note_id: int, fields: dict[str, str]) -> None:
    await anki.update_note_fields(note_id, fields)
    if not same_fields(await read_note(anki, note_id), fields):
        # A known limit of AnkiConnect: an open editor writes its old text back.
        raise AnkiError("Anki did not keep the change. Close the card in Anki's Browser, then send the word again")


def one_recording(job: Job) -> bool:
    """The card has one recording and the job one term, so a tick replaces the other."""
    return len(job.card.get("sounds", [])) == 1 and len(job.audio) == 1


def with_sound(card: dict, number: int, keep: bool) -> dict:
    sounds = [{**s, "keep": keep} if n == number else s for n, s in enumerate(card["sounds"])]
    return {**card, "sounds": sounds}


def media_name(prefix: str, word: str, job_id: int, ext: str) -> str:
    """pic_gato_4_3f9a1c2e.jpg: the random part keeps names unique across databases,
    so a new note never replaces another note's file in Anki's media folder."""
    return f"{prefix}_{slugify(word)}_{job_id}_{secrets.token_hex(4)}.{ext}"


def picture_token(choice: dict) -> str:
    """The random part of a selected picture's file name, short enough for a button."""
    return choice["file"].rsplit(".", 1)[0].rsplit("_", 1)[-1]


def job_tag(job: Job) -> str:
    """A tag only this job's note carries, to recognise it if an add timed out."""
    stamp = "".join(ch for ch in job.created_at if ch.isdigit())[:14]
    return f"telegram-bot-job-{job.id}-{stamp}"


def search_text(text: str) -> str:
    """Escape Anki search specials so they match themselves."""
    return _SEARCH_SPECIALS.sub(r"\\\1", text)


def duplicate_query(deck: DeckConfig, lookup: str) -> str:
    """Notes of the deck, of any type, with ``lookup`` as whole words in a word field
    (PLAN.md §16.6): "cat" finds "the cat" but not "category"."""
    # Fields hold HTML, where a space may be written &nbsp; and & is always &amp;.
    words = [re.escape(html.escape(w, quote=False)) for w in lookup.split()]
    pattern = r"(?:^|\W)" + r"(?:\s|&nbsp;)+".join(words) + r"(?:\W|$)"
    pattern = pattern.replace('"', '\\"')  # the only character Anki needs escaped after re:
    fields = " OR ".join(f'"{search_text(name)}:re:{pattern}"' for name in deck.word_fields)
    return f'deck:"{search_text(deck.deck)}" ({fields})'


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
        # Jobs being fetched or taken to the picker right now, so nothing else starts them again.
        self.busy: set[int] = set()
        # One word at a time per topic (PLAN.md §17): a lock per (chat_id, thread_id),
        # the fetches running in the background, and the "📥 N more waiting" count
        # each choice message shows, by job id.
        self.topic_locks: defaultdict[tuple[int, int | None], asyncio.Lock] = defaultdict(asyncio.Lock)
        self.tasks: set[asyncio.Task] = set()
        self.shown_waiting: dict[int, int] = {}

    def media_dir(self, job_id: int) -> Path:
        return self.settings.media_dir / str(job_id)

    # --- RECEIVED → ENRICHED ---

    async def enrich(self, job: Job) -> Job:
        """Translate, fetch audio and pictures: whatever the deck's fields need.

        Any error marks the job FAILED and is raised again: TranslationError when
        DeepL fails, anything else for an unexpected problem.
        Forvo and the dictionary need no translation, so they run alongside translation
        and the image search.
        """
        audio_task = asyncio.create_task(self.fetch_audio(job))
        meanings_task = asyncio.create_task(self.fetch_meanings(job))
        base_task = asyncio.create_task(self.fetch_base_form(job))
        try:
            # A translation the user gave is kept even if no field takes it.
            translation, source = job.entry.translation, "you"
            if job.deck.has("translation"):
                translation, source = await translate_entry(job.entry, self.translator, job.deck)
            query, result, warnings = None, SearchResult(candidates=[], problems=[]), []
            if job.deck.has("picture"):
                query, warnings = await self._picture_query(job, translation)
                result = await self._search(query)
            candidates = self._save_candidates(job.id, 0, result)
            audio_terms, audio_warnings = await audio_task
            meanings = await meanings_task
            base_form = await base_task
        except Exception as exc:
            error = str(exc) if isinstance(exc, TranslationError) else describe(exc)
            self.store.transition(job.id, State.RECEIVED, State.FAILED, error=error)
            raise
        finally:
            audio_task.cancel()  # no-op when it finished
            meanings_task.cancel()
            base_task.cancel()
        moved = self.store.transition(
            job.id,
            State.RECEIVED,
            State.ENRICHED,
            translation=translation,
            translation_source=source,
            audio=audio_terms,
            audio_files=audio_files_of(audio_terms),
            meanings=meanings,
            base_form=meanings.get("base_form") or base_form,
            image_candidates=candidates,
            image_query=query,
            image_paging=result.paging,
            seen_urls=[c.url for c in result.candidates],
            image_batch=0,
            warnings=comment_warnings(job) + audio_warnings + warnings + picture_warnings(result.problems),
        )
        if not moved:  # cancelled with /cancel while fetching
            self.remove_media(job.id)
        return self.store.get(job.id)

    async def _picture_query(self, job: Job, translation: str | None) -> tuple[str, list[str]]:
        """(words to search pictures for, warnings): English, which the picture sites
        understand best. It is the word itself, the translation, or one more request."""
        lookup = job.entry.terms[0].lookup
        if job.deck.language == "en":
            return lookup, []
        if translation and job.deck.translate_to.startswith("EN"):
            return image_query(translation, lookup), []
        try:
            english = await picture_english(job.entry, self.translator, job.deck)
        except TranslationError as exc:
            # The card does not need the English, so this does not fail the job.
            return image_query(translation, lookup), [f"Pictures: not searched in English ({exc})"]
        return image_query(english, lookup), []

    async def _search(self, query: str, paging: dict | None = None, seen: list[str] = ()) -> SearchResult:
        return await find_candidates(
            self.http,
            query,
            pexafy_key=self.settings.pexafy_api_key,
            pixabay_key=self.settings.pixabay_api_key,
            paging=paging,
            seen=seen,
        )

    def _save_candidates(self, job_id: int, batch: int, result: SearchResult) -> list[dict[str, str]]:
        """Write a batch's pictures as cand_<batch>_<n>. Each batch has its own names,
        so a tap on the old picker never reads a half-written new one."""
        candidates = []
        for i, c in enumerate(result.candidates, start=1):
            name = f"cand_{batch}_{i}"
            self._save(job_id, name, c.data)
            candidates.append({"file": name, "source": c.source, "url": c.url})
        return candidates

    async def fetch_audio(self, job: Job) -> tuple[list[dict], list[str]]:
        """Per term: every Forvo recording, ranked, with the first batch downloaded.

        Returns (audio state per term, warnings). Never raises: a failed lookup
        only means that term has no recordings to choose from.
        """
        if not self.settings.forvo_api_key or not job.deck.has("audio"):
            return [], []
        scores = self.store.speaker_scores(job.deck.language)
        results = await asyncio.gather(
            *(self._start_term(job, t.lookup, scores) for t in job.entry.terms)
        )
        terms = [term for term, _, _ in results]
        warnings: list[str] = []
        for _, term_warnings, _ in results:
            warnings += [w for w in term_warnings if w not in warnings]
        used = max(used for _, _, used in results)
        if used > forvo.WARN_ABOVE:
            warnings.append(f"Forvo: {used} of {forvo.DAILY_LIMIT} requests used today")
        return terms, warnings

    async def _start_term(self, job: Job, word: str, scores: dict[str, int]) -> tuple[dict, list[str], int]:
        """Look ``word`` up and show its first batch. Returns (term, warnings, requests used today)."""
        used = self.store.count_forvo_request()
        try:
            options = await forvo.find_recordings(self.http, self.settings.forvo_api_key, word, job.deck.language)
        except forvo.ForvoError as exc:
            log.warning("job %s: Forvo for %r: %s", job.id, word, exc)
            return au.new_term(word, [], _now(), error=str(exc)), [f"Audio: {exc}"], used
        except Exception as exc:  # never let audio sink the job
            log.warning("job %s: Forvo for %r: %s", job.id, word, describe(exc))
            return au.new_term(word, [], _now(), error="Forvo failed unexpectedly"), ["Audio: Forvo failed unexpectedly"], used
        term = au.new_term(word, au.rank(options, scores, job.deck.forvo_country), _now())
        log.info("job %s: Forvo has %d recording(s) of %r", job.id, len(options), word)
        term, warnings = await self._download_batch(job, term, au.next_batch(term))
        return term, warnings, used

    async def _download_batch(self, job: Job, term: dict, batch: list[dict]) -> tuple[dict, list[str]]:
        """Download ``batch`` and return the term with it shown, plus warnings.

        A list older than STALE_AFTER, or a link that answers 403/404, is fetched
        again first (one counted Forvo request) and its recordings found by id.
        A recording that still fails is left out of the batch.
        """
        if not batch:
            return term, []
        refreshed = False
        if _age(term["fetched_at"]) > STALE_AFTER:
            term, refreshed = await self._refresh(job, term), True
        warnings: list[str] = []
        files: dict[str, str] = {}
        todo = [o["id"] for o in batch]
        for attempt in range(2):
            options = {o["id"]: o for o in term["options"]}
            results = await asyncio.gather(
                *(self._download_one(job, term["word"], options[i]) for i in todo),
                return_exceptions=True,
            )
            expired = []
            for recording_id, result in zip(todo, results, strict=True):
                if isinstance(result, forvo.LinkExpired):
                    expired.append(recording_id)
                elif isinstance(result, BaseException):
                    log.warning("job %s: Forvo download: %s", job.id, describe(result))
                else:
                    files[str(recording_id)] = result
            if not expired or refreshed or attempt == 1:
                if expired:
                    log.warning("job %s: %d Forvo link(s) still refused", job.id, len(expired))
                break
            term, refreshed, todo = await self._refresh(job, term), True, expired
        shown = [o for o in batch if str(o["id"]) in files]
        if len(shown) < len(batch):
            warnings.append(f"Audio: {len(batch) - len(shown)} recording(s) of “{term['word']}” could not be downloaded")
        return au.add_batch(term, shown, files), warnings

    async def _download_one(self, job: Job, word: str, option: dict) -> str:
        data = await forvo.download(self.http, option["pathmp3"])
        name = media_name("forvo", word, job.id, "mp3")
        self._save(job.id, name, data)
        log.info(
            "job %s: Forvo %r by %s (%s, rate %d), %d bytes",
            job.id, word, option["username"], option["country"], option["rate"], len(data),
        )
        return name

    async def _refresh(self, job: Job, term: dict) -> dict:
        """Fetch the list again for fresh mp3 links; the ranking stays as it was."""
        self.store.count_forvo_request()
        try:
            fresh = await forvo.find_recordings(self.http, self.settings.forvo_api_key, term["word"], job.deck.language)
        except Exception as exc:
            log.warning("job %s: refreshing Forvo links for %r: %s", job.id, term["word"], describe(exc))
            return term
        links = {o["id"]: o["pathmp3"] for o in fresh}
        options = [{**o, "pathmp3": links.get(o["id"], o["pathmp3"])} for o in term["options"]]
        log.info("job %s: Forvo links for %r fetched again", job.id, term["word"])
        return {**term, "options": options, "fetched_at": _now()}

    # --- AWAITING_CHOICE: choosing the audio (PLAN.md §14) ---

    async def audio_more(self, job: Job, index: int, *, hidden: bool = False) -> AudioStep:
        """🔄 More audio (or 👁 Show hidden): the next batch for term ``index``, downloaded.

        Nothing is saved until commit_audio. ``step.new_ids`` is empty when nothing is left.
        """
        term = job.audio[index]
        new, warnings = await self._download_batch(job, term, au.next_batch(term, hidden=hidden))
        new_ids = new["batches"][-1] if len(new["batches"]) > len(term["batches"]) else []
        return AudioStep(index, new, new_ids, warnings, new_word=False)

    async def audio_other_word(self, job: Job, index: int, word: str) -> AudioStep:
        """🔍 Other word…: look ``word`` up for term ``index`` and show its first batch.

        The old word's tracks are dropped once this is committed. If Forvo has nothing
        (or fails), ``new_ids`` is empty and the term stays as it was.
        """
        term, warnings, _ = await self._start_term(job, word, self.store.speaker_scores(job.deck.language))
        new_ids = term["batches"][0] if term["batches"] else []
        if term["error"] and not warnings:
            warnings = [f"Audio: {term['error']}"]
        return AudioStep(index, term, new_ids, warnings, new_word=True)

    def commit_audio(self, job: Job, step: AudioStep, album_ids: list[int]) -> Job | None:
        """Save a shown batch. Returns the updated job, or None if it left AWAITING_CHOICE."""
        term = dict(step.term)
        term["album_ids"] = album_ids if step.new_word else [*job.audio[step.index]["album_ids"], *album_ids]
        if job.card:  # the card has its audio: new recordings are only offered
            old = job.audio[step.index]
            keep = {"ticked": None, "no_audio": True} if step.new_word else {k: old[k] for k in ("ticked", "no_audio")}
            term.update(keep)
        warnings = list(job.warnings) + [w for w in step.warnings if w not in job.warnings]
        if not self._set_audio(job, step.index, term, warnings=warnings):
            self.drop_audio(job, step)
            return None
        log.info(
            "job %s: audio batch for %r: %s",
            job.id, term["word"], ", ".join(au.option(term, i)["username"] for i in step.new_ids),
        )
        return self.store.get(job.id)

    def drop_audio(self, job: Job, step: AudioStep) -> None:
        folder = self.media_dir(job.id)
        for recording_id in step.new_ids:
            name = step.term["files"].get(str(recording_id))
            if name:
                (folder / name).unlink(missing_ok=True)

    def audio_tick(self, job: Job, index: int, track: int) -> Job | None:
        """Tick track ``track`` of term ``index``. None if the tap no longer applies."""
        if job.state is not State.AWAITING_CHOICE or not 0 <= index < len(job.audio):
            return None
        term = au.tick(job.audio[index], track)
        fields = {}
        if one_recording(job):  # one or the other
            fields["card"] = with_sound(job.card, 0, False)
        if term is None or not self._set_audio(job, index, term, **fields):
            return None
        return self.store.get(job.id)

    def audio_none(self, job: Job, index: int) -> Job | None:
        """🚫 No audio for term ``index``."""
        if job.state is not State.AWAITING_CHOICE or not 0 <= index < len(job.audio):
            return None
        if not self._set_audio(job, index, au.no_audio(job.audio[index])):
            return None
        return self.store.get(job.id)

    def _set_audio(self, job: Job, index: int, term: dict, **fields) -> bool:
        terms = list(job.audio)
        terms[index] = term
        return self.store.transition(
            job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE,
            audio=terms, audio_files=audio_files_of(terms), **fields,
        )

    # --- meanings and synonyms (PLAN.md §20) ---

    async def fetch_meanings(self, job: Job) -> dict:
        """The meanings of the first term, or {} if no field takes them. Never raises: a
        failed lookup is shown in the choice message, and the word can still be added."""
        if not job.deck.needs_dictionary:
            return {}
        return await self._look_up(job, job.entry.terms[0].original)

    async def fetch_base_form(self, job: Job) -> str | None:
        """The word that this one is only a form of (PLAN.md §23), for the → button.
        Never raises: a failed lookup only means no button."""
        if len(job.entry.terms) != 1 or job.deck.needs_dictionary:  # fetch_meanings finds it too
            return None
        word = job.entry.terms[0].lookup
        try:
            async with asyncio.timeout(BASE_FORM_TIMEOUT):
                return await dictionary.base_form(self.http, word, job.deck.language)
        except Exception as exc:
            log.warning("job %s: base form of %r: %s", job.id, word, describe(exc))
            return None

    async def _look_up(self, job: Job, text: str) -> dict:
        text = " ".join(text.replace("’", "'").split())  # phones type a curly apostrophe
        word = lookup_form(text, "en")
        article = text.split()[0] if word != text else ""
        try:
            meanings = await dictionary.look_up(self.http, word, article)
        except dictionary.DictionaryError as exc:
            log.warning("job %s: meanings of %r: %s", job.id, word, exc)
            return dictionary.failed(word, str(exc))
        except Exception as exc:  # never let the dictionary sink the job
            log.warning("job %s: meanings of %r: %s", job.id, word, describe(exc))
            return dictionary.failed(word, "the lookup failed unexpectedly")
        log.info("job %s: %d meaning(s) of %r (as %r)", job.id, len(meanings["senses"]), word, meanings["found_as"])
        return meanings

    async def meanings_other_word(self, job: Job, text: str) -> tuple[Job | None, dict]:
        """Look another word up. Returns (the updated job, what was found); the job is
        None, and keeps its meanings, if nothing was found or it left AWAITING_CHOICE."""
        found = await self._look_up(job, text)
        if not found["senses"]:
            return None, found
        found["no_synonyms"] = job.meanings.get("no_synonyms", False)
        return self.set_meanings(job, found), found

    def set_meanings(self, job: Job, meanings: dict | None) -> Job | None:
        """Save a tick, More meanings or the synonyms switch. None if it no longer applies."""
        if meanings is None or not self.store.transition(
            job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, meanings=meanings
        ):
            return None
        return self.store.get(job.id)

    def _save(self, job_id: int, name: str, data: bytes) -> None:
        """Write a media file, creating the folder (a /cancel may have just removed it)."""
        folder = self.media_dir(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)

    def candidate_data(self, job: Job) -> list[bytes]:
        return self.candidate_data_of(job.id, job.image_candidates)

    def candidate_data_of(self, job_id: int, candidates: list[dict[str, str]]) -> list[bytes]:
        folder = self.media_dir(job_id)
        return [(folder / c["file"]).read_bytes() for c in candidates]

    # --- AWAITING_CHOICE: more pictures (PLAN.md §13) ---

    async def next_pictures(self, job: Job, query: str | None = None) -> PictureBatch:
        """Search the next batch: more for the current query, or page 1 of ``query``.

        The new files are saved, but the job is unchanged until commit_pictures.
        URLs already shown for the job are skipped either way.
        """
        new_query = query is not None
        query = query if new_query else job.image_query
        result = await self._search(query, None if new_query else job.image_paging, job.seen_urls)
        batch = job.image_batch + 1
        return PictureBatch(
            number=batch,
            query=query,
            new_query=new_query,
            candidates=self._save_candidates(job.id, batch, result),
            paging=result.paging,
            seen_urls=job.seen_urls + [c.url for c in result.candidates],
            problems=result.problems,
            exhausted=result.exhausted,
        )

    def commit_pictures(self, job: Job, batch: PictureBatch, picker_message_id: int) -> bool:
        """Make a shown batch the job's current one and delete the previous files.

        Returns False (and drops the batch's files) if the job left AWAITING_CHOICE
        meanwhile, e.g. a /cancel.
        """
        warnings = list(job.warnings)
        warnings += [w for w in picture_warnings(batch.problems) if w not in warnings]
        done = self.store.transition(
            job.id,
            State.AWAITING_CHOICE,
            State.AWAITING_CHOICE,
            image_candidates=batch.candidates,
            image_query=batch.query,
            image_paging=batch.paging,
            seen_urls=batch.seen_urls,
            image_batch=batch.number,
            picker_message_id=picker_message_id,
            warnings=warnings,
        )
        self._remove_files(job.id, job.image_candidates if done else batch.candidates)
        if done:
            log.info(
                "job %s: picture batch %s for %r, %d candidates",
                job.id, batch.number, batch.query, len(batch.candidates),
            )
        return done

    def keep_paging(self, job: Job, batch: PictureBatch) -> None:
        """More pictures found nothing new: remember how far the providers got anyway,
        so the next tap does not ask the same pages again."""
        self._remove_files(job.id, batch.candidates)
        if not batch.new_query:
            self.store.transition(
                job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE,
                image_paging=batch.paging, seen_urls=batch.seen_urls,
            )

    def drop_pictures(self, job: Job, batch: PictureBatch) -> None:
        """A batch that could not be shown: delete its files and leave the job as it was."""
        self._remove_files(job.id, batch.candidates)

    def _remove_files(self, job_id: int, candidates: list[dict[str, str]]) -> None:
        folder = self.media_dir(job_id)
        for c in candidates:
            (folder / c["file"]).unlink(missing_ok=True)

    # --- AWAITING_CHOICE: selecting pictures (PLAN.md §18.2, §27) ---

    async def select_picture(self, job: Job, number: int | None, batch: int | None = None) -> str | None:
        """Tick or untick picture ``number`` (1-based) of ``batch``; None unticks them all.

        The picture is compressed now, so the selection survives the next batch, whose
        arrival deletes the candidates. Returns None when done, else why not, to show.
        """
        if job.state is not State.AWAITING_CHOICE:
            return ALREADY_HANDLED
        if number is None:
            return None if self._set_choice(job.id, []) else ALREADY_HANDLED
        if batch is not None and batch != job.image_batch:
            return "These pictures were replaced; pick one of the newest."
        if not 1 <= number <= len(job.image_candidates):
            return ALREADY_HANDLED
        candidate = job.image_candidates[number - 1]
        others = [c for c in job.picture_choice if (c.get("batch"), c.get("n")) != (job.image_batch, number)]
        if len(others) < len(job.picture_choice):
            return None if self._set_choice(job.id, others) else ALREADY_HANDLED
        if len(others) >= MAX_PICTURES:
            return TOO_MANY_PICTURES
        try:
            data = (self.media_dir(job.id) / candidate["file"]).read_bytes()
            picture = await asyncio.to_thread(
                compress, data, self.settings.image_max_side, self.settings.image_keep_max_kb
            )
        except Exception as exc:
            log.warning("job %s: picture %s unusable: %s", job.id, number, describe(exc))
            return f"Picture {number} can't be used. Pick another one."
        name = media_name("pic", job.entry.terms[0].lookup, job.id, "jpg")
        self._save(job.id, name, picture)
        if not self._set_choice(job.id, [*others, {"batch": job.image_batch, "n": number, "file": name}]):
            (self.media_dir(job.id) / name).unlink(missing_ok=True)
            return ALREADY_HANDLED
        log.info(
            "job %s: picture %s from %s selected, %d → %d bytes",
            job.id, number, candidate["source"], len(data), len(picture),
        )
        return None

    async def select_own(self, job: Job, data: bytes, *, is_gif: bool = False) -> bool:
        """Add a file the user sent to the selected pictures (PLAN.md §15.1, §27). The
        caller checks that there is room for it.

        Raises MediaError if the file cannot be used: the selection stays as it was.
        Returns False if the job left AWAITING_CHOICE meanwhile (a /cancel).
        """
        picture, ext = await media.prepare(
            data, self.settings.image_max_side, self.settings.image_keep_max_kb, is_gif=is_gif
        )
        current = self.store.get(job.id)
        if current is None or current.state is not State.AWAITING_CHOICE:
            return False
        name = media_name("pic", job.entry.terms[0].lookup, job.id, ext)
        self._save(job.id, name, picture)
        log.info("job %s: the user's own picture, %d → %d bytes (%s)", job.id, len(data), len(picture), ext)
        return self._set_choice(job.id, [*current.picture_choice, {"own": True, "file": name}])

    def drop_picture(self, job: Job, token: str) -> bool:
        """Untick a picture that has no button of its own: the user's, or one from an
        earlier batch. False if it is not selected any more."""
        rest = [c for c in job.picture_choice if picture_token(c) != token]
        return len(rest) < len(job.picture_choice) and self._set_choice(job.id, rest)

    def _set_choice(self, job_id: int, choice: list[dict]) -> bool:
        """Save the selection while the job waits for Add; files no longer in it are deleted,
        except the previews of the card's own pictures, which can be ticked again."""
        before = self.store.get(job_id)
        if before is None or not self.store.transition(
            job_id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, picture_choice=choice
        ):
            return False
        kept = {c["file"] for c in choice}
        for old in before.picture_choice:
            if old["file"] not in kept and "card" not in old:
                (self.media_dir(job_id) / old["file"]).unlink(missing_ok=True)
        return True

    # --- more translations (PLAN.md §24) ---

    async def more_translations(self, job: Job) -> tuple[Job | None, str | None]:
        """Translate the word once per meaning, with the meaning as DeepL's context, and
        offer the different answers next to the translation it has, which stays ticked.

        Returns (the updated job, a problem to tell). The job is None if nothing was saved:
        it left AWAITING_CHOICE, or it all failed and can be tried again.
        """
        terms = job.entry.terms
        try:
            found = await asyncio.gather(*(
                dictionary.senses_of(self.http, t.lookup, job.deck.language, article_pos(t, job.deck.language))
                for t in terms
            ))
        except dictionary.DictionaryError as exc:
            return None, f"Could not look the meanings up: {exc}."
        each = max(1, MEANINGS_ASKED // len(terms))
        asked = [(t, sense) for t, senses in zip(terms, found, strict=True) for sense in senses[:each]]
        limit = asyncio.Semaphore(DEEPL_AT_ONCE)
        target = job.deck.translate_to

        async def ask(term, sense: dict) -> str:
            async with limit:
                texts = await self.translator.translate(
                    [term.original], job.deck.lang.deepl_source, target, context=sense["text"]
                )
            return clean_translations(texts, target)

        answers = await asyncio.gather(*(ask(*a) for a in asked), return_exceptions=True)
        errors = [a for a in answers if isinstance(a, BaseException)]
        for exc in errors:
            if not isinstance(exc, TranslationError):
                raise exc
        before = job.translations or {  # not empty only for a card being updated (§28)
            "options": [{"text": job.translation, "source": job.translation_source, "pos": "", "meaning": ""}],
            "ticked": [0],
        }
        options = list(before["options"])
        seen = {part.strip().casefold() for o in options for part in (o["text"], *o["text"].split(","))}
        for (_, sense), text in zip(asked, answers, strict=True):
            if isinstance(text, str) and text and text.casefold() not in seen:
                seen.add(text.casefold())
                options.append({"text": text, "source": "DeepL", "pos": sense["pos"], "meaning": sense["text"]})
        log.info(
            "job %s: %d meaning(s), %d failed -> %r", job.id, len(asked), len(errors), [o["text"] for o in options]
        )
        nothing_new = len(options) == len(before["options"])
        if errors and nothing_new:
            return None, str(errors[0])
        problem = f"Some meanings could not be translated: {errors[0]}" if errors else None
        if nothing_new:
            problem = f"No other translations found for “{job.word}”."
        state = {"options": options[:MAX_TRANSLATIONS], "ticked": before["ticked"]}
        if not self.store.transition(job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, translations=state):
            return None, None
        return self.store.get(job.id), problem

    def tick_translation(self, job: Job, index: int) -> Job | None:
        """Tick or untick an option; the note gets the ticked ones. None if the tap does
        not apply, which includes unticking the last one, unless it is for a card that has
        no translation."""
        options = job.translations.get("options", [])
        if not 0 <= index < len(options):
            return None
        ticked = sorted(set(job.translations["ticked"]) ^ {index})
        if not ticked and (not job.card or job.card["translation"]):
            return None
        chosen = [options[i] for i in ticked]
        if not self.store.transition(
            job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE,
            translations={**job.translations, "ticked": ticked},
            translation=", ".join(o["text"] for o in chosen) or None,
            translation_source=" + ".join(dict.fromkeys(o["source"] for o in chosen)) or None,
        ):
            return None
        return self.store.get(job.id)

    # --- another word: AWAITING_CHOICE → RECEIVED (PLAN.md §23) ---

    def edit_word(self, job: Job, text: str) -> Job | None:
        """Replace the job's line with ``text``: a translation or comment it does not give
        is gone (PLAN.md §26). Everything fetched is dropped, and the job is fetched again
        in the same place in its queue.

        The ids of the messages on screen stay in the job, to delete them. Returns None if
        it had left AWAITING_CHOICE. Raises ParseError.
        """
        entry = parse_entry(text, job.deck.language)
        raw = entry_text(entry.word, entry.translation, entry.comment)
        if not self.store.transition(
            job.id, State.AWAITING_CHOICE, State.RECEIVED,
            raw_text=raw, word=entry.word, terms=[[t.original, t.lookup] for t in entry.terms],
            quote_position=None,  # the user's message does not contain the new text
            translation=None, translation_source=None, translations={}, allow_duplicate=False,
            audio=[], audio_files=[], meanings={}, base_form=None, warnings=[],
            image_candidates=[], image_query=None, image_paging={}, seen_urls=[], image_batch=0,
            picture_choice=[], chosen_image=None, card={},
        ):
            return None
        self.remove_media(job.id)
        log.info("job %s: %r edited to %r", job.id, job.word, entry.word)
        return self.store.get(job.id)

    async def edit_details(self, job: Job, entry: Entry) -> tuple[Job | None, str | None]:
        """The same word with another translation or comment (PLAN.md §26). The job stays in
        AWAITING_CHOICE with its audio, meanings and selected picture.

        Returns (the updated job, the words to search new pictures for, if they changed). The
        job is None if it had left AWAITING_CHOICE. Raises TranslationError, changing nothing.
        """
        translation, source = entry.translation, "you"
        # A card with only pictures does not get a translation nobody asked for (§28).
        without = job.card and not entry.translation and not job.translation
        if job.deck.has("translation") and not without:
            translation, source = await translate_entry(entry, self.translator, job.deck)
        # Read again: a picture search or a tick may have finished during the translation.
        current = self.store.get(job.id)
        fields = {}
        if translation != current.translation:
            fields = {"translation": translation, "translation_source": source, "translations": {}}
        old = comment_warnings(current)
        raw = entry_text(entry.word, entry.translation, entry.comment)
        if not self.store.transition(
            job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, raw_text=raw, quote_position=None, **fields
        ):
            return None, None
        updated = self.store.get(job.id)
        warnings = comment_warnings(updated) + [w for w in current.warnings if w not in old]
        query = None
        if fields and job.deck.has("picture") and job.deck.language != "en":  # English searches the word
            query, problems = await self._picture_query(updated, translation)
            warnings += [w for w in problems if w not in warnings]
            if query == current.image_query:
                query = None
        log.info("job %s: %r: translation or comment edited", job.id, job.word)
        if not self.store.transition(job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, warnings=warnings):
            return None, None
        return self.store.get(job.id), query

    # --- AWAITING_CHOICE → READY ---

    def approve(self, job: Job) -> bool:
        """✅ Add: the selected pictures (if any) and the ticked audio go into the note.

        Returns False if the job had already left AWAITING_CHOICE (a second tap).
        """
        current = self.store.get(job.id)
        if current is None:
            return False
        chosen = " ".join(c["file"] for c in current.picture_choice if "card" not in c) or None
        return self.store.transition(job.id, State.AWAITING_CHOICE, State.READY, chosen_image=chosen)

    async def choose(self, job: Job, number: int | None, batch: int | None = None) -> bool:
        """Select picture ``number`` (None = no picture), then approve: a tap and Add."""
        if await self.select_picture(job, number, batch) is not None:
            return False
        return self.approve(job)

    async def choose_own(self, job: Job, data: bytes) -> bool:
        """Select the user's own file, then approve."""
        return await self.select_own(job, data) and self.approve(job)

    def approve_without_asking(self, job: Job) -> bool:
        """ENRICHED → READY for a word with nothing to approve (PLAN.md §17.3)."""
        if not nothing_to_approve(job):
            return False
        done = self.store.transition(job.id, State.ENRICHED, State.READY, chosen_image=None)
        if done:
            log.info("job %s: nothing to approve; adding without asking", job.id)
        return done

    # --- duplicates ---

    async def find_duplicates(self, job: Job, anki: AnkiClient | None = None) -> list[Match]:
        """Notes in the deck whose word field contains one of the job's lookup forms.

        Raises AnkiUnavailable if Anki is closed.
        """
        if anki is None:
            async with AnkiClient(self.settings.anki_connect_url) as own:
                return await self.find_duplicates(job, own)
        ids: set[int] = set()
        for term in job.entry.terms:
            ids.update(await anki.find_notes(duplicate_query(job.deck, term.lookup)))
        if not ids:
            return []
        infos = await anki.notes_info(sorted(ids)[:MAX_DUPLICATES_READ])

        def first(info: dict, names: list[str]) -> str:
            # Some cards have the recording next to the word.
            texts = (cards.text_of(info["fields"].get(name, {}).get("value", "")) for name in names)
            return next((t for t in texts if t), "")

        matches = [
            Match(
                word=first(i, job.deck.word_fields),
                translation=first(i, job.deck.fields_with("translation")),
                note_id=i.get("noteId") if i.get("modelName") == job.deck.note_type else None,
            )
            for i in infos
        ]
        wanted = {t.lookup.casefold() for t in job.entry.terms}

        def exact(match: Match) -> bool:
            return any(
                lookup_form(w.strip(), job.deck.language).casefold() in wanted for w in match.word.split(",")
            )

        # The word itself before the phrases that contain it.
        return sorted(matches, key=lambda m: not exact(m))[:MAX_DUPLICATES_SHOWN]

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

    # --- updating a card (PLAN.md §28): CONFIRM_DUPLICATE(_READY) → ENRICHED ---

    async def load_card(self, job: Job, note_id: int) -> Job | None:
        """Turn the job into an update of a card in Anki, with everything as the card has it.

        ``job.card`` then holds the note's fields as they are now, its translation, and its
        pictures and recordings, with previews in the job's media folder. The job goes back
        to ENRICHED, so its choice message comes when it is its turn. None if the job had
        moved on. Raises AnkiUnavailable or AnkiError, changing nothing.
        """
        warnings: list[str] = []
        async with AnkiClient(self.settings.anki_connect_url) as anki:
            fields = await read_note(anki, note_id)
            pictures = []
            for found in cards.pictures(fields, job.deck):
                data = await read_media(anki, found["src"])
                picture = await self._card_picture(job, found, data) if data else None
                if picture is None:
                    warnings.append(f"One picture on the card stays as it is: I could not open “{found['src'] or 'a web picture'}”")
                else:
                    pictures.append(picture)
            sounds = []
            for found in cards.sounds(fields, job.deck):
                data = await read_media(anki, found["src"])
                if data is None:
                    warnings.append(f"One recording on the card stays as it is: “{found['src']}” is missing in Anki")
                    continue
                name = f"card_{secrets.token_hex(4)}.{found['src'].rsplit('.', 1)[-1].lower()}"
                self._save(job.id, name, data)
                sounds.append({**found, "file": name, "keep": True})

        text = cards.translation(fields, job.deck)
        again = bool(job.card)  # the card changed in Anki after the choice was made
        options = [{"text": text, "source": "card", "pos": "", "meaning": ""}] if text else []
        ticked = [0] if text else []
        if cards.translation_field(job.deck) and job.translation and job.translation.casefold() != (text or "").casefold():
            options.append({"text": job.translation, "source": job.translation_source, "pos": "", "meaning": ""})
            if again and job.translation != job.card["translation"]:
                ticked = [len(options) - 1]
        chosen = options[ticked[0]] if ticked else {"text": None, "source": None}
        # Only the first batch is shown again, so a tick on a later one goes.
        terms = [{**t, "batches": t["batches"][:1]} for t in job.audio]
        terms = [t if again and au.ticked_track(t) else au.no_audio(t) for t in terms]
        if again and len(sounds) == len(terms) == 1 and au.ticked_track(terms[0]):
            sounds[0]["keep"] = False
        choice = [{"card": n, "file": p["file"]} for n, p in enumerate(pictures)]
        choice += [c for c in job.picture_choice if "card" not in c]
        old = [w for w in job.warnings if "on the card stays as it is" not in w]
        if not self.store.transition(
            job.id, [State.CONFIRM_DUPLICATE, State.CONFIRM_DUPLICATE_READY], State.ENRICHED,
            card={"note_id": note_id, "fields": fields, "translation": text, "pictures": pictures, "sounds": sounds},
            allow_duplicate=True, translation=chosen["text"], translation_source=chosen["source"],
            translations={"options": options, "ticked": ticked, "more": True} if options else {},
            picture_choice=choice, chosen_image=None, audio=terms, audio_files=audio_files_of(terms),
            meanings={}, base_form=None, warnings=warnings + old,
        ):
            return None
        log.info(
            "job %s: updating note %s: %d picture(s), %d to shrink, %d recording(s)",
            job.id, note_id, len(pictures), sum("small" in p for p in pictures), len(sounds),
        )
        return self.store.get(job.id)

    async def _card_picture(self, job: Job, found: dict, data: bytes) -> dict | None:
        """A still preview for Telegram and, for a big file, the smaller copy the card will
        get. None if it cannot be opened."""
        side, keep = self.settings.image_max_side, self.settings.image_keep_max_kb
        try:
            preview = await asyncio.to_thread(compress, data, side, keep)
        except Exception as exc:
            log.warning("job %s: card picture %r unusable: %s", job.id, found["src"], describe(exc))
            return None
        picture = {**found, "file": f"card_{secrets.token_hex(4)}.jpg"}
        self._save(job.id, picture["file"], preview)
        small = await media.shrink(data, side, keep)
        if small is not None:
            picture["small"] = media_name("pic", job.entry.terms[0].lookup, job.id, small[1])
            picture["kb"], picture["small_kb"] = (max(1, round(len(d) / 1024)) for d in (data, small[0]))
            self._save(job.id, picture["small"], small[0])
        return picture

    def toggle_card_picture(self, job: Job, number: int) -> str | None:
        """Tick or untick a picture the card has. Returns None when done, else why not."""
        if not 0 <= number < len(job.card.get("pictures", [])):
            return ALREADY_HANDLED
        others = [c for c in job.picture_choice if c.get("card") != number]
        if len(others) == len(job.picture_choice):
            if len(others) >= MAX_PICTURES:
                return TOO_MANY_PICTURES
            others.append({"card": number, "file": job.card["pictures"][number]["file"]})
        return None if self._set_choice(job.id, others) else ALREADY_HANDLED

    def toggle_card_sound(self, job: Job, number: int) -> str | None:
        """Keep or remove a recording the card has. Returns None when done, else why not."""
        sounds = job.card.get("sounds", [])
        if not 0 <= number < len(sounds):
            return ALREADY_HANDLED
        keep = not sounds[number]["keep"]
        fields = {"card": with_sound(job.card, number, keep)}
        if keep and one_recording(job):  # one or the other
            terms = [au.no_audio(job.audio[0])]
            fields |= {"audio": terms, "audio_files": audio_files_of(terms)}
        done = self.store.transition(job.id, State.AWAITING_CHOICE, State.AWAITING_CHOICE, **fields)
        return None if done else ALREADY_HANDLED

    async def _update_card(self, job: Job, anki: AnkiClient) -> None:
        """Write what changed. Raises CardChanged if the card is not as it was when loaded."""
        card, folder = job.card, self.media_dir(job.id)

        async def store(name: str) -> str:
            return await anki.store_media_file(name, (folder / name).read_bytes())

        kept = {c["card"] for c in job.picture_choice if "card" in c}
        images: dict[tuple[str, int], str | None] = {}
        for n, picture in enumerate(card["pictures"]):
            if n not in kept:
                images[picture["field"], picture["index"]] = None
            elif "small" in picture:
                images[picture["field"], picture["index"]] = await store(picture["small"])
        changed = cards.rewrite(
            card["fields"], job.deck,
            image_changes=images,
            sound_changes={(s["field"], s["index"]): None for s in card["sounds"] if not s["keep"]},
            new_images=[await store(name) for name in (job.chosen_image or "").split()],
            new_sounds=[await store(name) for name in job.audio_files],
            new_translation=job.translation if job.translation != card["translation"] else None,
            comment=job.entry.comment,
        )
        now = await read_note(anki, card["note_id"])
        if not same_fields(now, changed):  # else an earlier try got through, or nothing changes
            if not same_fields(now, {name: card["fields"][name] for name in changed}):
                raise CardChanged
            # Saved first: with ``fields`` it is what ↩️ Undo needs.
            self.store.update(job.id, card={**card, "written": changed})
            await write_note(anki, card["note_id"], changed)
        self.store.update(job.id, card={**card, "written": changed})

    async def undo_update(self, job_id: int) -> str | None:
        """↩️ Undo: put the fields back as they were. Returns None when done, else why not."""
        async with self._add_lock:
            job = self.store.get(job_id)
            if job is None or not job.card.get("written"):
                return ALREADY_HANDLED
            written = job.card["written"]
            before = {name: job.card["fields"][name] for name in written}
            try:
                async with AnkiClient(self.settings.anki_connect_url) as anki:
                    now = await read_note(anki, job.card["note_id"])
                    if not same_fields(now, written) and not same_fields(now, before):
                        return "The card was changed in Anki since, so I left it alone."
                    await write_note(anki, job.card["note_id"], before)
            except AnkiUnavailable:
                return "Open Anki first, then tap Undo again."
            except AnkiError as exc:
                return f"Not undone: {exc}"
            self.store.update(job_id, card={**job.card, "written": {}})
        log.info("job %s: update of note %s undone", job_id, job.card["note_id"])
        return None

    # --- READY → ADDED ---

    async def try_add(self, job_id: int) -> Job | None:
        """Add a READY job to Anki. Returns the ADDED job, or None if it was not READY.

        Raises AnkiUnavailable (the job stays READY), DuplicateFound (the job now
        waits in CONFIRM_DUPLICATE_READY), CardChanged (the same, for a card to update) or AnkiError (the job is FAILED; AddFailed
        for a problem outside Anki, such as a missing media file).
        """
        async with self._add_lock:
            job = self.store.get(job_id)
            if job is None or job.state is not State.READY:
                return None
            tag = job_tag(job)
            try:
                async with AnkiClient(self.settings.anki_connect_url) as anki:
                    if job.card:
                        await self._update_card(job, anki)
                        return self._finish(job, job.card["note_id"])
                    # An earlier add may have reached Anki even though its reply timed
                    # out (Anki busy); the job's tag finds that note.
                    earlier = await anki.find_notes(f"tag:{search_text(tag)}")
                    if earlier:
                        note_id = earlier[0]
                        log.info("job %s: note %s was already added; its reply was lost", job.id, note_id)
                    else:
                        # Anki ignores a field it does not know, so a renamed one would
                        # lose its content without an error.
                        problems = await check_deck(anki, job.deck)
                        if problems:
                            raise AnkiError(f"{'; '.join(problems)}. Check the deck with /setup, then send the word again")
                        # Checked again here: the check at intake is skipped while Anki is
                        # closed, and a note with the same word may have been added since.
                        if not job.allow_duplicate:
                            matches = await self.find_duplicates(job, anki)
                            if matches:
                                raise DuplicateFound(matches)
                        note_id = await self._add_note(job, anki, tag)
                    await self._drop_tag(anki, note_id, tag)
            except AnkiUnavailable:
                raise
            except (DuplicateFound, CardChanged):
                self._ask_duplicate_after_choice(job.id)
                raise
            except AnkiError as exc:
                if "duplicate" in str(exc).lower() and not job.allow_duplicate:
                    # Anki's own check (same Word in the deck) caught what ours missed.
                    self._ask_duplicate_after_choice(job.id)
                    raise DuplicateFound([]) from exc
                self.store.update(job.id, state=State.FAILED, error=str(exc))
                raise
            except Exception as exc:
                error = describe(exc)
                log.warning("job %s: could not add: %s", job.id, error)
                self.store.update(job.id, state=State.FAILED, error=error)
                raise AddFailed(error) from exc
            return self._finish(job, note_id)

    def _finish(self, job: Job, note_id: int) -> Job:
        """The note is in Anki: ADDED, the speaker points, and the job's files go."""
        changes = speaker_changes(job)
        self.store.mark_added(job.id, job.deck.language, changes, au.SCORE_CAP)
        job = self.store.get(job.id)
        log.info("job %s: %s note %s for %r", job.id, "updated" if job.card else "added", note_id, job.word)
        if changes:
            log.info("job %s: speaker points %s", job.id, ", ".join(f"{u} {d:+d}" for u, d in changes))
        self.remove_media(job.id)
        return job

    def _ask_duplicate_after_choice(self, job_id: int) -> None:
        self.store.transition(job_id, State.READY, State.CONFIRM_DUPLICATE_READY)
        log.info("job %s: found in Anki just before the add; asking", job_id)

    @staticmethod
    async def _drop_tag(anki: AnkiClient, note_id: int, tag: str) -> None:
        """The job tag is only needed until the add is confirmed. Best effort."""
        try:
            await anki.invoke("removeTags", notes=[note_id], tags=tag)
        except AnkiError as exc:
            log.info("could not remove tag %s from note %s: %s", tag, note_id, exc)

    async def _add_note(self, job: Job, anki: AnkiClient, tag: str) -> int:
        folder = self.media_dir(job.id)
        sound_files = [
            await anki.store_media_file(name, (folder / name).read_bytes())
            for name in job.audio_files
        ]
        picture_files = [
            await anki.store_media_file(name, (folder / name).read_bytes())
            for name in (job.chosen_image or "").split()
        ]
        return await anki.add_note(
            job.deck.deck,
            job.deck.note_type,
            note_fields(job, picture_files, sound_files),
            allow_duplicate=job.allow_duplicate,
            tags=["telegram-bot", tag],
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

    def remove_media_if_done(self, job_id: int) -> None:
        """For files written after the job ended, e.g. by a /cancel."""
        job = self.store.get(job_id)
        if job is None or job.state not in UNFINISHED:
            self.remove_media(job_id)

    def remove_media(self, job_id: int) -> None:
        shutil.rmtree(self.media_dir(job_id), ignore_errors=True)


def article_pos(term, language: str) -> tuple[str, ...]:
    """The parts of speech that the article typed before a term allows; () = any."""
    if term.lookup == term.original:
        return ()
    article = term.original.split()[0].lower()
    if language == "en" and article == "to":
        return ("verb",)
    return () if article == "lo" else ("noun", "proper noun")  # "lo bueno" is an adjective


def describe(exc: BaseException) -> str:
    """An unexpected error in one line for the user and the log."""
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _age(stamp: str) -> timedelta:
    try:
        return datetime.now(UTC) - datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return timedelta.max


def audio_files_of(terms: list[dict]) -> list[str]:
    """The ticked file of each term, in term order, without repeats."""
    files: list[str] = []
    for term in terms:
        name = au.ticked_file(term)
        if name and name not in files:
            files.append(name)
    return files


def speaker_changes(job: Job) -> list[tuple[str, int]]:
    """(username, ±1) for every term of the job (PLAN.md §14.3)."""
    return [(user, delta) for term in job.audio for user, delta in au.points(term).items()]


def comment_warnings(job: Job) -> list[str]:
    """A comment for a deck with no field for it is left out, and the user is told (§19.3)."""
    if job.entry.comment and not job.deck.has("comment"):
        return [f"This deck has no comment field: “{job.entry.comment}” is left out"]
    return []


def nothing_to_approve(job: Job) -> bool:
    """True when the user would only be tapping Add (PLAN.md §17.3): no picture,
    audio or meaning to choose, no translation from DeepL to check, and no warning to read."""
    deck = job.deck
    if job.card:
        return False
    if deck.has("picture") or deck.has("audio") or deck.needs_dictionary:
        return False
    if deck.has("translation") and job.translation_source != "you":
        return False
    return not job.warnings


def pictures_exhausted(job: Job) -> bool:
    """No provider has more for the job's search (also true for jobs from before paging)."""
    return not job.image_query or all(s["done"] for s in job.image_paging.values())


def picture_warnings(problems: list[str]) -> list[str]:
    return [f"Pictures: {p}" for p in problems]


def note_fields(job: Job, picture_files: list[str] | None, sound_files: list[str] | None = None) -> dict[str, str]:
    """The note's fields by the deck's roles; a field without a role is never written.

    Anki fields are HTML, so the text is escaped. ``picture_files`` and ``sound_files``
    are the names Anki stored the media under. One [sound:] per term; Anki plays them
    one after another. Pictures sit side by side if they fit, else below each other. Definitions and synonyms start on their own line in a field
    they share.
    """
    sounds = job.audio_files if sound_files is None else sound_files
    values = {
        "word": html.escape(job.word, quote=False),
        "translation": html.escape(job.translation or "", quote=False),
        "audio": " ".join(f"[sound:{f}]" for f in sounds),
        "picture": " ".join(f'<img src="{html.escape(f)}">' for f in picture_files or []),
        "comment": html.escape(job.entry.comment or "", quote=False),
        "definition": html_lines(dictionary.definition_lines(job.meanings)),
        "synonyms": html_lines(dictionary.synonym_lines(job.meanings)),
    }

    def join(roles: list[str]) -> str:
        text = ""
        for role in roles:
            if values[role]:
                gap = "<br>" if role in ENGLISH_ROLES else " "
                text += (gap if text else "") + values[role]
        return text

    return {
        name: join(roles)
        for name, roles in job.deck.fields.items()
        if roles
    }


def html_lines(lines: list[str]) -> str:
    return "<br>".join(html.escape(line, quote=False) for line in lines)


def word_and_translation(job: Job) -> str:
    """gato → cat (the translation only if the note has a field for it)."""
    if job.translation and job.deck.has("translation"):
        return f"{job.word} → {job.translation}"
    return job.word


def format_summary(job: Job) -> str:
    """The line a word leaves behind once added (PLAN.md §18.3) or updated (§28)."""
    if job.card:
        written = job.card.get("written")
        what = f"changed {', '.join(written)}" if written else "nothing to change"
        return f"✅ Updated: {card_word(job)} · {what}"
    text = f"✅ Added: {word_and_translation(job)}"
    if job.entry.comment and job.deck.has("comment"):
        text += f" · 💬 {job.entry.comment}"
    missing = missing_audio(job)
    if missing:
        text += f"\n⚠️ No recording for {', '.join(missing)}"
    return text


def format_waiting(job: Job) -> str:
    """The line for a word approved while Anki is closed; edited once it is added."""
    return f"⏳ {word_and_translation(job)}: waiting for Anki"


def card_word(job: Job) -> str:
    """The word as the card being updated has it, without a recording next to it."""
    fields = job.card["fields"]
    words = (cards.text_of(fields.get(name, "")) for name in job.deck.word_fields)
    return next((w for w in words if w), job.word)


def missing_audio(job: Job) -> list[str]:
    """Terms that should have had a recording but have none. Choosing 🚫 No audio is not
    a gap, so those are left out."""
    if not job.deck.has("audio"):
        return []
    if not job.audio:  # Forvo not set up, or a job from before m12
        return [] if job.audio_files else [original for original, _ in job.terms]
    return [
        job.terms[i][0] for i, term in enumerate(job.audio)
        if not term["no_audio"] and au.ticked_file(term) is None
    ]
