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

## 13. More pictures (milestone 11)

When none of the 4 pictures fits, the user can ask for more without starting over.

### 13.1 Picker buttons

```
[1] [2] [3] [4]
[Skip]
[🔄 More pictures] [🔍 Search for…]
```

The picker text also shows the query used: `Searched: cupboard`.

- **🔄 More pictures** (`more:<job>`): the next results for the same query, skipping URLs already shown for this job.
  - Pexafy: ask for the next page.
  - Pixabay: ask for the next page.
  - **VERIFY** the page parameter of both APIs.
- **🔍 Search for…** (`search:<job>`): the bot sends "What should I search for?" with Telegram's `ForceReply` (`input_field_placeholder` = "e.g. kitchen cupboard"). The text of the user's **reply to that message** becomes the new query, starting from page 1.
- **Shortcut:** a text reply to the picker message itself is also taken as a new query.
- Only replies count. A message that is not a reply to the prompt or the picker is a new word as before, so a search can never swallow a word by accident.

### 13.2 Behaviour

- A new batch is sent as a new album and picker. The old picker loses its buttons, and the old candidate files are deleted. Numbers 1–4 always refer to the latest batch.
- If nothing new is found: "No more pictures for 'cupboard'." The old buttons stay, so the user can search for something else or Skip.
- The job stays `AWAITING_CHOICE` throughout. New columns:
  - `image_query`, `image_page`
  - `seen_urls_json`
  - `picker_message_id` and `query_prompt_message_id`: replies are matched by these after a restart.
- A tap on a picture from an older batch: "This one is already handled." The old keyboard is removed when a new batch is sent, so this only happens with very late taps.
- Each tap costs one Pexafy request and maybe one Pixabay request. Pexafy's monthly quota warnings are shown as before.

### 13.3 Tests

- Mocked search: pages advance and already-seen URLs are skipped.
- A reply to the prompt becomes a query, and a non-reply stays a new word.
- A restart between the prompt and the reply still works.
- Telegram test: a word with poor pictures, then More, then Search for… with your own words, then pick.

## 14. Hear and choose the audio (milestone 12)

The user hears the recordings before the note is added and picks one per term. A personal rating of Forvo speakers, learned from those picks, decides which recordings come first.

### 14.1 What Forvo gives per recording (checked 2026-12-17)

`id`, `username`, `country`, `sex`, `rate`, `num_votes`, `num_positive_votes`, `hits`, `addtime`, `pathmp3`, `pathogg`. The mp3 links expire after about 2 hours.

### 14.2 In Telegram

**Messages for one entry**, in this order:

1. One **audio album per term**: up to 3 recordings, sent as one album (`send_media_group` with `InputMediaAudio`). Each track has `title` = the term and `performer` = the speaker. Captions are numbered: `1 · ⭐ Orphneus · 🇦🇷 Argentina · ♂`.
2. The picture album (§13).
3. **One choice message** with the entry, the warnings, and every button:

```
🔊 gato
[✓ 1 ⭐⭐ Orphneus 🇦🇷] [2 ajfaggiani 🇦🇷] [3 camilorosa 🇨🇱]
[🔄 More audio] [🚫 No audio] [🔍 Other word…]
🖼 Pick a picture:
[1] [2] [3] [4] [Skip]
[🔄 More pictures] [🔍 Search for…]
```

- With several terms there is one 🔊 block per term, each with its own buttons.
- **Track buttons** (`aud:<job>:<term>:<n>`): the first track is ticked (✓) from the start. A tap only moves the tick. The **picture tap (or Skip) is still the one approval**, and the ticked track at that moment goes into the note.
- **🔄 More audio** (`amore:<job>:<term>`):
  - It sends the **next 3 recordings as a new album below the earlier ones**, and the numbering carries on (4–6, 7–9, …). Earlier tracks stay playable and can still be ticked.
  - The choice message is then deleted and sent again under the newest album, so the buttons are always at the bottom. The bot stores the new message id with the job.
  - The tick moves to the first new track.
