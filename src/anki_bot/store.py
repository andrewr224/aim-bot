"""SQLite job store (PLAN.md §5).

Every call is a single short statement on a local file, so the store is used
directly from the event loop without a thread. Autocommit mode: each write is
durable as soon as the call returns.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from .decks import DeckConfig
from .parser import Entry, parse_entry, parse_message


class State(StrEnum):
    AWAITING_DECK = "AWAITING_DECK"  # sent in the Inbox; asked which deck it is for (§16.5)
    RECEIVED = "RECEIVED"  # parsed, nothing fetched yet
    ENRICHED = "ENRICHED"  # translated, pictures on disk, picker not sent yet
    CONFIRM_DUPLICATE = "CONFIRM_DUPLICATE"  # already in Anki; asked before the picker
    AWAITING_CHOICE = "AWAITING_CHOICE"  # choice message sent, waiting for a tap
    READY = "READY"  # choice made, waiting for Anki
    CONFIRM_DUPLICATE_READY = "CONFIRM_DUPLICATE_READY"  # choice made, then found in Anki; asked
    ADDED = "ADDED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


UNFINISHED = (
    State.AWAITING_DECK,
    State.RECEIVED,
    State.ENRICHED,
    State.CONFIRM_DUPLICATE,
    State.AWAITING_CHOICE,
    State.READY,
    State.CONFIRM_DUPLICATE_READY,
)

# Job attributes stored as JSON text in a column named <attribute>_json.
JSON_FIELDS = (
    "terms", "audio_files", "image_candidates", "warnings", "image_paging", "seen_urls", "audio",
    "picture_choice", "message_ids", "meanings", "translations", "card",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id               INTEGER NOT NULL,
    message_id            INTEGER NOT NULL,
    raw_text              TEXT NOT NULL,
    word                  TEXT NOT NULL,
    translation           TEXT,
    translation_source    TEXT,
    terms_json            TEXT NOT NULL DEFAULT '[]',
    audio_files_json      TEXT NOT NULL DEFAULT '[]',
    image_candidates_json TEXT NOT NULL DEFAULT '[]',
    chosen_image          TEXT,
    image_query           TEXT,
    image_paging_json     TEXT NOT NULL DEFAULT '{}',
    seen_urls_json        TEXT NOT NULL DEFAULT '[]',
    image_batch           INTEGER NOT NULL DEFAULT 0,
    picker_message_id     INTEGER,
    query_prompt_message_id INTEGER,
    audio_json            TEXT NOT NULL DEFAULT '[]',
    deck_id               INTEGER,
    deck_json             TEXT,
    thread_id             INTEGER,
    allow_duplicate       INTEGER NOT NULL DEFAULT 0,
    warnings_json         TEXT NOT NULL DEFAULT '[]',
    picture_choice_json   TEXT NOT NULL DEFAULT '{}',
    message_ids_json      TEXT NOT NULL DEFAULT '[]',
    status_message_id     INTEGER,
    line_number           INTEGER,
    quote_position        INTEGER,
    meanings_json         TEXT NOT NULL DEFAULT '{}',
    base_form             TEXT,
    translations_json     TEXT NOT NULL DEFAULT '{}',
    card_json             TEXT NOT NULL DEFAULT '{}',
    state                 TEXT NOT NULL,
    error                 TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decks (  -- PLAN.md §16.2
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    deck        TEXT NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    thread_id   INTEGER,  -- the deck's topic in the bot chat; NULL = none
    summary_message_id INTEGER,  -- the pinned settings in that topic
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS forvo_usage (
    day      TEXT PRIMARY KEY,  -- Forvo's day, which starts at 22:00 UTC
    requests INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS speakers (  -- PLAN.md §14.3
    id         INTEGER PRIMARY KEY AUTOINCREMENT,  -- for button data
    language   TEXT NOT NULL,
    username   TEXT NOT NULL,
    score      INTEGER NOT NULL DEFAULT 0,
    picks      INTEGER NOT NULL DEFAULT 0,
    passes     INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE (language, username)
);
CREATE TABLE IF NOT EXISTS prompts (  -- ForceReply prompts other than the picture search
    message_id INTEGER PRIMARY KEY,
    job_id     INTEGER NOT NULL,
    kind       TEXT NOT NULL,  -- "audio_word", "own_picture", "meaning_word" or "edit_word"
    term       INTEGER NOT NULL
);
"""

