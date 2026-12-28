# Spanish → Anki Telegram Bot: Implementation Plan

> **For Claude Code:** build this project by following the milestones in order. Before writing each module, check the parts marked **VERIFY** against the official API docs. Ask the user only about the items listed under "Open items". Everything else is decided.

## 1. Goal

The user sends a Spanish word or phrase to a private Telegram bot, with an optional English translation. The bot:

1. Translates it to English with DeepL, unless the user already gave the translation.
2. Downloads a native pronunciation mp3 from Forvo.
3. Finds 3–4 candidate pictures and sends them to the user to choose from.
4. Adds a note to Anki on the user's PC once the user picks a picture or presses **Skip** (from milestone 18: selects a picture, or none, and taps **Add**, §18).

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
| Approval | Tapping a picture, or **Skip**, is the approval to add the note. There is no other confirmation step. From milestone 18 a tap only selects, and **Add** is the approval (§18). |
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

Parsing rules (milestone 19 added lists, one word per line, `:` as a second separator and a comment after a second separator; §19 has the full rules):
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
- Several entries in one message (added in milestone 19, §19.1)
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
  - Pexafy: `page` (from 1) with a fixed `per_page=4`. The reply's `pagination.has_more` says whether there is more. A text search stops after 100 results. Checked live on 2026-12-17.
  - Pixabay: `page` (from 1) with `per_page=4`. `totalHits` (at most 500) says how far it goes. A page past the end is a 400 `"page" is out of valid range`, taken as "no more". Checked live on 2026-12-17: `mortadela` (14 results) gave batches of 4, 4, 4 and 2, then no More button. Pixabay matches loosely, so most searches reach the 500 cap.
  - Each provider remembers how many of its results were looked at, so a result that did not fit one batch comes first in the next. A batch asks each provider for at most 2 pages.
- **🔍 Search for…** (`search:<job>`): the bot sends "What should I search for?" with Telegram's `ForceReply` (`input_field_placeholder` = "e.g. kitchen cupboard"). The text of the user's **reply to that message** becomes the new query, starting from page 1.
- Every `ForceReply` prompt (this one, §14's and §15.1's) is deleted once it is answered, replaced by a newer prompt, or its word is chosen or cancelled. Otherwise Telegram keeps opening the chat as a reply to it. The retry job deletes any that were missed.
- **Shortcut:** a text reply to the picker message itself is also taken as a new query.
- Only replies count. A message that is not a reply to the prompt or the picker is a new word as before, so a search can never swallow a word by accident.

### 13.2 Behaviour

- A new batch is sent as a new album and picker. The old picker loses its buttons, and the old candidate files are deleted. Numbers 1–4 always refer to the latest batch.
- If nothing new is found: "No more pictures for 'cupboard'." The old buttons stay, so the user can search for something else or Skip.
- The job stays `AWAITING_CHOICE` throughout. New columns:
  - `image_query`, and `image_paging_json` (per provider: how many results were looked at, and whether there are no more)
  - `seen_urls_json`
  - `image_batch`: the batch number, also in the picture buttons (`pick:<job>:<batch>:<n>`)
  - `picker_message_id` and `query_prompt_message_id`: replies are matched by these after a restart.
- A tap on a picture from an older batch: "This one is already handled." The old keyboard is removed when a new batch is sent, so this only happens with very late taps.
- When the providers have nothing left for the query, the picker has no 🔄 More pictures button.
- A search that finds nothing keeps the current pictures and search.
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
  - The choice message is then deleted and sent again under the newest album, so the buttons are always at the bottom. The bot stores the new message id with the job. The same happens after 🔄 More pictures and 🔍 Search for… (§13): the old choice message is deleted rather than left without buttons. If Telegram refuses the delete, its buttons are removed instead.
  - The tick moves to the first new track.
- **🚫 No audio** (`anone:<job>:<term>`): this term gets no sound. The 🔊 line says "no audio", and tapping any track ticks it again.
- **🔍 Other word…** (`aword:<job>:<term>`):
  - A `ForceReply` prompt, as in §13. The reply text is looked up on Forvo for this term (one counted request). The prompt is stored in the table `prompts(message_id, job_id, kind, term)`, so a reply after a restart still works.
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
- **Checked on 2026-12-17:**
  - Telegram: an album holds 2–10 items, and audio can only be grouped with audio. A single recording is sent with `send_audio`. An album returns one message per item and cannot carry buttons.
  - Forvo: whether mp3 downloads count toward the 500-a-day limit is still unknown. The page that defines a request refuses automated reads. The bot counts only API requests.
- In version 2 (§16), a deck with no `audio` field gets no audio albums and no 🔊 rows.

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

## 15. Your own pictures and GIFs (milestones 13–14)

Moving pictures suit verbs better than photos. Milestone 13 lets the user give the bot their own GIF, photo or video; milestone 14 adds a GIF search. Both come before the multi-deck work.

### 15.1 Use my own (milestone 13)

While a word waits for a picture, the user can send one to the chat: from their gallery, forwarded, or from Telegram's own GIF search.

- **Accepted:** a GIF, a photo, a video, or an image or GIF sent as a file. Stickers are not accepted. A caption is ignored. From an album, only the first item is used.
- **Sending it is the approval**, like tapping [1]–[4]: the note is added with the ticked audio. There is no second confirmation.
- **Which word it belongs to:**
  1. If it is a reply to a word's choice message, its "use my own" prompt or the original word message: that word.
  2. If it is not a reply and exactly one word is waiting: that word.
  3. If several are waiting: "Which word is this for? Reply to its message with the picture."
  4. If none is waiting: "No word is waiting for a picture."
- **📎 Use my own** (`own:<job>`): a new picker button. The bot sends "Send me a GIF, photo or video for 'correr'" with `ForceReply`, so the answer is tied to the right word. The prompt's message id is stored, so it works after a restart.
- If the file cannot be used (too big, broken, unknown type), say why and keep the word waiting with all its buttons.

### 15.2 Moving pictures in Anki

Telegram delivers GIFs as silent MP4 files, which Anki does not play reliably inside a card. They are converted to **animated WebP**, shown with the same `<img>` tag as photos.

- **Check first, before writing the code:** put one animated WebP in a test card and look at it in Anki desktop and in AnkiDroid (the user reviews on Android). If it does not play, use GIF files instead (larger).
- Convert with `ffmpeg` (added to the `Containerfile`; **VERIFY** that its build can write animated WebP, and how much it adds to the image size).
  - No sound, endless loop, only the first 6 s of a video (from milestone 29, a GIF is never cut), 12 frames per second, longest side 320 px.
  - Aim for at most 400 KB. If it is larger, retry once with lower quality and 8 frames per second, then accept the result up to 1 MB. Above that, refuse it as too big.
  - These numbers are starting points, to be tuned on real GIFs.
  - Run it as a subprocess with an argument list (no shell), a 30 s timeout, and local files only.
- Real `.gif` files go the same way. The current `compress()` would keep only their first frame.
- Photos and still images use the compression in §4.3.
- File name: `pic_<slug>_<jobid>_<random>.webp`.
- Telegram bots can only download files up to 20 MB. Check `file_size` before downloading.