- **🚫 No audio** (`anone:<job>:<term>`): this term gets no sound. The 🔊 line says "no audio", and tapping any track ticks it again.
- **🔍 Other word…** (`aword:<job>:<term>`):
  - A `ForceReply` prompt, as in §13. The reply text is looked up on Forvo for this term.
  - Its recordings start a fresh list, as a new album with the numbering from 1.
  - The old word's tracks can no longer be chosen.
- **👁 Show N hidden** (`ahidden:<job>:<term>`):
  - It appears instead of **More audio** when only tier −2 recordings are left.
  - Tapping it sends them as a further batch, marked ⛔.
  - If a word has *only* tier −2 recordings, they are shown straight away, marked ⛔.
- **When nothing is left:** if a term has no recordings at all, its 🔊 line says "No Forvo recording of 'x'" and shows only 🔍 Other word…. If More audio finds nothing new and nothing is hidden, the bot says "No more recordings" and keeps the buttons.
- **After the note is added**, all buttons are removed. Late taps get "This one is already handled."

### 14.3 Speaker rating

Kept **per language**, in table `speakers(language, username, score, picks, passes, updated_at)`. The `picks` and `passes` counts are kept so the formula can change later.

| Score | Tier | Marker | Effect |
|---|---|---|---|
| ≥ +24 | 2 | ⭐⭐ | Above everyone |
| +12 … +23 | 1 | ⭐ | Above Forvo's rating, inside its country group |
| −11 … +11 | 0 | | None |
| −23 … −12 | −1 | ▾ | After everyone at tier 0 and above |
| ≤ −24 | −2 | ⛔ | Hidden; shown only via 👁 or when nothing else exists |

Every speaker starts at 0. Scores are capped at **±36**, so leaving tier ±2 takes 13 points the other way.

**Ranking order**, used to make the batches of 3:

1. Tier 2. Among them: preferred country first, then Forvo `rate`, then `num_votes`.
2. Preferred country: tier 1, then tier 0. Each group by `rate`, then `num_votes`.
3. Other countries: tier 1, then tier 0. Same order inside.
4. Tier −1: preferred country first, then `rate`, then `num_votes`.
5. Tier −2: hidden (see 👁 above).

**Points**, applied per term **only when the note reaches ADDED**, in one database transaction with the state change:

| Situation | Points |
|---|---|
| Speaker of the ticked track | **+1** (`picks` +1) |
| Speakers in a batch the user went past with More audio | **−1** each (`passes` +1) |
| Speakers in the last batch who were not picked | 0 |
| The term ends as 🚫 No audio | Skipped batches −1, the last batch 0 |
| 🔍 Other word… | The old word's batches are forgotten (no points); the new word is scored by the rules above |
| The note is cancelled or fails | No points at all |

- A speaker gets at most one change per term, however many batches they were part of. If one of their recordings is ticked, they get +1, even when another of their recordings was in a skipped batch.

### 14.4 `/speakers`

- Lists speakers per language, grouped by tier, with score, picks and passes. The top and bottom ones come first.
- Buttons per speaker: **⭐ Promote** (score to +24) and **⛔ Block** (score to −24). **Reset** sets the score back to 0.
- A manual change is logged, and it keeps the picks and passes counts.

### 14.5 Behind the scenes

- At intake: one Forvo request per term, as before. Store the full list in the job (`audio_options_json`: per term, the recordings with `id`, `username`, `country`, `sex`, `rate`, `num_votes`, `pathmp3`, and when the list was fetched). Rank it with the ratings from the start of the job, and download the first batch.
- Also stored per job:
  - per term: the batches shown (lists of recording ids), the ticked recording, and the "no audio" flag;
  - the message ids of the albums and of the choice message.

  These ids let the buttons and replies keep working after a restart.
- **🔄 More audio / 👁** downloads the next batch. If the list is older than about 1 h 45 min, or a download fails with 403 or 404, it first fetches the list again (one counted Forvo request) and finds the recordings by `id`.
- Only the ticked files are uploaded to Anki. All downloaded files are deleted with the job's media folder.
- **VERIFY:**
  - Telegram's rules for audio albums: audio only, 2–10 items, and what to do when there is just 1 recording (send a single `send_audio`).
  - Whether Forvo counts mp3 downloads toward the 500-a-day limit (assumed: no, only API requests).