DECKS_VERSION = 5  # user_version once the first deck was made from the old settings

# Columns added after version 2, for databases created before them (PLAN.md §13).
ADDED_COLUMNS = {
    "image_query": "TEXT",
    "image_paging_json": "TEXT NOT NULL DEFAULT '{}'",
    "seen_urls_json": "TEXT NOT NULL DEFAULT '[]'",
    "image_batch": "INTEGER NOT NULL DEFAULT 0",
    "picker_message_id": "INTEGER",
    "query_prompt_message_id": "INTEGER",
    "audio_json": "TEXT NOT NULL DEFAULT '[]'",
    "deck_id": "INTEGER",
    "deck_json": "TEXT",
    "thread_id": "INTEGER",
    # PLAN.md §18
    "picture_choice_json": "TEXT NOT NULL DEFAULT '{}'",
    "message_ids_json": "TEXT NOT NULL DEFAULT '[]'",
    "status_message_id": "INTEGER",
    # PLAN.md §19.1
    "line_number": "INTEGER",
    "quote_position": "INTEGER",
    # PLAN.md §20
    "meanings_json": "TEXT NOT NULL DEFAULT '{}'",
    # PLAN.md §23
    "base_form": "TEXT",
    # PLAN.md §24
    "translations_json": "TEXT NOT NULL DEFAULT '{}'",
    # PLAN.md §28
    "card_json": "TEXT NOT NULL DEFAULT '{}'",
}


@dataclass(frozen=True)
class Deck:
    """A managed deck: its settings and its topic."""

    id: int
    config: DeckConfig
    thread_id: int | None
    summary_message_id: int | None = None  # the pinned settings in the topic


@dataclass
class Job:
    id: int
    chat_id: int
    message_id: int  # the user's message; replies go to it
    raw_text: str  # the word's line; in AWAITING_DECK perhaps a whole list
    word: str
    translation: str | None
    translation_source: str | None  # "you" or "DeepL"
    terms: list[list[str]]  # [[original, lookup], …]
    audio_files: list[str]
    image_candidates: list[dict[str, str]]  # [{"file", "source", "url"}, …]
    # File names in the job's media folder, separated by spaces (which they never contain),
    # in the card's order; None = no picture.
    chosen_image: str | None
    image_query: str | None  # what the current pictures were searched for
    image_paging: dict[str, dict]  # where each picture provider stopped, see images.py
    seen_urls: list[str]  # every picture URL shown for this job
    image_batch: int  # which batch of pictures the picker shows; in the button data
    picker_message_id: int | None  # the message with the picture buttons
    query_prompt_message_id: int | None  # the "What should I search for?" prompt
    # Per term, the recordings, batches shown and the tick (audio.py). Empty for
    # jobs from before m12, and when Forvo is not set up.
    audio: list[dict[str, Any]]
    deck_id: int | None
    deck: DeckConfig | None  # the deck's settings when the job was created; None = not chosen yet
    thread_id: int | None  # the topic the job runs in; None = the general chat
    allow_duplicate: bool
    warnings: list[str]  # shown in the choice message, e.g. a failed image provider
    # The selected pictures in the order they were ticked (PLAN.md §27): {"batch", "n", "file"}
    # for a candidate, {"own": True, "file"} for the user's own. The files are ready to add.
    # {"card": n, "file"} is the n-th picture already on the card being updated (§28).
    picture_choice: list[dict[str, Any]]
    message_ids: list[int]  # every message the bot sent for the job, deleted once it is done
    # "⏳ … waiting for Anki", edited once the note is added; in AWAITING_DECK, the question.
    status_message_id: int | None
    # For a word from a list (PLAN.md §19.1): its line, and where that line starts in the
    # message in UTF-16 units, to quote it. None for a message with one word.
    line_number: int | None
    quote_position: int | None
    # The meanings found for an English word, the ticks and the synonyms switch
    # (dictionary.py). {} = the deck has no field for them.
    meanings: dict[str, Any]
    base_form: str | None  # "llevar" if the word is only a form of it ("llevando")
    # 🌐 More translations: {"options": [{"text", "source", "pos", "meaning"}, …], "ticked": [0]},
    # the first being the translation from before. {} = not asked for. ``translation`` has the ticked ones.
    translations: dict[str, Any]
    # ✏️ Update card: the card this job changes, see Pipeline.load_card. {} = the job adds a note.
    card: dict[str, Any]
    state: State
    error: str | None
    created_at: str
    updated_at: str
    entry: Entry = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.state is State.AWAITING_DECK:  # perhaps a list: its first word stands for it
            self.entry = parse_message(self.raw_text, "es").lines[0].entry
            return
        self.entry = parse_entry(self.raw_text, self.deck.language if self.deck else "es")

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        values: dict[str, Any] = dict(row)
        for name in JSON_FIELDS:
            values[name] = json.loads(values.pop(f"{name}_json"))
        choice = values["picture_choice"]
        if isinstance(choice, dict):  # one picture, from before milestone 28; {} = none
            values["picture_choice"] = [choice] if choice else []
        deck_json = values.pop("deck_json")
        values["deck"] = DeckConfig.from_json(deck_json) if deck_json else None
        values["allow_duplicate"] = bool(values["allow_duplicate"])
        values["state"] = State(values["state"])
        return cls(**values)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def forvo_day(now: datetime | None = None) -> str:
    """Forvo's daily count resets at 22:00 UTC, so its day is the UTC date two hours ahead."""
    now = now or datetime.now(UTC)
    return (now.astimezone(UTC) + timedelta(hours=2)).date().isoformat()