### 15.3 GIF search with KLIPY (milestone 14, parked)

Parked on 2026-12-18: sending your own GIF covers verbs for now.

The Tenor API closed on 2026-06-30, and KLIPY is one of its replacements. `KLIPY_API_KEY` is optional: without it there is no GIF search and the picker stays as it is.

- **🎞 GIFs** / **🖼 Photos** (`kind:<job>:<gif|photo>`): a picker button that switches between the two. It searches the same words in the other kind and sends a new batch, as in §13.2. More pictures and Search for… stay in the current kind.
- **Verbs start with GIFs**, everything else with photos. A word counts as a verb if its translation starts with "to ", or if it was sent without an article and its first word is an infinitive (`-ar`, `-er`, `-ir`, or those with `-se`). A wrong guess such as `mujer` costs one tap on 🖼 Photos.
- The leading "to " is removed from the query: "to run" → `run`.
- If a verb has no GIFs, or KLIPY fails, show photos instead and say so.
- Candidates are downloaded as small MP4s and sent as a **video** album captioned 1–4, because Telegram albums do not accept GIFs. The chosen one goes through the conversion in §15.2. **VERIFY** that short silent MP4s stay in one album.
- New column: `image_kind` (`photo` or `gif`).

**The API** (docs.klipy.com, read 2026-12-18):
- Search parameters: `q`, `page` (from 1), `per_page` (8–50), `customer_id`, `locale`, `content_filter` (`off`, `low`, `medium`, `high`), `format_filter` (`gif`, `webp`, `jpg`, `mp4`, `webm`). Sizes are `hd`, `md`, `sm` and `xs`.
- Use `per_page=8`, `content_filter=high` and `format_filter=mp4`. Pages hold 8 and a batch shows 4, so the paging in `images.py` needs a page size per provider.
- `customer_id`, if it is required, is a fixed word such as `anki-bot`, never the Telegram user id.
- The key is part of the URL path, so keep request URLs and raw `httpx` errors out of the log and out of messages.
- **Attribution:** KLIPY requires "Search KLIPY" as the placeholder of the search field. Use it as the `input_field_placeholder` of Search for… in GIF mode, and show "KLIPY" in the captions.
- Results can contain ads (items with HTML `content`). Skip anything without an MP4.
- **VERIFY** with a real key:
  - the exact URL (third-party guides give `https://api.klipy.com/api/v1/<key>/gifs/search`), the reply's fields, and how it reports the last page;
  - the error replies;
  - the test key's limit: the docs say 100 requests per hour, but a search result for klipy.com said 100 per minute. Production access is requested in the Partner Panel.
- **Check the terms** before building: the docs pages read so far say nothing about saving files, and the bot keeps the chosen GIF in Anki.

**Fallback: GIPHY.** If KLIPY's results, limits or terms are not good enough, try GIPHY before giving up on GIF search. It would replace KLIPY, not run beside it; the picker, the verb rule and the conversion stay the same.
- A new key is a free beta key, limited to 100 calls per hour, which should be enough for one user. A production key is paid, with custom pricing (GIPHY support pages, 2026-12-18).
- Expect the same kind of content as KLIPY (many reactions and memes), so run the same 10 verbs through it first.
- **VERIFY** in GIPHY's API terms: whether a chosen GIF may be saved in Anki, and what attribution is required (third-party guides mention a "Powered by GIPHY" mark).
- If neither works, "Use my own" (§15.1) still covers verbs.

### 15.4 Milestones

13. **Use my own** (done 2026-12-18; GIFs and photos checked in Telegram, real videos only in automated tests), §15.1–15.2: the WebP check in Anki, then the conversion, the button, the matching of files to words, and `ffmpeg` in the `Containerfile`. Update the README.
14. **KLIPY**, §15.3: first search about 10 real verbs with a test key and show the user the results. If they are mostly jokes, try the same verbs with GIPHY (§15.3), then decide together. Then the provider, the 🎞/🖼 switch and the verb rule. Update the README and `.env.example`.

### 15.5 Tests

- Mocked tests:
  - each way of matching a file to a word, including after a restart;
  - an unusable or oversized file leaves the word waiting;
  - an album uses only its first item;
  - a real short MP4 and a GIF become an animated WebP within the limits;
  - the verb rule: `correr`, `echar de menos`, `lavarse`, `el lugar`, `mujer`, `gato`;
  - KLIPY paging, skipped ads, the fallback to photos, and the key staying out of logs.
- Telegram test, milestone 13: a GIF from Telegram's search, a photo from the gallery, a short video with sound, and two words waiting at once.
- Telegram test, milestone 14: `correr` (GIFs first), switch to photos and back, More, Search for…, then pick. Check that the card moves in Anki.

## 16. Version 2: several decks (milestones 15–16, 21, 23)

Milestones 1–13, 15 and 16 are done; milestone 14 (§15.3) is parked. Version 2 lets the bot fill several decks in different languages (to start with: `Spanish`, `Portuguese`, `British English`). Which decks, which note type and language each one uses, and what goes in each field are chosen by the user in Telegram with `/setup`, not in `.env`. Each managed deck gets its own topic in the bot chat, and words sent there go to that deck (§16.3).

### 16.1 What the user's Anki looks like today (checked 2026-12-17)

| Deck | Note type | Fields | What the notes hold |
|---|---|---|---|
| Spanish | Picture Words | Word, Translation, Pronunciation, Picture, Gender… | word, English, audio, picture |
| Portuguese | Picture Words | same | word (with audio inline), English |
| British English | Basic-a2609 | Front, Back | word on Front, only `[sound:…]` on Back |

So the decks really do differ: English has no translation and keeps its audio on the back. Nothing about this may be hardcoded; it all comes from `/setup`.

### 16.2 Configuration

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
    - Later: `comment` (§19.3), and `definition` and `synonyms` for English (§20.2).
    - none: the field is left alone.

    A field may hold several roles, joined with a space. For example, English `Back` = `audio` + `picture`.
  - `translate_to`: the target language when a field has the `translation` role (default `en`).
  - `forvo_country`: the preferred speaker country, or none for "best rated".
  - `thread_id`: the deck's topic in the bot chat (§16.3).
  - The word fields to search for duplicates: the target note type's `word` field, plus the first field of every other note type used in the deck.
- A step whose role no field has is skipped entirely. No audio field means no Forvo request, and no picture field means no image search and no picker. In that case the bot asks for a plain **Add** / **Cancel** before adding, because the picture tap is no longer there to serve as approval. (From milestone 17, it adds without asking when there is nothing to approve, §17.3.)
- **Upgrade path.** If the `decks` table is empty but the old `ANKI_DECK`/`FIELD_*` variables are set, create one deck row from them at startup, with no topic. Until `/setup` → **Edit** gives it a topic, words go straight to that deck, so the running bot keeps working. If there are no decks at all, answer every word with "Run /setup first".

### 16.3 Deck topics

Each managed deck has its own **topic** in the private chat with the bot. Where a word is sent decides its deck. There are no language prefixes and no language detection.