- In version 2 (§15), a deck with no `audio` field gets no audio albums and no 🔊 rows.

### 14.6 Tests

- Mocked tests:
  - the ranking order for every tier, with the country and Forvo-rating fallbacks;
  - hidden tier −2, with and without other recordings;
  - points on ADDED: picked, passed once and twice (still −1), the same speaker in two batches, No audio, Other word, and no points on cancel;
  - the ±36 cap;
  - batches and the ticked track surviving a restart;
  - a stale list being fetched again (counted).
- Telegram test:
  - `gato`: tick track 2, then More audio, then tick track 1 from the first batch, then pick a picture. Check the card's sound and the scores in `/speakers`.
  - `la alacena, la despensa`: No audio on one term.
  - `echar de menos`: Other word…
  - Cancel a note after More audio, and check that no scores changed.

## 15. Version 2: several decks (milestones 13–18)

Milestones 1–10 are done; milestones 11–12 are §13–14. Version 2 lets the bot fill several decks in different languages (to start with: `Spanish`, `Portuguese`, `British English`). Which decks, which note type each one uses, and what goes in each field are chosen by the user in Telegram with `/setup`, not in `.env`.

### 15.1 What the user's Anki looks like today (checked 2026-12-17)

| Deck | Note type | Fields | What the notes hold |
|---|---|---|---|
| Spanish | Picture Words | Word, Translation, Pronunciation, Picture, Gender… | word, English, audio, picture |
| Portuguese | Picture Words | same | word (with audio inline), English |
| British English | Basic-a2609 | Front, Back | word on Front, only `[sound:…]` on Back |

So the decks really do differ: English has no translation and keeps its audio on the back. Nothing about this may be hardcoded; it all comes from `/setup`.

### 15.2 Configuration

