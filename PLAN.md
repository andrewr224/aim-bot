# Spanish → Anki Telegram Bot: Implementation Plan

> **For Claude Code:** build this project by following the milestones in order. Before writing each module, check the parts marked **VERIFY** against the official API docs. Ask the user only about the items listed under "Open items". Everything else is decided.

## 1. Goal

The user sends a Spanish word or phrase to a private Telegram bot, with an optional English translation. The bot:

1. Translates it to English with DeepL, unless the user already gave the translation.
2. Downloads a native pronunciation mp3 from Forvo.
3. Finds 3–4 candidate pictures and sends them to the user to choose from.
4. Adds a note to Anki on the user's PC once the user picks a picture or presses **Skip**.

Personal, single-user, non-commercial use.

## 2. Fixed decisions

| Topic | Decision |
|---|---|
| Host | User's Linux PC (Fedora). The bot runs in a container on the same machine as Anki desktop. |
| Container | Rootless **Podman**, image built from `Containerfile` (multi-stage `python:3.12-slim`, non-root user). `compose.yaml` is also provided for Docker users. |
| Networking | Host network (`--network=host`), so the container reaches AnkiConnect on the host's `127.0.0.1:8765`. The bot opens no ports. |
| Persistent data | Named volume `anki-bot-data` mounted at `/data` (`DATA_DIR`). |
| Secrets | `.env` passed at runtime (`EnvironmentFile=` / `env_file:`), never copied into the image. |
| Language | Python 3.12 (in the container) |
| Telegram | `python-telegram-bot` v21+, long polling (no webhook, no open ports). Only answers `ALLOWED_USER_ID`. |
| Translation | DeepL API Free, through the official `deepl` Python package. ES → EN-US. |
| Pronunciation | Forvo API (paid Non-Profit plan). Argentine speaker first, then the highest-rated recording. **No text-to-speech fallback.** If there is no recording, leave the audio out and say so in the summary. |
| Images | Pexafy API first (Pexels stopped issuing API keys), Pixabay API to fill up to 4 if needed. Search with the **English** translation. |
| Anki | AnkiConnect add-on (code `2055492159`), default `http://127.0.0.1:8765` |
| Deck / note type | Deck `Spanish`, note type `Picture Words` |
| Fields filled | `Word`, `Translation`, `Pronunciation`, `Picture` |
| Field left alone | `Gender, Personal Connection, Extra Info (Back side)`: never written to in this version. |
| Approval | Tapping a picture, or **Skip**, is the approval to add the note. There is no other confirmation step. |
| Duplicates | Warn and offer the buttons **Add anyway** / **Cancel**. |
| Offline handling | Keep jobs in SQLite. If Anki is not reachable, queue the note and add it automatically once Anki comes back. |
| Autostart | Podman **Quadlet** (`anki-bot.container`) run as a systemd **user** service |

## 3. Input format

One entry per message. The format is `<spanish terms> [= <english>]`.

```
gato
el gato = cat
la alacena, la despensa = pantry
echar de menos
```

Parsing rules:
- Split on the **first** `=`. The left side is the Spanish part and the right side is the optional English. Trim whitespace on both.
- The Spanish part is split on `,` into **terms**, and each term is trimmed. Keep the original Spanish text exactly as typed (with articles) for the `Word` field: `la alacena, la despensa`.
- For each term, make a **lookup form** by removing one leading article (case-insensitive): `el, la, los, las, un, una, unos, unas, lo`. Only remove it if more words follow (so `la` on its own stays `la`).
- Reject an empty Spanish part with a short help message.
- Messages that start with `/` are commands (see §8).

## 4. Pipeline

```
Telegram msg ─▶ parse ─▶ store job (SQLite, state=RECEIVED)
                 │
                 ├─▶ translation: user's English, or DeepL for each term
                 ├─▶ Forvo: one mp3 per term (or one for the whole phrase)
                 ├─▶ images: Pexafy/Pixabay, English query, 4 candidates
                 │
                 ▼
     duplicate check (if Anki is reachable)
                 │ duplicate? ─▶ ask Add anyway / Cancel
                 ▼
     send album + keyboard [1][2][3][4][Skip]  (state=AWAITING_CHOICE)
                 │  user taps
                 ▼
     compress chosen image ─▶ state=READY
                 ▼
     AnkiConnect reachable? ─ no ─▶ stays READY, retried every 60 s
                 │ yes
                 ▼
     storeMediaFile ×N ─▶ addNote ─▶ state=ADDED ─▶ reply with a summary
```