- Uses Telegram's topics in private chats (Bot API 9.3 and later). The bot creates and edits them with `createForumTopic` and `editForumTopic`.
- **Topics are created only by `/setup`**, one for each deck the user chooses to manage. Other Anki decks get no topic.
- The topic name is the deck's flag and name, e.g. `🇪🇸 Spanish`. Its first message is a pinned summary of the deck's settings.
- A topic the user created themselves is not linked to any deck. A word sent there gets "This topic isn't linked to a deck. Run /setup to add one."
- Topic mode is switched on by the bot itself with `setMySettings` (Bot API 10.5): topics on, and users not allowed to create or delete them. If that fails, the user does it in @BotFather. python-telegram-bot 22.8 has no method for it, so it goes through `do_api_request`.
- A topic in a private chat cannot be closed, only deleted (`deleteForumTopic`).
- **📥 Inbox.** A topic the bot creates with the first `/setup`, for words without a deck and for general notices.
  - There is no usable general chat: the "All" view in the user's Telegram app is only a list of every message, and text typed there goes to an existing topic (tried on 2026-12-18).
  - A message that does arrive without a topic is treated as sent to the Inbox.
  - If the Inbox was deleted, the bot creates it again when it needs it.
  - A word typed in "All" may land in any deck's topic, which the bot cannot detect. The README says to open the topic first.
- **Tried on the real bot, 2026-12-18:**
  - Albums, audio albums, buttons, `ForceReply`, pinning, editing, deleting and renaming all work inside a topic.
  - An ordinary message in a topic has a `reply_to_message` pointing at the topic's creation message (`forum_topic_created` is set). Treat it as no reply.
  - Sending to a deleted topic fails with `BadRequest: Message thread not found`.

### 16.4 `/setup` (Telegram)

`/setup` works in any topic. Sent inside a deck's topic, it opens that deck's **Edit** directly. It shows the managed decks, each with **Edit** and **Remove**, and a **➕ Add a deck** button.

**➕ Add a deck** is a guided conversation with inline buttons:

1. **Deck.** Buttons for the Anki decks (`deckNames`) not yet managed.
2. **Target note type** for new notes in this topic. Buttons for every Anki note type (`modelNames`). Those already used in the deck come first, with their note counts, but nothing is assumed: the user always chooses. What a card holds follows from this type's fields.
3. **Language** of the words in this deck. One button per supported language (`es`, `pt`, `en`). Nothing is preselected and nothing is guessed from the deck name: the user always chooses.
4. **Fields.** For each field of the note type (`modelFieldNames`), toggle buttons for the roles.
   - The bot preselects roles from the field names (Word/Front/Expression → word; Translation/Meaning → translation; Pronunciation/Audio/Sound → audio; Picture/Image → picture).
   - It also preselects from what existing notes contain: a field that only holds `[sound:…]` → audio.
   - Exactly one field must have `word`.
5. **Translate to** (only if a field has `translation`): language buttons.
6. **Speaker country** (only if a field has `audio`): **Best rated**, plus the common countries for that language:
   - es: Argentina, Spain, Mexico…
   - pt: Brazil, Portugal
   - en: United Kingdom, United States…
7. **Summary**, then **Save** / **Cancel**. Nothing changes until Save. On Save, the bot creates the deck's topic, pins the summary there, and replies with a link to it (`https://t.me/<bot_username>/<thread_id>`).

**Edit** goes through the same steps with the current choices preselected. On Save, it updates the pinned summary, and renames the topic if the flag changed.

Changing the note type in **Edit** starts the fields again.

**Remove** asks for confirmation, saying that the topic and all its messages will be deleted and how many waiting words will be cancelled. Then the deck row and the topic are deleted. Notes already approved are still added, and Anki is not touched.

**Checks:**
- At startup and before each add, check that each managed deck, note type and field still exists. If one is gone, the bot says so in the Inbox and asks the user to run `/setup` → **Edit**. Jobs for other decks carry on.
- If the bot can't send to a topic because the topic was deleted, it marks the deck "topic missing" and says so in the Inbox. **Edit** → Save creates a new topic.
- A job stores a copy of its deck's settings when it is created, so a `/setup` in the middle does not change jobs already in progress.

### 16.5 Choosing the deck for a word