def _columns(fields: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for name, value in fields.items():
        if name in JSON_FIELDS:
            out[f"{name}_json"] = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, DeckConfig):
            out["deck_json"] = value.to_json()
        elif isinstance(value, State):
            out[name] = value.value
        else:
            out[name] = value
    return out


class JobStore:
    def __init__(self, path: Path | str):
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._migrate()
        self._db.executescript(SCHEMA)

    def _migrate(self) -> None:
        exists = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone()
        if not exists:
            return
        have = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
        for name, kind in ADDED_COLUMNS.items():
            if name not in have:
                self._db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        deck_columns = {row[1] for row in self._db.execute("PRAGMA table_info(decks)")}
        if deck_columns and "summary_message_id" not in deck_columns:
            self._db.execute("ALTER TABLE decks ADD COLUMN summary_message_id INTEGER")

    def close(self) -> None:
        self._db.close()

    # --- decks (PLAN.md §16.2) ---

    def seed_deck(self, config: DeckConfig | None) -> None:
        """Once per database: manage the deck from the old settings (if any), without a
        topic, and give it the jobs from before there were decks."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= DECKS_VERSION:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            if config is not None:
                deck_id = self.add_deck(config, None)
                self._db.execute(
                    "UPDATE jobs SET deck_id = ?, deck_json = ? WHERE deck_json IS NULL",
                    (deck_id, config.to_json()),
                )
            self._db.execute(f"PRAGMA user_version = {DECKS_VERSION}")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def decks(self) -> list[Deck]:
        rows = self._db.execute("SELECT * FROM decks ORDER BY id").fetchall()
        return [self._deck(r) for r in rows]

    @staticmethod
    def _deck(row: sqlite3.Row) -> Deck:
        return Deck(
            row["id"], DeckConfig.from_json(row["config_json"]), row["thread_id"], row["summary_message_id"]
        )

    def deck(self, deck_id: int) -> Deck | None:
        row = self._db.execute("SELECT * FROM decks WHERE id = ?", (deck_id,)).fetchone()
        return self._deck(row) if row else None

    def deck_by_thread(self, thread_id: int | None) -> Deck | None:
        """The deck whose topic this is. None for the Inbox and outside topics."""
        row = self._db.execute("SELECT * FROM decks WHERE thread_id = ?", (thread_id,)).fetchone()
        return self._deck(row) if row else None

    def add_deck(self, config: DeckConfig, thread_id: int | None) -> int:
        return self._db.execute(
            "INSERT INTO decks (deck, config_json, thread_id, updated_at) VALUES (?, ?, ?, ?)",
            (config.deck, config.to_json(), thread_id, _now()),
        ).lastrowid

    def update_deck(self, deck_id: int, config: DeckConfig, thread_id: int | None) -> None:
        """New settings. Jobs already created keep their own copy of the old ones."""
        self._db.execute(
            "UPDATE decks SET config_json = ?, thread_id = ?, updated_at = ? WHERE id = ?",
            (config.to_json(), thread_id, _now(), deck_id),
        )

    def set_deck_summary(self, deck_id: int, message_id: int) -> None:
        self._db.execute("UPDATE decks SET summary_message_id = ? WHERE id = ?", (message_id, deck_id))

    def remove_deck(self, deck_id: int) -> None:
        self._db.execute("DELETE FROM decks WHERE id = ?", (deck_id,))

    def move_jobs(self, deck_id: int, from_thread: int | None, to_thread: int | None) -> None:
        self._db.execute(
            "UPDATE jobs SET thread_id = ? WHERE deck_id = ? AND thread_id IS ?",
            (to_thread, deck_id, from_thread),
        )

    # --- single values ---

    def get_value(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_value(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))

    # --- jobs ---

    def create(
        self, chat_id: int, message_id: int, raw_text: str, entry: Entry, deck: Deck, thread_id: int | None = None,
        *, line_number: int | None = None, quote_position: int | None = None,
    ) -> Job:
        """``thread_id`` is the topic the word was sent in; the bot answers there.
        ``raw_text`` is the word's own line, for a message with several."""
        return self._insert(
            chat_id=chat_id, message_id=message_id, thread_id=thread_id, state=State.RECEIVED,
            **self._word_fields(raw_text, entry, deck, line_number, quote_position),
        )

    def create_without_deck(
        self, chat_id: int, message_id: int, raw_text: str, word: str, thread_id: int | None,
        *, line_number: int | None = None, quote_position: int | None = None,
    ) -> Job:
        """A word sent in the Inbox, waiting for its deck (PLAN.md §16.5). ``raw_text`` may
        also be a whole list, for a bot with one deck; it must have a readable word, and
        ``word`` is what to call it."""
        return self._insert(
            chat_id=chat_id, message_id=message_id, thread_id=thread_id, state=State.AWAITING_DECK,
            raw_text=raw_text, word=word, line_number=line_number, quote_position=quote_position,
        )

    def give_deck(
        self, job_id: int, message_id: int, raw_text: str, entry: Entry, deck: Deck,
        *, line_number: int | None = None, quote_position: int | None = None,
    ) -> bool:
        """AWAITING_DECK → RECEIVED in the deck's topic, where ``message_id`` holds the
        word. False if the job was no longer waiting for a deck."""
        return self.transition(
            job_id, State.AWAITING_DECK, State.RECEIVED,
            message_id=message_id, thread_id=deck.thread_id, status_message_id=None,
            **self._word_fields(raw_text, entry, deck, line_number, quote_position),
        )

    @staticmethod
    def _word_fields(
        raw_text: str, entry: Entry, deck: Deck, line_number: int | None, quote_position: int | None
    ) -> dict[str, Any]:
        return {
            "raw_text": raw_text,
            "word": entry.word,
            "terms": [[t.original, t.lookup] for t in entry.terms],
            "deck_id": deck.id,
            "deck": deck.config,
            "line_number": line_number,
            "quote_position": quote_position,
        }

    def _insert(self, **fields: Any) -> Job:
        now = _now()
        cols = _columns({**fields, "created_at": now, "updated_at": now})
        cur = self._db.execute(
            f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            list(cols.values()),
        )
        return self.get(cur.lastrowid)

    def get(self, job_id: int) -> Job | None:
        row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.from_row(row) if row else None

    def list(self, states: Iterable[State]) -> list[Job]:
        states = [State(s).value for s in states]
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE state IN ({', '.join('?' * len(states))}) ORDER BY id",
            states,
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def topic_jobs(self, chat_id: int, thread_id: int | None, states: Iterable[State]) -> list[Job]:
        """The topic's jobs in these states, oldest first: the order of its queue (PLAN.md §17)."""
        states = [State(s).value for s in states]
        rows = self._db.execute(
            f"SELECT * FROM jobs WHERE chat_id = ? AND thread_id IS ? AND state IN ({', '.join('?' * len(states))})"
            " ORDER BY id",
            [chat_id, thread_id, *states],
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def count_waiting(self, chat_id: int, thread_id: int | None, *, besides: int | None = None) -> int:
        """Words in the topic's queue whose turn has not come yet (RECEIVED or ENRICHED)."""
        return self._db.execute(
            "SELECT COUNT(*) FROM jobs WHERE chat_id = ? AND thread_id IS ? AND state IN (?, ?) AND id IS NOT ?",
            (chat_id, thread_id, State.RECEIVED.value, State.ENRICHED.value, besides),
        ).fetchone()[0]

    def topics_with(self, states: Iterable[State]) -> list[tuple[int, int | None]]:
        """(chat_id, thread_id) of every topic that has a job in these states."""
        states = [State(s).value for s in states]
        rows = self._db.execute(
            f"SELECT chat_id, thread_id FROM jobs WHERE state IN ({', '.join('?' * len(states))})"
            " GROUP BY chat_id, thread_id ORDER BY MIN(id)",
            states,
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def add_messages(self, job_id: int, message_ids: Iterable[int]) -> None:
        """Remember messages sent for the job, to delete them once it is done (PLAN.md §18.3)."""
        job = self.get(job_id)
        if job is not None:
            self._set(job_id, {"message_ids": [*job.message_ids, *message_ids]})

    def find_by_message(self, message_id: int) -> Job | None:
        """The job whose picker or search prompt is this message, if any."""
        row = self._db.execute(
            "SELECT * FROM jobs WHERE picker_message_id = ? OR query_prompt_message_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (message_id, message_id),
        ).fetchone()
        return Job.from_row(row) if row else None

    def find_by_word_message(self, message_id: int) -> Job | None:
        """The job the user started with this message, if any. A list starts several:
        then the one shown now (AWAITING_CHOICE), else the newest."""
        row = self._db.execute(
            "SELECT * FROM jobs WHERE message_id = ? ORDER BY state = ? DESC, id DESC LIMIT 1",
            (message_id, State.AWAITING_CHOICE.value),
        ).fetchone()
        return Job.from_row(row) if row else None

    def add_prompt(self, message_id: int, job_id: int, kind: str, term: int) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO prompts (message_id, job_id, kind, term) VALUES (?, ?, ?, ?)",
            (message_id, job_id, kind, term),
        )

    def find_prompt(self, message_id: int) -> tuple[Job, str, int] | None:
        """(job, kind, term) for a prompt message, if it is one."""
        row = self._db.execute(
            "SELECT job_id, kind, term FROM prompts WHERE message_id = ?", (message_id,)
        ).fetchone()
        if row is None:
            return None
        job = self.get(row["job_id"])
        return (job, row["kind"], row["term"]) if job else None

    def open_prompts(self, job_id: int) -> list[int]:
        """Message ids of the job's ForceReply prompts still in the chat, of any kind."""
        rows = self._db.execute(
            "SELECT message_id FROM prompts WHERE job_id = ? UNION"
            " SELECT query_prompt_message_id FROM jobs WHERE id = ? AND query_prompt_message_id IS NOT NULL",
            (job_id, job_id),
        ).fetchall()
        return [r[0] for r in rows]

    def jobs_with_stale_prompts(self) -> list[Job]:
        """Jobs past their choice that still have a prompt in the chat."""
        rows = self._db.execute(
            "SELECT * FROM jobs WHERE state != ? AND"
            " (query_prompt_message_id IS NOT NULL OR id IN (SELECT job_id FROM prompts)) ORDER BY id",
            (State.AWAITING_CHOICE.value,),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def forget_prompt(self, message_id: int) -> None:
        self._db.execute("DELETE FROM prompts WHERE message_id = ?", (message_id,))
        self._db.execute(
            "UPDATE jobs SET query_prompt_message_id = NULL WHERE query_prompt_message_id = ?", (message_id,)
        )

    # --- speakers (PLAN.md §14.3) ---

    def speaker_scores(self, language: str) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT username, score FROM speakers WHERE language = ?", (language,)
        ).fetchall()
        return {r["username"]: r["score"] for r in rows}

    def speakers(self, language: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM speakers"
        params: tuple = ()
        if language is not None:
            sql += " WHERE language = ?"
            params = (language,)
        return self._db.execute(sql + " ORDER BY score DESC, username", params).fetchall()

    def speaker(self, speaker_id: int) -> sqlite3.Row | None:
        return self._db.execute("SELECT * FROM speakers WHERE id = ?", (speaker_id,)).fetchone()

    def set_speaker_score(self, speaker_id: int, score: int) -> sqlite3.Row | None:
        """A manual change from /speakers: picks and passes stay as they are."""
        self._db.execute(
            "UPDATE speakers SET score = ?, updated_at = ? WHERE id = ?", (score, _now(), speaker_id)
        )
        return self.speaker(speaker_id)

    def mark_added(self, job_id: int, language: str, changes: list[tuple[str, int]], cap: int) -> None:
        """ADDED and the speaker points, in one transaction (PLAN.md §14.3).

        ``changes`` holds (username, +1 or −1) per term; a speaker can appear once per term.
        """
        now = _now()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute(
                "UPDATE jobs SET state = ?, error = NULL, updated_at = ? WHERE id = ?",
                (State.ADDED.value, now, job_id),
            )
            for username, delta in changes:
                self._db.execute(
                    "INSERT INTO speakers (language, username, score, picks, passes, updated_at)"
                    " VALUES (?, ?, MAX(-?, MIN(?, ?)), ?, ?, ?)"
                    " ON CONFLICT(language, username) DO UPDATE SET"
                    "  score = MAX(-?, MIN(?, score + ?)),"
                    "  picks = picks + excluded.picks, passes = passes + excluded.passes,"
                    "  updated_at = excluded.updated_at",
                    (
                        language, username, cap, cap, delta, int(delta > 0), int(delta < 0), now,
                        cap, cap, delta,
                    ),
                )
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def count_forvo_request(self, now: datetime | None = None) -> int:
        """Record one Forvo API request; returns the number made so far in Forvo's day."""
        row = self._db.execute(
            "INSERT INTO forvo_usage (day, requests) VALUES (?, 1)"
            " ON CONFLICT(day) DO UPDATE SET requests = requests + 1 RETURNING requests",
            (forvo_day(now),),
        ).fetchone()
        return row[0]

    def update(self, job_id: int, **fields: Any) -> Job:
        self._set(job_id, fields)
        return self.get(job_id)

    def transition(
        self, job_id: int, from_states: State | Iterable[State], to_state: State, **fields: Any
    ) -> bool:
        """Move a job to ``to_state`` only if it is in one of ``from_states``.

        Returns False if the job was elsewhere, e.g. a second tap on the same keyboard.
        """
        if isinstance(from_states, State):
            from_states = [from_states]
        from_values = [State(s).value for s in from_states]
        return self._set(job_id, {**fields, "state": to_state}, from_values) == 1

    def _set(self, job_id: int, fields: dict[str, Any], from_states: list[str] | None = None) -> int:
        cols = _columns({**fields, "updated_at": _now()})
        sql = f"UPDATE jobs SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?"
        params = [*cols.values(), job_id]
        if from_states is not None:
            sql += f" AND state IN ({', '.join('?' * len(from_states))})"
            params += from_states
        return self._db.execute(sql, params).rowcount