Do translation, Forvo and image search at the same time (`asyncio.gather`). None of them needs Anki, so they still run when Anki is closed.

### 4.1 Translation
- If the user supplied English, use it as typed.
- Otherwise translate each term's **original** text (with its article, since that helps DeepL pick the noun sense). Remove a leading English `the `/`a `/`an `, drop duplicates without regard to case, and join with `, `.
  - `la alacena, la despensa` → `cupboard, pantry` (or `pantry` if both come back the same).
- If DeepL fails, show the error in Telegram and let the user resend with `= english`. Do not create a note without a translation.

### 4.2 Forvo
- **VERIFY** the endpoint and parameters in the Forvo API docs (api.forvo.com/documentation). Expected shape:
  `GET https://apifree.forvo.com/key/{KEY}/format/json/action/word-pronunciations/word/{urlencoded}/language/es/order/rate-desc`
  Each returned item has `pathmp3`, `country`, `num_votes`, `rate`, `username`.
- Selection:
  1. First try the **whole lookup phrase** (for example `echar de menos`, or the single term). If there are results, use one file.
  2. For entries with several terms, do this for each term.
  3. Within the results, prefer `country == "Argentina"` and take the highest `rate`/`num_votes`. If there is none, take the highest-rated recording overall. Make the preferred country configurable (`FORVO_PREFERRED_COUNTRY`).
- Download the mp3 **immediately**, because the links expire after about 2 hours. Save it as `forvo_<slug>_<jobid>.mp3` in the job's media folder.
- `Pronunciation` field = one `[sound:filename.mp3]` per term, joined with a space. Anki plays them one after another, so no ffmpeg concatenation is needed.
- 500 requests/day limit: count requests in SQLite. When the count passes 450 for the day (the count resets at 22:00 UTC), warn the user in the summary.

### 4.3 Images
- Query: the English translation (the first entry if there are several), or the Spanish lookup form if the translation is missing.
- **Pexafy:** `GET https://api.pexafy.com/api/v1/search/photos?q=…&per_page=4&orientation=landscape` with the header `x-api-key: <PEXAFY_API_KEY>`. Results are in `data`; use `data[].urls.small` (400 px wide). Free plan: 5,000 requests/month, 20/minute. It has no safe-search option. Verified against docs.pexafy.com on 2026-12-16.
- **Pixabay** (fills the remaining slots): `GET https://pixabay.com/api/?key=…&q=…&image_type=photo&safesearch=true&per_page=3`. Use `webformatURL` (up to 640 px). **VERIFY**.
- Download the candidates into memory or a temp folder, then send them with `send_media_group`, captioned 1–4. Because an album cannot carry buttons, follow it with a message that has the inline keyboard `[1] [2] [3] [4] [Skip]`.
- If there are no image results, send only the keyboard with `[Skip → add without picture]`.
- **Compression** (Pillow), applied only to the chosen image:
  - If the longest side is ≤ 480 px **and** the file is ≤ 60 KB, keep it as it is.
  - Otherwise, resize so the longest side is 480 px (LANCZOS), convert to RGB, and save as progressive JPEG with `quality=72` and `optimize=True`. If the result is still over 80 KB, retry with quality 60.
  - Save it as `pic_<slug>_<jobid>.jpg`.
- `Picture` field = `<img src="pic_….jpg">`, or an empty string if the user skipped.

### 4.4 Duplicate check
- Build the query for each lookup form: `deck:"Spanish" note:"Picture Words" "Word:*<lookup form>*"`, using AnkiConnect `findNotes`. Escape `*`, `_`, `"` and `:` in the term.
- If anything matches, show the existing `Word`/`Translation` (from `notesInfo`) with the buttons **Add anyway** / **Cancel**.
- If Anki is not reachable at intake, skip the check for now and repeat it just before the queued add. If the note turns out to be a duplicate at that point, ask again instead of adding.
- Also call `addNote` with `options.allowDuplicate=false` and `duplicateScope="deck"`. If the user chose Add anyway, set it to `true`.

### 4.5 Adding to Anki
- AnkiConnect `version: 6`. Call `storeMediaFile` with `{filename, data: base64}` for each file. Then call `addNote`:
  ```json
  {"deckName": "Spanish", "modelName": "Picture Words",
   "fields": {"Word": "...", "Translation": "...", "Pronunciation": "[sound:...]", "Picture": "<img src=...>"},
   "options": {"allowDuplicate": false, "duplicateScope": "deck"},
   "tags": ["telegram-bot"]}
  ```