1. **In a deck's topic:** use that deck.
2. **In the Inbox** (§16.3): the bot replies "Which deck is 'casa' for?", with one button per managed deck (`🇪🇸 Spanish`, `🇵🇹 Portuguese`, …) and **Cancel**.
   - On a tap (callback `deck:<job>:<deck_id>`), the bot **moves the word into that deck's topic**: it posts the user's original text there, and the job runs in that topic from then on.
   - The question in the Inbox is edited to "→ 🇪🇸 Spanish", with a link to the topic.
   - With exactly one managed deck, the bot skips the question and moves the word straight away.
   - Each message sent in the Inbox gets its own question, so several can wait at once.
   - A list (§19.1) gets the usual one reply, then **a question per word**, each quoting its line, so the words can go to different decks (the user's choice, 2026-12-23). If Telegram's limit on messages stops a long list, the retry loop asks the rest. With exactly one managed deck, the list moves as a whole, as one message.
   - If the deck's topic turns out to be deleted, the bot says so, marks the deck as without a topic, and asks again.
3. **In a topic not linked to a deck:** the message from §16.3.
4. **No managed decks:** "Run /setup first".

**Where messages go:**
- The new state `AWAITING_DECK` holds a job while the bot waits for that tap. It survives restarts like the other states.
- Each job stores its `chat_id` and `thread_id`. Every message for that job goes to its topic: albums, pickers, prompts, retry notices, and resumes after a restart.
- Replies (the §13 and §14 prompts, and the reply-to-picker shortcut) are matched by message id as before, so they also work inside topics.
- A picture or GIF sent without a reply (§15.1) is matched only to words waiting in the same topic.
- `/queue` inside a topic lists that deck's jobs; in the Inbox it lists all jobs, grouped by deck.
- `/speakers` works in any topic.

**No language check:** the bot does not warn when a word looks like another language. Naming the source language gives DeepL better single-word translations, and it then has nothing to detect.

### 16.6 Per-language rules

- **Articles** removed for the lookup form:
  - `es`: el la los las un una unos unas lo
  - `pt`: o a os as um uma uns umas
  - `en`: the a an, plus `to` before a verb ("to miss" → "miss")
- **Verb rule** for GIFs (§15.3): `pt` infinitives end in `-ar`, `-er`, `-ir` or `-or`; in `en`, the word was sent with `to`.
- **Forvo:** the language code in the URL comes from the deck's language.
- **DeepL:** the source is the deck's language and the target is `translate_to`. Note that DeepL's target codes differ: `EN-US`/`EN-GB`, `PT-BR`/`PT-PT`. **VERIFY** the current list.
- **Duplicate check:** whole words only, in all note types of the deck. On 2026-12-18 the substring search for `cat` in British English matched 41 notes, and the whole-word search matched 1.
- **Picture search:** the word itself for `en`, otherwise its translation in the deck's target language (from milestone 22; before, always English). A word without a translation is searched in English, even if no field shows it.

### 16.7 Milestones

15. **Deck settings inside the code** (done 2026-12-18).
    - Add a `DeckConfig` type and the `decks` table, created from the old `.env` variables.
    - Change the pipeline so the field roles decide what is fetched and filled: skip Forvo, pictures or DeepL when no field needs them.
    - Add the plain Add/Cancel step for decks without pictures, and the per-language articles.
    - Nothing changes for the user yet. The existing tests are rewritten around `DeckConfig`.
16. **`/setup` and deck topics** (done 2026-12-18; also sends every job message to its own topic), as in §16.3–16.4: Add, Edit and Remove, topic creation with the pinned summary, and the startup and pre-add checks. Settle the VERIFY items in §16.3 first. Update the README and `.env.example`: deck settings are removed from `.env`, and the README gets the @BotFather topics step.
17. **One word at a time** (done 2026-12-22), as in §17.
18. **The choice message** (done 2026-12-22), as in §18.
19. **Lists and the message format** (`:` and comments) (done 2026-12-22), as in §19.
20. **Definitions and synonyms for English** (done 2026-12-23), as in §20.
21. **Several decks, one topic each** (done 2026-12-23), as in §16.5:
    - topic → deck;
    - the "which deck?" question in the Inbox, and moving the word to the chosen topic;
    - every job message sent to its own topic, including after a restart;
    - `/queue` per topic.

    Test with the three real decks: a Spanish word, a Portuguese word, an English word that goes to Front/Back with audio only, and one word sent in the Inbox.
22. **Ukrainian translations** (done 2026-12-23), as in §21.
23. **End-to-end check** (done 2026-12-23; the restart only in a scripted rehearsal, the rest also in Telegram) against the container, as in milestone 10, across all three topics. Include a deck translated into Ukrainian, a list of words that goes through the queue, a word with `:` and a comment, `::`, selecting a picture then Add, Cancel, a word added without asking, the Inbox question, More pictures, Search for…, choosing the audio, `/speakers`, and a restart while words wait in a topic.

## 17. One word at a time (milestone 17)

When many words arrive at once, their albums and choice messages pile up and it is easy to get lost. From this milestone, each topic shows **one word at a time**: the next word's messages are sent only after the current one is saved. Lists of words (§19.1) depend on this.

### 17.1 The queue

- There is one queue per topic, that is, per deck (`chat_id` + `thread_id`). The old deck without a topic has one queue for the chat. Words wait in the order they were sent. In a list, they wait in line order.
- The **current word** of a topic is the one whose messages are out and waiting for the user: state `AWAITING_CHOICE` (choice message) or `CONFIRM_DUPLICATE` (the duplicate question). There is at most one current word per topic.
- **Saved** means the user made the choice: tapping **Add** (§18) moves the job to `READY`. The next word comes straight away, **without waiting for Anki**. Notes for a closed Anki are added in the background as today, so a closed Anki never holds up the queue.
- The current word also ends when it is cancelled (button or `/cancel`) or fails.
- `CONFIRM_DUPLICATE_READY` (a duplicate found while adding, after the choice) does not hold up the queue. That question is sent whenever it comes up, as today.

### 17.2 Fetching ahead

- Each topic fetches at most **3 words ahead**: the current word plus up to 3 in `RECEIVED` (being fetched) or `ENRICHED` (fetched, waiting for their turn). The rest stay in `RECEIVED`, untouched, until a place frees up.
- This keeps the next word instant without using up the Forvo daily limit, or filling the disk, for a 40-word list that might be cancelled.
- The duplicate check runs when a word's **turn** comes (`check_before_picker`), not when it is fetched, so it sees notes added in the meantime. A duplicate question is that word's turn.
- If fetching fails (DeepL error, something unexpected), the error reply is sent straight away as today, and the word leaves the queue.

### 17.3 Adding without asking

When there is **nothing to approve**, the word is added straight away without taking a turn: no choice message, just the "✅ Added" reply. Nothing to approve means all of these:

- the deck has no `picture` or `audio` field (and, from §20, no `definition` or `synonyms` field);
- the translation was typed by the user, or the deck has no `translation` field;
- the word has no warnings (for example a comment that this deck has no field for, §19.3).

If DeepL supplied the translation, the plain **Add** / **Cancel** still comes, because that is the only chance to catch a bad translation. The duplicate check still runs either way, and its question takes a turn in the queue like any other.

This changes how a deck without pictures works today: it always asked.

### 17.4 In Telegram

- The choice message ends with `📥 3 more waiting` when other words in the topic are queued behind it (fetched or not). With none, the line is left out.
- When new words join the queue, the current choice message is edited once per incoming message to update the count.
- `/queue` shows the words in each topic in order: the current one, then the waiting ones numbered.

### 17.5 Behind the scenes

- One function, `advance(chat_id, thread_id)`, decides what happens next in a topic: start fetching up to 3 ahead, and send the next word if there is no current one. It runs after a word is created, fetched, chosen, cancelled, failed or answered on a duplicate, at startup, and on each retry tick.
- An `asyncio.Lock` per topic stops two calls from sending two words at once.
- The 60 s retry loop resends a choice message only for the word whose turn it is, never for words behind it.
- After a restart, `resume` calls `advance` for every topic with unfinished jobs.
- No database migration: jobs already store `chat_id`, `thread_id` and an increasing `id`.
- A word that cannot be shown for a reason other than Telegram (a bug, missing media) fails with a message, so it never holds up the words behind it. The same goes for a fetch task that crashes.
- On shutdown, the background fetches are cancelled before the HTTP client closes. Their words stay `RECEIVED` and are fetched again after the restart.

### 17.6 Milestone

17. **One word at a time.**
    - `bot.py`, `pipeline.py`: `advance`, the per-topic lock, fetching 3 ahead, the retry loop and `resume` going through `advance`, and adding without asking (§17.3).
    - `store.py`: queries for a topic's current word, the words fetched ahead, and the count waiting.
    - `views.py`: the `📥 N more waiting` line. `/queue` in order.
    - Tests: five words sent quickly show one choice message; the next comes after Add, after Cancel, after `/cancel`, after a fetch failure, and after a duplicate answer; never more than 3 fetched ahead; a closed Anki does not hold up the queue; two topics run side by side; a restart with words waiting; the retry loop does not send a word out of turn; a typed translation in a two-field deck is added without asking, a DeepL one asks.
    - README: one word at a time, and adding without asking.

    Telegram test: send 6 words quickly in one topic, go through them with Add, Cancel and a duplicate; close Anki halfway and check the queue keeps going; send `gato = cat` to a deck with only word and translation fields.

## 18. The choice message (milestone 18)

A cleaner choice message, where tapping a picture only **selects** it and **✅ Add** adds the note. This replaces the approval rule in §2, §13, §14.2 and §15.1: a picture tap, Skip or your own picture no longer add the note by themselves.

### 18.1 Layout

```
la alacena, la despensa → pantry (DeepL)
💬 in the kitchen
🔊 alacena: ✓ 1 · usuario 🇪🇸
🔊 despensa: ✓ 2 · otro 🇦🇷
🖼 No picture
📥 3 more waiting

[🔍 alacena: other word…]
[✓ 1 usuario 🇪🇸][2 …][3 …]
[🔄 More audio][🚫 No audio]
[🔍 despensa: other word…]
[✓ 1 …][2 …]
[🔄 More audio][🚫 No audio]
[ 1 ][ 2 ][ 3 ][ 4 ][✓ No picture]
[🔄 More][🔍 Search][📎 My own]
[✅ Add][✖️ Cancel]
```

**Text:**
- The first line is the word in bold, `→` the translation, and its source in italics. With no translation field, just the word.
- `• la alacena → lookup alacena` lines only appear for terms where an article was removed.
- `💬` the comment (§19.3), then any `⚠️` warnings.
- One `🔊` line per term, as today.
- One `🖼` line for the selected picture: `No picture`, `2`, `2 (earlier batch)` once More has replaced the buttons, or `Your picture`. Then `Searched: …` after a search.
- `📥 N more waiting` (§17.4).
- The "🖼 Pick a picture:" and "Add this note?" lines are gone.

**Buttons:**
- **No buttons that do nothing.** The `🖼 Pictures` and `🔊 <term>` label buttons are removed. With one term, the audio rows have no header and keep `🔍 Other word…` in their action row. With several terms, each term's rows start with `🔍 <term>: other word…`, which replaces that term's `🔍 Other word…` button. The old `noop` handler stays for old messages.
- **Pictures:** `[1]`–`[4]` and `[No picture]` in one row. Exactly one has `✓`: **No picture** by default. A tap moves the `✓` and edits the message, like the audio ticks. With no candidates, the row is just `[✓ No picture]`.
- `[🔄 More][🔍 Search][📎 My own]`: the same actions as today (§13, §15.1), shorter labels.
- `[✅ Add][✖️ Cancel]` at the bottom, for **every** deck. Add is the one approval: the selected picture and the ticked audio go into the note. Cancel cancels the word (§17.1).
- A deck without pictures has the same message without the picture rows.

### 18.2 Selecting a picture

- `pick:<job>:<batch>:<n>` now only selects. `skip:<job>` selects No picture. Both edit the choice message and keep the job in `AWAITING_CHOICE`.
- The selection stays when **More** or **Search** brings new pictures. If it is from an earlier batch, no button has the `✓` and the `🖼` line says `(earlier batch)`. Tapping a new picture or **No picture** replaces it.
- **📎 My own:** sending a GIF, photo or video saves it and selects it (`🖼 Your picture`, button `✓ My own`). It no longer adds the note. Sending another replaces it.
- **Add** runs today's `choose`/`choose_own` with the selection: the picture is compressed, the job moves to `READY`, and §17 sends the next word.
- **Old messages** from before the upgrade: a tap on their `[1]`–`[4]` or Skip selects, and the user then taps Add. Nothing breaks.

### 18.3 Cleaning up

Once a word is saved, cancelled or failed, its messages are deleted: the audio albums, the picture album, the choice message and any prompts. What stays is the user's own message and one line:

- `✅ Added: gato → cat`, plus a `⚠️` line only for something left out (for example no recording found);
- `⏳ gato → cat: waiting for Anki`, edited to the ✅ line once added;
- `🚫 Cancelled: gato`;
- or the error, for a failure.

Details:
- Every message id the bot sends for a job is stored, in a new column `message_ids_json` (through `ADDED_COLUMNS`). Back up the database first, as for milestones 15 and 16.
- Delete them with `deleteMessages` (up to 100 at once). Bots can only delete messages from the last 48 hours. If Telegram refuses, remove the buttons and leave the messages. **VERIFY** the limit for bots in private chats.
- The duplicate question is deleted too, once answered.

### 18.4 Milestone

18. **The choice message.**
    - `views.py`: the layout in §18.1, and the one-line summaries in §18.3.
    - `store.py`: the selected picture (`picture_choice`: batch and number, `none` or `own`) and `message_ids_json`, through `ADDED_COLUMNS`.
    - `bot.py`, `pipeline.py`: selecting with `pick`/`skip`/your own file, Add as the one approval, Cancel for every deck, deleting the messages, and old buttons working as in §18.2.
    - Tests: the default `✓ No picture`; selecting, then More, then Add with the earlier selection; your own picture selected, replaced, then added; Add with the ticked audio; Cancel; no `noop` buttons in a new message; several terms; the summaries; messages deleted, and Telegram refusing a delete; a job from before the upgrade.
    - README and §1, §2, §4: Add is the approval.

    Telegram test: a word with two terms; select a picture, tap More, add it; select your own GIF; cancel a word; a word in a deck without pictures. Check the chat only keeps the one-line summaries.

## 19. Lists and the message format (milestone 19)

A message can hold several words, one per line. Each line can have a translation after `=` or `:`, and a comment after a second separator. Both are optional.

### 19.1 A list of words

- Each non-blank line is one word, read with the rules in §3 and §19.2–19.3. It becomes its own job, exactly as if sent alone, and §17 queues them in line order.
- Blank lines are ignored. A line that repeats an earlier one exactly (after trimming) is left out.
- A line that cannot be read does not stop the others.
- **At most 50 words** per message. Blank lines and unreadable lines do not count. The words after the 50th are not queued.
- A message with more than one line gets a single reply, with only the parts that apply:

  ```
  📥 12 words queued.
  ⚠️ Couldn't read line 4: = cat
  ⚠️ Only the first 50 words were queued. The rest starts at line 57:
  la despensa = pantry
  Send the rest again from there.
  ```

  The break-off line is in bold, and the reply quotes it in the user's message (`ReplyParameters.quote`), so tapping the quote jumps to it. A single-line message gets no such reply.
- Each job stores **its own line** as `raw_text` (the `Job` reads `raw_text` again on every load), and its line number. Its messages reply to the list message, quoting that line. If Telegram refuses the quote, reply without it. **VERIFY** that a quote must match the text exactly, and what happens with long lines.
- The comma still separates the terms of one word (`la alacena, la despensa`); only a new line separates words.

### 19.2 Separator

Each line uses one kind of separator: `=` if the line contains one, otherwise `:`. The first separator ends the word and the second ends the translation (§19.3). Everything after the second, including more separators, is the comment.

| Line | Word | Translation |
|---|---|---|
| `el gato = cat` | el gato | cat |
| `el gato: cat` | el gato | cat |
| `gato` | gato | DeepL |
| `gato:` | gato | DeepL, same as `gato =` |
| `son las 3:00 = it's three` | son las 3:00 | it's three |
| `son las 3:00 =` | son las 3:00 | DeepL |
| `el gato = cat: the animal` | el gato | cat: the animal |
| `: cat` | rejected with the help text | |

`=` wins, rather than whichever comes first, because:
- A colon can be part of a phrase (`3:00`) or a translation, while `=` almost never is. A trailing `=` lets the user send such a phrase without a translation, and `=` keeps colons in the translation as text.
- Messages with one `=` parse exactly as before. This matters for saved jobs too, which are parsed again on load. Only a waiting job with a `:` and no `=`, or with two `=`, could change during the upgrade.

Accepted downside: `gato: cat = feline` gives the word `gato: cat`.

### 19.3 Comment

Full format of a line: `<terms> [= <translation> [= <comment>]]`, or the same with `:`.

The comment is what follows the **second** separator. With no translation, the two separators are doubled: `gato :: you love them`. Parentheses are always ordinary text, because they are often part of a translation (`How are you? (formal)`).

| Line | Word | Translation | Comment |
|---|---|---|---|
| `el gato = cat = informal` | el gato | cat | informal |
| `el gato: cat: informal` | el gato | cat | informal |
| `gato :: you love them` | gato | DeepL | you love them |
| `gato == you love them` | gato | DeepL | you love them |
| `gato : : you love them` | gato | DeepL | you love them |
| `el gato: cat: the animal` | el gato | cat | the animal |
| `el gato = cat: the animal` | el gato | cat: the animal | |
| `son las 3:00 = it's three = on the clock` | son las 3:00 | it's three | on the clock |
| `gato = cat = note: a = b` | gato | cat | note: a = b |
| `¿Cómo está (usted)? = How are you? (formal)` | ¿Cómo está (usted)? | How are you? (formal) | |
| `gato = cat =` | gato | cat | |
| `:: you love them` | rejected with the help text | | |

- To put a colon in the translation and still add a comment, use `=`: `gato = cat: the animal = you love them`.
- The comment is not sent to DeepL, Forvo or the picture search, and is not part of the duplicate check.
- The choice message (`💬`, §18.1) and the "Added" line show it.
- A new field role, `comment`, says which field takes it. In the user's Picture Words type that is `Gender, Personal Connection, Extra Info (Back side)`.
- **A deck without the role:** the comment is left out, and the choice message warns `⚠️ This deck has no comment field: "you love them" is left out`. The warning means there is something to see, so the word is not added without asking (§17.3).

**Turning it on:** `/setup` → **Edit** → Fields, once per deck. Waiting jobs are safe, because each keeps its own copy of the deck's settings.

### 19.4 Milestone

19. **Lists and the message format.**

    Lists:
    - `bot.py`: split the message into lines, number them, drop blank and repeated lines, stop at 50 words, create one job per line, and send the one reply in §19.1. The rest of the bot works per job and does not change.
    - `store.py`: the line number, in a new column through `ADDED_COLUMNS`. `raw_text` is the line.
    - `bot.py`: `place(job)` quotes the job's line in the list message.
    - Tests: blank and repeated lines; an unreadable line among good ones; exactly 50 and 51 words; 50 words with blank lines between them; the reply; a reloaded job reads its own line; a single-line message behaves as before.

    Separator and comment:
    - `parser.py`: the rules in §19.2–19.3 in `parse_entry`, the only place that splits a line, and `Entry.comment`. Update the docstring, the `Entry.word` comment and `HELP_TEXT`, with examples of `:`, a comment, `::` and a list.
    - `decks.py`: add `comment` to `ROLES`. `from_settings` reads a `field_<role>` setting for every role, so it must skip this one.
    - `setup.py`: the role's label, and preselection by field name (comment, note, extra, info, hint, personal). Five role buttons per field are too many for one row, so use two rows and lower the limit on fields shown to stay under 100 buttons.
    - `pipeline.py` and `views.py`: write the comment in `note_fields` (HTML-escaped), show it, and the warning for a deck without the role.
    - Tests: the tables in §19.2 and §19.3, spacing variants (`gato:cat`, `gato : cat`, `gato ::x`), several terms with `:`, the note's fields, escaping, a job reloaded from the database, `/setup` preselection, the warning, and the upgrade from the old `.env` settings.
    - README and §3: the format, lists, `::`, and how to turn the comment on. The "Resend it with the English" hint keeps suggesting `=`.

    No other database migration is needed: the roles are stored as JSON and the comment comes from `raw_text`.

    Telegram test: a 10-line list mixing `=`, `:`, `::` and an unreadable line; a 55-line list; turn the comment role on for Spanish and send `el gato: cat: informal`; send a comment to a deck without the role.

## 20. Definitions and synonyms for English (milestone 20)

English decks can get a definition and synonyms from Wiktionary. Spanish and Portuguese are left for later (§25). No paid service and no AI.

### 20.1 Source (checked 2026-12-19)

`GET https://freedictionaryapi.com/api/v1/entries/en/<word>` serves Wiktionary entries as JSON. No key, 1,000 requests per hour per IP address. The answer is `entries[]` (one per part of speech and origin), each with `senses[]` (`definition`, `tags`, `examples`, `synonyms`, `subsenses`) and its own `synonyms`.

| Seen in the answers | What the bot does |
|---|---|
| An unknown word is HTTP 200 with no entries | Treat it as "not found" |
| `Run` finds nothing, `run` does | Try the word as typed, then in lower case |
| `cupboard` starts with two obsolete senses | Drop senses tagged `obsolete`, `archaic`, `dated` or `rare`, unless nothing else is left |
| `miss` has 28 senses, and "feel the absence of" is the 6th | Show 4 at a time, with **More meanings** |
| `went` is only "simple past of go"; `colour` is only "standard spelling of color" | If every sense left only points to another word, look that word up too, once. Read the target from the text, because `colour` has no tag for it |
| `MA` is only short forms of different things | Do not follow any: show the list itself |
| `run` lists `run` as its own synonym | Drop the word itself and repeats |
| `miss` has no synonyms on any of its main senses | Leave the synonyms empty; never invent them |
| Some synonyms are page links: `offspring and Thesaurus:son` | Drop the `Thesaurus:` part, and other leftovers of wiki markup |
| `run` has over 100 meanings | Show at most 48, each shortened more as more are shown, to fit Telegram's limits |

Phrases work: `give up`, `look forward to` and `take the mickey` were all found.

### 20.2 Field roles

Two new roles, `definition` and `synonyms`, offered in `/setup` only when the deck's language is English. If no field has either, there is no lookup. They may share a field with other roles, e.g. `Back` = `audio` + `definition` + `synonyms`. In such a field these two start on a new line (`<br>`) instead of after a space.

### 20.3 In Telegram

The choice message gets a 📖 part between the audio and the picture:

```
📖 miss
✓ 1 · verb · To fail to hit, catch, grasp, etc.
2 · verb · To avoid hitting.
3 · verb · To fail to achieve or attain.
4 · verb · To fail to experience, attend…
Synonyms: none
```

- **[1] [2] [3] [4]** tick or untick a meaning. Several can be ticked, and with none ticked the note gets no definition. The first starts ticked, skipping a heading over a group of meanings (`Terms relating to animals.`, or one ending in `:`).
- **🔄 More meanings** adds the next 4, keeping the ticks. Shown only if there are more.
- **📖 Other word…** asks for another word to look up, as for the audio (§14.2). It has 📖 rather than 🔍 because the audio's own **🔍 Other word…** can be in the same message.
- **🚫 No synonyms** leaves them out. Tapping it again brings them back.
- **Order:** Wiktionary's own, but a word sent with `to` shows verbs first, and one with `a`, `an` or `the` shows nouns first.
- **Synonyms** are at most 3 per ticked meaning. If no ticked meaning has any, the note gets up to 3 from the entry of the first one, without a number.
- **Text:** grammar labels such as `(transitive)` are removed. Labels that matter to a learner stay: region, `informal`, `slang`, `vulgar`. Long definitions are shortened in the message but not in the note.
- **Several terms** (`cupboard, closet`): only the first is looked up. Other word… covers the rest.
- A deck without pictures shows this with the same **Add** / **Cancel** (§18.1).

**If the lookup fails** or finds nothing, the message has a warning and the word can still be added. It never marks the job FAILED.

### 20.4 Several meanings in one note

All ticked meanings go into the **same note**, in the order shown, whatever order they were tapped in. There is no limit on how many.

- **One meaning:** plain text, no number.
- **Two or more:** a numbered list, one per line (`<br>`), each with its part of speech. Synonyms use the same numbers, and a meaning without synonyms is left out of that list.

For example, `miss` with meanings 4 and 6 ticked is saved as:

```
1. (verb) To fail to experience, attend, partake, take advantage of, etc.
2. (verb) To become aware of the loss or absence of; to feel the want or need of…
```

The numbers in the note always start at 1. The choice message keeps Wiktionary's positions, so the buttons do not change while ticking.

**A meaning learned later:** sending the word again gives the usual duplicate question (§4.4), and **Add anyway** makes a second note with the newly ticked meanings. The bot does not change existing notes.

### 20.5 Changes

20. **Definitions and synonyms.**
    - New `dictionary.py`: the request, the rules in §20.1, and the ordering, kept apart from Telegram like `forvo.py` and `audio.py`.
    - `decks.py`, `setup.py`: the two roles, their labels, and preselection by name (`definition`; `synonym`). Today `meaning` preselects `translation`; keep that. With comments (§19) there are 7 roles, so the button rows and the limit on fields must allow for them.
    - `store.py`: one new column for the meanings found, the ticks and the synonyms switch, through `ADDED_COLUMNS`. Back up the database first, as for milestones 15 and 16.
    - `pipeline.py`: the lookup runs alongside the audio in `enrich`; `note_fields` writes the two roles, HTML-escaped.
    - `views.py`, `bot.py`: the 📖 part, its buttons, and the Other word… prompt with a new `kind` in `prompts`. Buttons carry the sense number, and late taps after adding are refused like the audio ones.
    - README: what it does, where the text comes from (Wiktionary, CC BY-SA 4.0), and how to turn it on.

    Tests use saved answers for `miss`, `cupboard`, `went`, `colour`, `run`, a phrase and an unknown word. Also: a timeout and HTTP 429, the ticks surviving a restart, one and several meanings (numbering, order, synonyms), shared fields, and that Spanish and Portuguese decks send no request.

    Telegram test: `to miss` (tick the 4th and 6th meanings), `cupboard`, `colour`, `take the mickey`, and a made-up word. Check the card on the computer and in AnkiDroid.

## 21. Ukrainian translations (milestone 22)

Words can be translated into Ukrainian, chosen per deck in `/setup` → **Translate to**. Ukrainian is only a language to translate *into*: no deck holds Ukrainian words, so Forvo, articles, flags and the speaker ratings do not change.

### 21.1 What already works (checked 2026-12-23)

- DeepL accepts the target code `UK` with the user's key: `el gato` → `кіт`, `a geladeira` → `холодильник`, `to miss` → `пропустити`.
- The deck's `translate_to` is stored as text, so there is no database migration.
- Pexafy understands Ukrainian: `кіт`, `шафа` and `холодильник` found the right things. Pixabay, the fallback, mostly does not (nothing for `кіт` or `шафа`).

### 21.2 Changes

22. **Ukrainian translations.**
    - `languages.py`: `("UK", "Ukrainian")` in `TARGETS`. `/setup` then offers it for every deck language, and the summary shows it.
    - `pipeline.py`, `_picture_query`: search for the translation as it is, whatever its language. The extra DeepL request for the English goes; it stays only for a word with no translation at all.
    - `bot.py`: "Resend it with the English" (when DeepL fails) becomes "with the translation".
    - Tests: `/setup` offers and saves Ukrainian; the picture search uses the translation; Cyrillic in the note.
    - README: the languages to translate into.

    Telegram test: set a deck to Ukrainian with `/setup` → **Edit**, then send `el gato`, `la alacena, la despensa` and `gato = кіт`. Check the pictures fit, and the card on the computer and in AnkiDroid.

A deck has one target language, as today. Words already added keep their old translation, and words already waiting keep the deck's settings from when they were sent.

## 22. Pictures searched in English (milestone 24)

Discussed 2026-12-24. Today pictures are searched with the card's translation, so a deck translated into Ukrainian searches in Ukrainian, which Pixabay mostly does not understand (§21.1). This reverses the `_picture_query` choice of §21.2.

24. **Pictures in English.**
    - `pipeline.py`, `_picture_query`: English decks search the word itself and decks translated into English search the translation, both as today. Any other target gets one extra DeepL request for the English, used only for the search. The card keeps its own translation.
    - If that request fails, search with the translation and show a warning; the word does not fail.
    - A translation the user gave steers the English: `banco = лавка` must find benches, not banks. So that translation itself is translated into English, with the word as DeepL's `context`. Checked 2026-12-25: `banco` with the context `лавка` is still "bank", but `лавка` is "bench"; with the word as context `сумувати` (`echar de menos`) is "to miss" rather than "to be sad".
    - 🔍 Search keeps searching exactly what the user types.
    - Tests: which text is searched for each kind of deck, the failure, and that the note's translation does not change. README: the search language.

    Telegram test, on a deck translated into Ukrainian: `el gato`, `la alacena`, `banco = лавка`.

## 23. Changing the current word (milestone 25)

Discussed 2026-12-24. For a typo (`lagra` → `largo`) or a form that should be the base form (`llevando` → `llevar`). Only the word waiting for its choice now; notes already in Anki are not touched (§25).

25. **Edit word.**
    - **✏️ Edit word** in the choice message asks for the new word with a reply prompt, like 🔍 Search.
    - The bot then fetches everything again (translation, audio, meanings, pictures) and repeats the duplicate check. The old album, tracks, ticks and selected picture go. The word keeps its place in the queue, and its comment stays.
    - **→ llevar**: a one-tap button when Wiktionary says the word is only a form of another. Checked 2026-12-24: freedictionaryapi.com answers "gerund of llevar" for `llevando` and "gerund of levar" for `levando`. `dictionary.py` asks only for English today, so the language goes into the URL. A failed lookup only means no button.
    - Typos get no suggestion; the user types the right word.
    - Settled 2026-12-25: the reply may use the full `word = translation = comment` form. A translation or comment the user gave before stays unless the reply gives another; one from DeepL is fetched again.
    - The base form button is only for an entry with one term, and not for spelling variants (`colour`). It drops the article: `las casas` becomes `casa`. The lookup gets 8 s at most. New column `base_form` in `jobs`.
    - Tests: the new word replaces everything, the comment and the place in the queue stay, a duplicate of the new word is asked about, `/cancel` while fetching, a restart, and the base form button.

    Telegram test: `lagra` → `largo`, `llevando` → **→ llevar**, `levando` in Portuguese.

## 24. More translations (milestone 26)

Discussed 2026-12-24. A word can mean several things: `sound` is `звук`, but as an adjective also `стійкий`.

### 24.1 What DeepL gives (checked 2026-12-24)

One translation per request, with no alternatives. A meaning passed as `context` changes the answer:

| Word | Context | Answer |
|---|---|---|
| sound | none | звук |
| sound | in good condition; healthy | здоровий |
| sound | adjective | звуковий (wrong sense) |
| sound | verb: to make a noise | звук (wrong, a noun) |
| banco | none | банк |
| banco | bench, seat for several people | лавка |

So the context should be a definition rather than a part of speech, and the answers still need the user's eye. `стійкий` never came up. Wiktionary has meanings in English for Spanish and Portuguese words too, but its own Ukrainian translations are too sparse to use (`sound`: only two of the words; `cupboard`: none).

### 24.2 Changes

26. **More translations.**
    - **🌐 More translations** in the choice message: take the word's meanings from Wiktionary, ask DeepL once per meaning with the meaning as `context`, a few at a time, and show the different answers to tick. Nothing extra is requested until the tap.
    - Several can be ticked; the note gets them joined with `, `, as in `звук, здоровий`.
    - Ticking does not change the pictures by itself; see "Several pictures" in §25.
    - Tests: repeats merged, ticks surviving a restart, no meanings found, a DeepL failure on one of them.

    Settled 2026-12-25:
    - The translation the card has, whether DeepL's or the user's, is the first option and stays ticked; the last tick cannot be removed. Each answer is shown with the meaning it came from.
    - Meanings that are only grammar ("plural of …") are not asked, and an article picks the part of speech: `to sound` asks only the verbs, `el largo` only the nouns. At most 24 meanings and 10 options. New column `translations_json` in `jobs`.
    - Every deck uses DeepL, also Spanish or Portuguese into English, where it misses some meanings that Wiktionary states outright (`largo`: "length").

    Typing one's own translation in the choice message, open until 2026-12-28, is settled in §26.

    Telegram test: `sound`, `banco`, `largo`.

## 25. Ideas for later versions

- **Finding incomplete cards:** a command that queues the words of cards without audio or pictures, to update them one by one (§28).
- **Definitions for Spanish and Portuguese:** Wiktionary through the same service explains these words in English, which mostly repeats the translation. For definitions in the language itself, rae-api.com (unofficial; 100 requests a day, 5,000 with a free key) works for Spanish words, but it had neither phrase tried. Dicionário Aberto works for Portuguese but is dated (no `geladeira`). An AI model could pick the meaning and simplify the wording, for a small cost.

## 26. Editing the whole line (milestone 27)

Discussed 2026-12-28. **✏️ Edit** (was ✏️ Edit word, §23) replaces the word's whole line, so it is also how to type one's own translation.

27. **Edit replaces the line** (done 2026-12-28).
    - The prompt shows the current line as monospace text, which Telegram copies when tapped: `el gato: cat`. A button cannot both copy and tell the bot about the tap, so copying is a second tap.
    - The line uses `:`, or `=` when the colon would be read differently (a colon in the word or translation).
    - The reply is the whole truth, unlike §23: without a translation DeepL is asked again, and without a comment there is none. `el gato: cat, kitty` adds a translation.
    - **Another word:** everything is fetched again, as in §23. A pasted translation counts as the user's.
    - **The same word:** the job stays in its choice. The audio, meanings and selected picture stay. New pictures are searched only if the English to search for changed; English decks search the word, so theirs stay. If DeepL fails, nothing changes.
    - **→ llevar** changes only the word: the user's own translation and comment stay.
    - Tests: the line for every combination, each kind of reply, what is kept for the same word, a DeepL failure, `/cancel` during the translation.

    Telegram test: `el gato` → tap the line, paste, `el gato: kitty`; then `el gato`; `lagra` → `largo`; a comment added and removed.

## 27. Several pictures (milestone 28)

Discussed 2026-12-28, for a word with several translations (§24). The pictures are not tied to a translation.

28. **Several pictures** (done 2026-12-28).
    - `[1]`–`[4]` tick and untick, up to 4 pictures per card. The `🖼` line lists them in the order ticked, which is the card's order.
    - The ticks stay when **More** or **Search** brings new pictures. A selected picture that is no longer shown gets its own button to untick it: `✓ 2 (earlier)`.
    - **📎 My own** adds a file rather than replacing the last one, with a `✓ Yours` button for each. An album still counts as its first item only.
    - **No picture** unticks them all.
    - `picture_choice` is now a list; a single one from before is read as a list of one. `chosen_image` holds the file names separated by spaces.
    - In the note, one `<img>` after another: side by side if they fit, else below each other.

    Telegram test: `banco`, tick a picture, **🔍 Search** `bench`, tick another, untick and tick again, add one of your own, then **Add**. Check the card on the computer and in AnkiDroid.

## 28. Updating a card (milestone 29)

Discussed 2026-12-28. Until now the bot only added notes.

29. **Update card** (done 2026-12-28).
    - **Start:** the duplicate question gets **✏️ Update card**, or one button per card found. Exact matches come before phrases that contain the word. Only cards with the deck's note type.
    - **Everything starts as the card has it.** Its pictures and recordings are read from Anki (`retrieveMediaFile`), shown first as **Card 1**, … and ticked. No Forvo recording is ticked, and the new translation is offered unticked. A card without a translation (453 of 2,752 in `Spanish` have only pictures) stays without one unless the user ticks or types it.
    - **Edits are piece by piece** (`card.py`), because old cards have pictures in `Translation` and audio in `Word`. Only the ticked-off tag, the first line of the translation, or the added file changes; other text and formatting stay. A comment is added as a new line. Definitions and the word are not changed.
    - **Shrinking:** a kept picture is replaced by a smaller copy only above 1.5 times the size aimed at, since that size is not a hard limit: 90 KB for a still (60), 600 KB for an animation (400). An animation keeps its whole length.
    - **Is WebP safe for a GIF?** Checked 2026-12-28 on copies of 30 GIFs from the collection: all 29 that move converted, to about a tenth of the size, with transparency kept. What changes is the size (320 px) and the frame rate (12 per second at most). A conversion that fails, or is not smaller, leaves the original on the card. The original file always stays in Anki's media folder.
    - **New GIFs are not cut either** (asked for on 2026-12-28); only videos are, at 6 s. A clip still over 1 MB after both attempts gets a last one at 6 frames per second and quality 20 before it is refused.
    - **Saving** (`updateNoteFields`) keeps tags and review history. If the card changed in Anki after it was loaded, the bot asks to load it again rather than overwrite it. It reads the note back, because an open editor in Anki can undo the write. With Anki closed the update waits, like a new note.
    - **↩️ Undo** under `✅ Updated` restores the old fields, kept in the job (`card_json`), unless the card was edited since.
    - Files are never deleted from Anki; other cards may use them.
    - A web picture, or a file that is missing, is left alone with a warning.

    Telegram test: a card with one picture (add a second), one with a big GIF, a picture-only card, one with several recordings, a phrase that has several matches, **Undo**, and an edit in Anki between loading and saving.
