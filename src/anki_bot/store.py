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

from .parser import Entry, parse_entry


class State(StrEnum):
    RECEIVED = "RECEIVED"  # parsed, nothing fetched yet
    ENRICHED = "ENRICHED"  # translated, pictures on disk, picker not sent yet
    CONFIRM_DUPLICATE = "CONFIRM_DUPLICATE"  # already in Anki; asked before the picker
    AWAITING_CHOICE = "AWAITING_CHOICE"  # picker sent, waiting for a tap
    READY = "READY"  # choice made, waiting for Anki
    CONFIRM_DUPLICATE_READY = "CONFIRM_DUPLICATE_READY"  # choice made, then found in Anki; asked
    ADDED = "ADDED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


UNFINISHED = (
    State.RECEIVED,
    State.ENRICHED,
    State.CONFIRM_DUPLICATE,
    State.AWAITING_CHOICE,
    State.READY,
    State.CONFIRM_DUPLICATE_READY,
)

# Job attributes stored as JSON text in a column named <attribute>_json.
JSON_FIELDS = ("terms", "audio_files", "image_candidates", "warnings", "image_paging", "seen_urls")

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
    allow_duplicate       INTEGER NOT NULL DEFAULT 0,
    warnings_json         TEXT NOT NULL DEFAULT '[]',
    state                 TEXT NOT NULL,
    error                 TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS forvo_usage (
    day      TEXT PRIMARY KEY,  -- Forvo's day, which starts at 22:00 UTC
    requests INTEGER NOT NULL
);
PRAGMA user_version = 3;
"""

# Columns added after version 2, for databases created before them (PLAN.md §13).
ADDED_COLUMNS = {
    "image_query": "TEXT",
    "image_paging_json": "TEXT NOT NULL DEFAULT '{}'",
    "seen_urls_json": "TEXT NOT NULL DEFAULT '[]'",
    "image_batch": "INTEGER NOT NULL DEFAULT 0",
    "picker_message_id": "INTEGER",
    "query_prompt_message_id": "INTEGER",
}


@dataclass
class Job:
    id: int
    chat_id: int
    message_id: int  # the user's message; replies go to it
    raw_text: str
    word: str
    translation: str | None
    translation_source: str | None  # "you" or "DeepL"
    terms: list[list[str]]  # [[original, lookup], …]
    audio_files: list[str]
    image_candidates: list[dict[str, str]]  # [{"file", "source", "url"}, …]
    chosen_image: str | None  # file name in the job's media folder; None = no picture
    image_query: str | None  # what the current pictures were searched for
    image_paging: dict[str, dict]  # where each picture provider stopped, see images.py
    seen_urls: list[str]  # every picture URL shown for this job
    image_batch: int  # which batch of pictures the picker shows; in the button data
    picker_message_id: int | None  # the message with the picture buttons
    query_prompt_message_id: int | None  # the "What should I search for?" prompt
    allow_duplicate: bool
    warnings: list[str]  # shown in the summary, e.g. a failed image provider
    state: State
    error: str | None
    created_at: str
    updated_at: str
    entry: Entry = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.entry = parse_entry(self.raw_text)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        values: dict[str, Any] = dict(row)
        for name in JSON_FIELDS:
            values[name] = json.loads(values.pop(f"{name}_json"))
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

    def close(self) -> None:
        self._db.close()

    def create(self, chat_id: int, message_id: int, raw_text: str, entry: Entry) -> Job:
        now = _now()
        cols = _columns(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "raw_text": raw_text,
                "word": entry.word,
                "terms": [[t.original, t.lookup] for t in entry.terms],
                "state": State.RECEIVED,
                "created_at": now,
                "updated_at": now,
            }
        )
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

    def find_by_message(self, message_id: int) -> Job | None:
        """The job whose picker or search prompt is this message, if any."""
        row = self._db.execute(
            "SELECT * FROM jobs WHERE picker_message_id = ? OR query_prompt_message_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (message_id, message_id),
        ).fetchone()
        return Job.from_row(row) if row else None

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