- Do **not** include the last field in `fields`.
- On success, reply: `✅ Added: la alacena, la despensa — cupboard, pantry · 🔊 2/2 · 🖼 yes`.
- On startup, check that the deck and note type exist and that the four field names are present (`modelFieldNames`). Log a clear error if they are not.

## 5. Job store and offline queue

All state lives under `DATA_DIR` (default `/data`, the mounted volume): the SQLite file at `$DATA_DIR/bot.db`, and media files under `$DATA_DIR/media/<job_id>/`. Create the folders at startup if they are missing.

Table `jobs`: `id, chat_id, message_id, raw_text, word, translation, terms_json, audio_files_json, image_candidates_json, chosen_image, allow_duplicate, state, error, created_at, updated_at`.

States: `RECEIVED → ENRICHED → AWAITING_CHOICE → READY → ADDED`, plus `CANCELLED` and `FAILED`.

- A `JobQueue` task runs every 60 s. It tries to add every job in `READY` and, when it succeeds, replies in the original chat as a reply to the original message.
- On startup, resume all unfinished jobs. Telegram keeps undelivered updates for about 24 h, so messages sent while the PC was off are processed when the bot starts. If the PC was off for more than 24 h, those messages are lost. Mention this in the README.
- Jobs in `AWAITING_CHOICE` keep their keyboard working across restarts. Put the job id in `callback_data`, for example `pick:<job>:<n>`, `skip:<job>`, `dup_yes:<job>`, `dup_no:<job>`.
- Delete a job's media folder after it reaches `ADDED` or `CANCELLED`.

## 6. Project layout

```
anki-telegram-bot/
├── pyproject.toml          # deps: python-telegram-bot[job-queue], deepl, httpx, pillow, python-dotenv
├── Containerfile           # multi-stage image build (see §9)
├── .dockerignore           # .env, .git, .venv, tests caches, __pycache__
├── .gitignore              # .env, .venv, __pycache__
├── compose.yaml            # Docker alternative to the Quadlet
├── .env.example
├── README.md               # setup guide (see §9)
├── src/anki_bot/
│   ├── __main__.py         # entry point: python -m anki_bot
│   ├── config.py           # loads env (.env optional), DATA_DIR, field/deck names
│   ├── parser.py           # §3
│   ├── translate.py        # §4.1
│   ├── forvo.py            # §4.2
│   ├── images.py           # §4.3 search + compression
│   ├── anki.py             # thin async AnkiConnect client
│   ├── store.py            # SQLite job store
│   ├── pipeline.py         # orchestration, state transitions
│   └── bot.py              # Telegram handlers, keyboards, retry job
├── tests/
│   ├── test_parser.py
│   ├── test_images.py      # compression thresholds
│   ├── test_forvo.py       # selection logic, with a mocked response
│   └── test_pipeline.py    # with mocked services (respx for httpx)
└── deploy/anki-bot.container   # Podman Quadlet unit
```

`.env.example`:
```
TELEGRAM_BOT_TOKEN=
ALLOWED_USER_ID=
DEEPL_API_KEY=
FORVO_API_KEY=
FORVO_PREFERRED_COUNTRY=Argentina
PEXAFY_API_KEY=
PIXABAY_API_KEY=
ANKI_CONNECT_URL=http://127.0.0.1:8765
ANKI_DECK=Spanish
ANKI_NOTE_TYPE=Picture Words
FIELD_WORD=Word
FIELD_TRANSLATION=Translation
FIELD_AUDIO=Pronunciation
FIELD_PICTURE=Picture
IMAGE_MAX_SIDE=480
IMAGE_KEEP_MAX_KB=60
DATA_DIR=/data
```

## 7. Error handling

- Every external call uses an `httpx` timeout of 15 s and one retry with backoff for errors 5xx and 429.
- If Forvo or the image search fails, the job can still continue with no audio or no picture. Say so in the summary.
- If DeepL fails and the user gave no English, mark the job `FAILED` and ask the user to resend with `= english`.
- Never log API keys. Log to stdout (the Quadlet sends it to the systemd journal) at INFO level.
- Silently ignore messages from any user other than `ALLOWED_USER_ID`, logging them at WARNING.

## 8. Commands

- `/start`, `/help`: input format examples.
- `/queue`: lists jobs that are not `ADDED`/`CANCELLED`, with their state.
- `/retry`: forces an immediate retry of the `READY` jobs.
- `/cancel <id>`: cancels a pending job.