- `.env` keeps only secrets and the machine setup: `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, the API keys, `ANKI_CONNECT_URL`, `DATA_DIR`, `IMAGE_MAX_SIDE`, `IMAGE_KEEP_MAX_KB`.
- Deck settings live in SQLite (`bot.db`, table `decks`), written by `/setup`. One row per managed deck:
  - `deck`: the Anki deck name.
  - `note_type`: the Anki note type.
  - `language`: the language of the words in this deck (`es`, `pt`, `en`, …).
  - `fields`: the role of each field of the note type, as JSON. Roles:
    - `word`: the word as typed.
    - `translation`: DeepL into `translate_to`, or the user's `= …` text.
    - `audio`: Forvo `[sound:…]`.
    - `picture`: the chosen picture.
    - `meaning`: a definition. Its source is an open item (§15.7).
    - none: the field is left alone.

    A field may hold several roles, joined with a space. For example, English `Back` = `audio` + `picture`.
  - `translate_to`: the target language when a field has the `translation` role (default `en`).
  - `forvo_country`: the preferred speaker country, or none for "best rated".
- A step whose role no field has is skipped entirely. No audio field means no Forvo request, and no picture field means no image search and no picker. In that case the bot asks for a plain **Add** / **Cancel** before adding, because the picture tap is no longer there to serve as approval.
- **Upgrade path.** If the `decks` table is empty but the old `ANKI_DECK`/`FIELD_*` variables are set, create one deck row from them at startup, so the running bot keeps working until `/setup` is run. If there are no decks at all, answer every word with "Run /setup first".

### 15.3 `/setup` (Telegram)

A guided conversation with inline buttons. Every step shows the current choice, so running `/setup` again works as an edit.

1. **Decks.** The bot lists the Anki decks (`deckNames`) as toggle buttons (✅ = managed), then **Next**.
2. For each chosen deck:
   1. **Note type.** Buttons from `modelNames`. The one used by most notes already in the deck is marked "(used in this deck)" and preselected.
   2. **Language.** Buttons for the supported languages. The bot preselects a guess from the deck name and from detecting the language of a few existing notes.
   3. **Fields.** For each field of the note type (`modelFieldNames`), toggle buttons for the roles. The bot preselects them from the field names (Word/Front/Expression → word; Translation/Meaning → translation; Pronunciation/Audio/Sound → audio; Picture/Image → picture) and from what existing notes contain (a field that only holds `[sound:…]` → audio). Exactly one field must have `word`.
   4. **Translate to** (only if a field has `translation`): language buttons.
   5. **Speaker country** (only if a field has `audio`): the common countries for that language (es: Argentina, Spain, Mexico…; pt: Brazil, Portugal; en: United Kingdom, United States…), plus **Best rated**.
3. **Summary** of every deck, then **Save** / **Start over**. Nothing changes until Save.

- At startup, and before each add, check that each managed deck, note type and field still exists. If one is gone, tell the user and ask them to run `/setup` again. Jobs for other decks carry on.
- A job stores a copy of its deck's settings when it is created, so a `/setup` in the middle does not change jobs already in progress.

### 15.4 Choosing the deck for a word

In this order:

1. **One managed deck:** use it.
2. **Prefix:** `pt: casa`, `es: casa`, `en: house`. A language code picks the deck with that language. If two decks share a language, the bot asks which one.
3. **Detection:** `lingua-language-detector`, limited to the languages of the managed decks, run on the Spanish-side text (before `=`). If the top language's confidence is high and clearly ahead of the next one, use it. Otherwise ask with one button per candidate deck ("🇪🇸 Spanish · 🇵🇹 Portuguese"), and carry on after the tap. The thresholds are settings, tuned on real words in m16.
   - **VERIFY** the library's current API, its wheel size in the container, and how it does on single words for es/pt/en.
   - DeepL's `detected_source_lang` is not used to choose (DeepL is only called after the deck is known), but a mismatch with the chosen deck is logged, to help tune the thresholds.

The new state `CONFIRM_LANGUAGE` holds a job while the bot waits for that answer. It survives restarts like the other states (callback `lang:<job>:<deck_id>`).

### 15.5 Per-language rules

- **Articles** removed for the lookup form:
  - `es`: el la los las un una unos unas lo
  - `pt`: o a os as um uma uns umas
  - `en`: the a an, plus `to` before a verb ("to miss" → "miss")
- **Forvo:** the language code in the URL comes from the deck's language.
- **DeepL:** the source is the deck's language and the target is `translate_to`. Note that DeepL's target codes differ: `EN-US`/`EN-GB`, `PT-BR`/`PT-PT`. **VERIFY** the current list.
- **Duplicate check:** searches the deck's own name and its `word` field.

### 15.6 Milestones

13. **Deck settings inside the code.** Add a `DeckConfig` type and the `decks` table, created from the old `.env` variables. Change the pipeline so the field roles decide what is fetched and filled (skip Forvo, pictures or DeepL when no field needs them). Add the plain Add/Cancel step for decks without pictures. Add per-language articles. Nothing changes for the user yet; the existing tests are rewritten around `DeckConfig`.
14. **`/setup`** in Telegram, as in §15.3, including the startup and pre-add checks. README and `.env.example` updated (deck settings removed from `.env`).
15. **Several decks, chosen by prefix.** `xx:` prefix, a job remembers its deck, `/queue` shows the deck, the summary names the deck. Test with the three real decks: a Spanish word, a Portuguese word, and an English word that goes to Front/Back with audio only.
16. **Automatic language detection** with lingua and the "which deck?" buttons. Tune the thresholds on a list of real words from the user's decks.
17. **Meaning field** (if the user wants it; see §15.7).
18. **End-to-end check** against the container, as in milestone 10, across all three decks, including More pictures, Search for…, choosing the audio, and `/speakers`.

### 15.7 Open items for version 2

- **Meaning role:** what should fill a "meaning" field? Options: a dictionary API (for example a free English dictionary for the English deck), or leaving the role out until a deck needs it.
- **Picture search for English words:** the search already uses English, so the word itself is the query. Confirm that this is wanted for decks without a translation.

## 16. Ideas for later versions

- None at the moment.
