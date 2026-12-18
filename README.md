# Spanish → Anki Telegram bot

A private Telegram bot that turns a Spanish word into an Anki note. Send it a
word, and it:

1. translates it to English with DeepL, unless you gave the English yourself;
2. sends up to three Forvo recordings per term to listen to; tap the one you
   want (the first is ticked already), or **🔄 More audio**, **🚫 No audio**
   or **🔍 Other word…**. The bot learns which speakers you like from your
   picks and puts them first next time;
3. shows up to four pictures (Pexafy, then Pixabay) to choose from. If none
   fits, **🔄 More pictures** shows the next ones, and **🔍 Search for…** (or
   a reply to the picker) searches for your own words. You can also send your
   own GIF, photo or video (see below);
4. adds the note to Anki once you tap a picture or **Skip**.

If the word is already in the deck, it asks **Add anyway** / **Cancel** first.
If Anki is closed, the note waits in a queue and is added within a minute of
Anki opening.

## Sending words

One entry per message: `<spanish terms> [= <english>]`.

```
gato
el gato = cat
la alacena, la despensa = pantry
echar de menos
```

Commas separate terms; each gets its own pronunciation. A leading article is
kept in the note but ignored for lookups.

## Your own GIFs and pictures

While a word waits for a picture, send a GIF, photo or video to the chat, for
example from Telegram's GIF search. It is used as the picture, and the note is
added right away, like tapping a picture. If several words are waiting, reply
to the one you mean, or tap its **📎 Use my own** button first.

GIFs and videos become a small animated picture without sound: the first 6
seconds, at most 320 px. Files can be up to 20 MB, and stickers do not work.

## Commands

| Command | What it does |
|---|---|
| `/help` | Input format and commands |
| `/queue` | Jobs that are not added or cancelled yet, with their state and id |
| `/retry` | Try the notes that are waiting for Anki now, instead of within the next minute |
| `/cancel <id>` | Cancel a job (also clears a failed one from `/queue`) |
| `/speakers` | The Forvo speaker ratings, with ⭐ Promote, ⛔ Block and ↺ Reset buttons |

## Setup

You need Anki desktop, Podman (or Docker) and a Telegram account. The bot runs
in a container on the same PC as Anki and reaches AnkiConnect through the host
network. It opens no ports: it polls Telegram.

1. **AnkiConnect.** In Anki: *Tools → Add-ons → Get Add-ons…*, enter
   `2055492159`, then restart Anki. The deck (`Spanish` by default) and the
   note type (`Picture Words`, with the fields `Word`, `Translation`,
   `Pronunciation`, `Picture`) must already exist.
2. **Telegram bot.** Create one with [@BotFather](https://t.me/BotFather) and
   keep its token. Get your own numeric user ID, for example from
   [@userinfobot](https://t.me/userinfobot). The bot ignores everyone else.
3. **API keys.**
   - DeepL: [DeepL API Free](https://www.deepl.com/pro-api)
   - Forvo: [Forvo API](https://api.forvo.com/), Non-Profit plan (500 requests a day)
   - Pexafy: [pexafy.com](https://pexafy.com)
   - Pixabay: [pixabay.com/api/docs](https://pixabay.com/api/docs/)

   Forvo, Pexafy and Pixabay are optional: without them the notes get no
   audio or no pictures.
4. **Configuration.** `cp .env.example .env` and fill it in. The file stays on
   your PC and is passed to the container when it starts; it is never copied
   into the image.
5. **Build the image.**
   ```sh
   podman build -t anki-bot .
   ```
6. **Try it in the foreground.** Stop it with Ctrl+C.
   ```sh
   podman run --rm --network=host --env-file .env -e DATA_DIR=/data \
     -v anki-bot-data:/data anki-bot
   ```
   The log should say `Anki setup OK` (or that Anki is not reachable, if it is
   closed). Send the bot a word to check.
7. **Run it as a service.**
   ```sh
   mkdir -p ~/.config/containers/systemd
   cp deploy/anki-bot.container ~/.config/containers/systemd/
   # edit EnvironmentFile= in the copy if the project is not in ~/anki-telegram-bot
   systemctl --user daemon-reload
   systemctl --user start anki-bot
   ```
   Quadlet generates the service, so there is no `systemctl enable`: the
   `[Install]` section starts it at login. To keep it running while you are
   logged out, run `loginctl enable-linger $USER`. Anki still needs your
   desktop session, so notes wait in the queue until Anki is open.
8. **Day to day.**
   - Logs: `journalctl --user -u anki-bot -f`
   - After changing the code or `.env`: rebuild the image (step 5), then
     `systemctl --user restart anki-bot`

   With Docker instead of Podman, `docker compose up -d --build` does steps
   5–7 using `compose.yaml`.
9. **Local development** without the container:
   ```sh
   python -m venv .venv && .venv/bin/pip install -e '.[dev]'
   DATA_DIR=./data .venv/bin/python -m anki_bot
   .venv/bin/pytest
   ```
   Don't run the container and a local copy at the same time: Telegram lets
   only one of them poll.

## Good to know

- **Data.** Jobs live in SQLite at `$DATA_DIR/bot.db` and media files under
  `$DATA_DIR/media/`, which is the `anki-bot-data` volume in the container. A
  job's media folder is deleted once its note is added or cancelled.
- **Restarts.** Unfinished jobs carry on after a restart, and buttons on old
  messages keep working.
- **PC switched off.** Telegram keeps messages for the bot for about 24 hours,
  so words sent while the PC was off are processed when the bot starts. After
  more than 24 hours they are lost; send them again.
- **Forvo limit.** Each term uses one of the 500 daily requests. The summary
  warns past 450; the count resets at 22:00 UTC.
- **Duplicates.** A word counts as already present if a note's `Word` field in
  the deck contains it, so `gato` also matches `gatopardo`. The bot only asks;
  it never blocks.