## 9. Container and README setup guide (Claude Code writes this)

`Containerfile`:
```dockerfile
FROM python:3.12-slim AS build
RUN python -m venv /venv
COPY pyproject.toml README.md /src/
COPY src /src/src
RUN /venv/bin/pip install --no-cache-dir /src

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 bot && mkdir /data && chown bot:bot /data
COPY --from=build /venv /venv
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 DATA_DIR=/data
USER bot
VOLUME /data
CMD ["python", "-m", "anki_bot"]
```

`deploy/anki-bot.container` (Quadlet):
```ini
[Unit]
Description=Spanish Anki Telegram bot
After=network-online.target
Wants=network-online.target

[Container]
Image=localhost/anki-bot:latest
Network=host
Volume=anki-bot-data:/data
EnvironmentFile=%h/anki-telegram-bot/.env

[Service]
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

`compose.yaml` mirrors it: `build: .`, `network_mode: host`, `env_file: .env`, `volumes: [anki-bot-data:/data]`, `restart: unless-stopped`.

README steps:
1. Install the AnkiConnect add-on (code `2055492159`) and restart Anki.
2. Create a bot with @BotFather and get your user ID (for example from @userinfobot).
3. Get the API keys: DeepL API Free, Forvo (Non-Profit plan), Pexafy, Pixabay.
4. Copy `.env.example` to `.env` and fill it in.
5. Build the image: `podman build -t anki-bot .`
6. Test it in the foreground: `podman run --rm --network=host --env-file .env -v anki-bot-data:/data anki-bot`
7. Install the service: copy `deploy/anki-bot.container` to `~/.config/containers/systemd/`, then run `systemctl --user daemon-reload && systemctl --user start anki-bot`. (Quadlet units are generated, so `enable` is not used; the `[Install]` section handles autostart.) Optionally run `loginctl enable-linger $USER` so the bot runs without being logged in. Anki itself still needs your desktop session, so the add-to-Anki step waits in the queue until Anki is open.
8. After code changes: rebuild the image and `systemctl --user restart anki-bot`. Logs: `journalctl --user -u anki-bot -f`.
9. Local development without the container still works: `python -m venv .venv && .venv/bin/pip install -e .` and set `DATA_DIR` to a local folder.

## 10. Milestones (build and test in this order)

1. **Skeleton:** config, parser, and tests for the parser examples in §3.
2. **Anki client:** `version`, `modelFieldNames`, `findNotes`, `storeMediaFile`, `addNote`. Check against the running Anki. Add a manual test that creates a text-only note.
3. **Telegram echo:** the allowed-user filter, and the bot replies with the parsed entry.
4. **DeepL translation** plugged in.
5. **Forvo:** selection and download; the Pronunciation field is filled.
6. **Images:** search, album, keyboard, compression; the Picture field is filled.
7. **SQLite store and state machine:** restart persistence and the 60 s retry of READY jobs.
8. **Duplicate check** and its buttons.
9. **Commands**, README, `Containerfile`, `compose.yaml`, Quadlet unit. Check the image builds and runs as the non-root user.
10. **End-to-end check:** `gato`, `el gato = cat`, `la alacena, la despensa = pantry`, `echar de menos`, a duplicate, a word Forvo doesn't have, Anki closed (send a word, then open Anki), and a bot restart (`systemctl --user restart anki-bot`) while a job waits for a picture choice. Run these against the container, not a local venv.

## 11. Out of scope for this version

- The `Gender, Personal Connection, Extra Info (Back side)` field
- Several entries in one message
- A text-to-speech fallback
- Card templates or styling (the note type already exists)

## 12. Open items (ask the user only if they block progress)

- None at the moment.

## 13. Ideas for later versions

Not planned in detail yet; notes for after milestone 10.

- **More than one deck.** Let the bot add to several decks, not just `Spanish`.
- **Detect the word's language.** With several decks (and languages), work out which language a word is in, to pick the deck and the translation direction.
- **Audio on or off.** Make the pronunciation step configurable per deck.
- **Pictures on or off.** Make the picture step configurable per deck.
- **Settings from the deck itself.** The note type of the deck's first card could decide the above, for example whether it has a picture or pronunciation field.
- **"Load more pictures" button.** Fetch the next 4 candidates when none of the first ones fits.
- **Hear the audio before adding.** Send the Forvo recording to Telegram so it can be checked along with the picture.
