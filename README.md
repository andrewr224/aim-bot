# Words → Anki Telegram bot

A private Telegram bot that turns a word into an Anki note. It can fill several
decks in Spanish, Portuguese and English, each with its own topic in the chat.
Send a word in a deck's topic, and the bot does what that deck's cards need:

1. translates it with DeepL, unless you gave the translation yourself;
2. sends up to three Forvo recordings per term to listen to; tap the one you
   want (the first is ticked already), or **🔄 More audio**, **🚫 No audio**
   or **🔍 Other word…**. The bot learns which speakers you like from your
   picks and puts them first next time;
3. shows up to four pictures (Pexafy, then Pixabay), searched in English
   whatever the card is translated into. Tap the ones you
   want (✓), up to four, also from different searches; the card shows them in
   the order you ticked them. To start with there is none. If none fits, **🔄 More**
   shows the next ones, and **🔍 Search** (or a reply to the choice message)
   searches for exactly what you type. You can also send your own GIF, photo or
   video (see below);
4. for English words, can show their meanings and synonyms from Wiktionary (see
   below);
5. adds the note to Anki when you tap **✅ Add**, with the selected pictures
   and recordings. **✖️ Cancel** drops the word.

**🌐 More translations** is for a word with several meanings: it translates each
meaning Wiktionary lists and shows the different answers with the meaning they
came from. Tick as many as you want; the card gets them all, as in
`звук, здоровий`. Check them, since DeepL sometimes misses the meaning. The
pictures do not change; use **🔍 Search** for that.

**✏️ Edit** changes the word, its translation or its comment. The bot shows the
current line, as in `lagra: lag`; tap it to copy, paste it, correct it and send
it as the reply. Your line replaces everything: without a translation, DeepL
translates the word again, and without a comment the card gets none. A new word
is fetched from the start. For the same word the audio, meanings and selected
pictures stay, and new pictures are shown if the translation changed what to
search for. If Wiktionary says the word is only a form of another, as `llevando` is, a **→ llevar** button changes
it in one tap.

Once a word is added or cancelled, its recordings, pictures and buttons are
deleted, and one line stays: `✅ Added: gato → cat`.

If the word is already in the deck, it asks first: **✏️ Update card**, **Add
anyway** or **Cancel** (see below for updating).
If Anki is closed, the line says `⏳ … waiting for Anki`, and the note is added
within a minute of Anki opening.

## Decks

`/setup` adds, changes and removes decks. Anki must be open. For each deck you
choose:

- the **note type** new notes get (any note type in Anki);
- the **language** of its words;
- what goes in each **field**: the word, translation, audio, picture, several of
  them, or nothing. What no field needs is not looked up;
- the language to **translate to** (English, Spanish, Portuguese or Ukrainian)
  and the **speakers** to prefer, if the fields need them.

Saving creates the deck's topic and pins the settings there. The first time, it
also creates an **📥 Inbox**, for words you have not sorted yet and messages
about the bot itself. Open a topic before typing: text typed in Telegram's "All"
view lands in a topic that Telegram picks. Removing a deck deletes its topic, never anything in Anki.

## Sending words

Each word is `<terms> [= <translation> [= <comment>]]`, or the same with `:`.

```
gato
el gato = cat
el gato: cat: informal
gato :: you love them
la alacena, la despensa = pantry
echar de menos
```

- Commas separate terms; each gets its own pronunciation. A leading article
  (or the `to` of an English verb) is kept in the note but ignored for lookups.
- Without a translation, DeepL translates the word. For a comment without a
  translation, double the separator: `gato :: you love them`.
- If a line has an `=`, only `=` separates; otherwise `:` does. So use `=` when
  the word or translation has a colon: `son las 3:00 = it's three`.
- Parentheses are ordinary text: `How are you? (formal)` is all translation.

**Comments** go to the field with the Comment role. Turn it on once per deck in
`/setup` → **Edit** → fields. In a deck without one, the comment is left out
and the bot warns you.

**Lists.** Send several words in one message, one per line (up to 50). Blank
lines are skipped, repeats are left out, and a line the bot can't read does not
stop the others. The bot replies once with how many words it queued; if there
were more than 50, it says which line to send again from.

**One word at a time.** Send as many words as you like: each topic shows one
word at a time, and the next one comes as soon as you choose (it does not wait
for Anki). The choice message says how many more are waiting (`📥 3 more
waiting`), and the next three are fetched in the background so they appear
straight away. `/queue` shows the order.

**Nothing to choose?** In a deck with no picture, audio, definition or
synonyms field, a word whose translation you typed yourself (`gato = cat`) is added straight away, without
asking. If DeepL translated it, the bot still asks **Add** / **Cancel**, so you
can check the translation.

**The Inbox.** Not in the deck's topic? Send the word in
**📥 Inbox** and tap its deck. The bot posts it again in that deck's topic and
carries on there, leaving a link behind. A list gets a question for each word,
so its words can go to different decks. With only one deck, it does not ask.

## Definitions and synonyms (English)

Turn them on in `/setup` → **Edit** → fields, with the **Definition** and
**Synonyms** roles. They are offered only for decks with English words, and can
share a field with other roles.

The choice message then lists the word's meanings under 📖, the first one
ticked. Tap the numbers to tick or untick; every ticked meaning goes in the
note, numbered if there are several. **🔄 More meanings** shows the next four,
**📖 Other word…** looks up another word, and **🚫 No synonyms** leaves the
synonyms out. A word sent as `to miss` lists its verbs first, and `a miss` its
nouns. If nothing is found, you can still add the word.

The text comes from [Wiktionary](https://en.wiktionary.org) (CC BY-SA 4.0)
through [freedictionaryapi.com](https://freedictionaryapi.com), which needs no
key.

## Your own GIFs and pictures

While a word waits for a picture, send a GIF, photo or video to its topic, for
example from Telegram's GIF search. It joins the selected pictures; tap its
**✓ Yours** button to take it out again. It goes to the word currently shown in
that topic; to be sure, reply to the word, or tap its **📎 My own** button
first. From an album, only the first item is used.

GIFs and videos become a small animated picture without sound, at most 320 px.
A GIF keeps its whole length; of a video, only the first 6 seconds are used. Files can be up to 20 MB, and stickers do not work.

## Updating a card

Send a word that is already in the deck and tap **✏️ Update card**. Anki must be
open. The bot shows the card's own pictures and recordings (**Card 1**, …) next
to the new ones, and everything starts as the card has it. Change what you want,
then tap **✅ Save**:

- Untick a picture or recording to take it off the card. Its file stays in Anki;
  **Tools → Check Media** there finds unused ones.
- With one recording on the card, ticking a new one replaces it.
- A comment is added below the one the card has.
- A picture well over the usual size (90 KB, or 600 KB if it moves) is replaced
  by a smaller copy, marked 🗜. An animation keeps its whole length.

The word itself, definitions, tags and the review history do not change. **↩️
Undo** under the ✅ line puts the card back, unless you edited it in Anki since.
Only cards of the deck's note type can be updated.

## Commands

| Command | What it does |
|---|---|
| `/help` | Input format and commands |
| `/setup` | Add, change and remove decks. In a deck's topic, it opens that deck |
| `/queue` | Jobs that are not added or cancelled yet, in order, with their state and id. In a deck's topic, only that deck's; elsewhere, all of them by topic |
| `/retry` | Try the notes that are waiting for Anki now, instead of within the next minute |
| `/cancel <id>` | Cancel a job (also clears a failed one from `/queue`) |
| `/speakers` | The Forvo speaker ratings, with ⭐ Promote, ⛔ Block and ↺ Reset buttons |

## Quick setup (Linux, Podman)

The bot serves one person, on the computer where their Anki runs. Everyone needs
their own bot token and their own copy. [Setup](#setup) explains each step.

1. In Anki, install the add-on `2055492159` (AnkiConnect) and restart Anki.
2. In Telegram, create a bot with [@BotFather](https://t.me/BotFather), and get
   your user ID from [@userinfobot](https://t.me/userinfobot).
3. Get the code. This folder is the one the service file expects:
   ```sh
   git clone https://github.com/andrewr224/aim-bot.git ~/anki-telegram-bot
   cd ~/anki-telegram-bot
   cp .env.example .env
   ```
4. Fill in `.env`. `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID` and `DEEPL_API_KEY`
   are required. Without the Forvo key there is no audio, and without the Pexafy
   and Pixabay keys no pictures. Leave the rest as it is.
5. Build it and start it as a service:
   ```sh
   podman build -t anki-bot .
   mkdir -p ~/.config/containers/systemd
   cp deploy/anki-bot.container ~/.config/containers/systemd/
   systemctl --user daemon-reload
   systemctl --user start anki-bot
   ```
   It starts again by itself at every login.
6. With Anki open, send your bot `/setup` and add a deck. Then send a word in
   that deck's topic.

If the bot does not answer, look at `journalctl --user -u anki-bot -n 50`.

### Updating

```sh
./update.sh
```

It gets the newest version, rebuilds the image and restarts the bot. Your
`.env`, decks and waiting words are kept. If a step fails before the restart,
the bot keeps running the old version. If your copy has no `update.sh` yet, run
`git pull` once first.

With Docker, run `git pull && docker compose up -d --build` instead.

## Setup

You need Anki desktop, Podman (or Docker) and a Telegram account. The bot runs
in a container on the same PC as Anki and reaches AnkiConnect through the host
network. It opens no ports: it polls Telegram.

1. **AnkiConnect.** In Anki: *Tools → Add-ons → Get Add-ons…*, enter
   `2055492159`, then restart Anki. The decks and note types you want to use
   must already exist.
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
   Send the bot `/setup` to add your first deck, then a word in its topic. The
   bot turns on topics in its chat by itself; if it cannot, it tells you how to
   do it in @BotFather.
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
- **Duplicates.** A word counts as already present if a note in the deck has it
  as a whole word in its word field, so `gato` matches `el gato` but not
  `gatopardo`. The bot only asks; it never blocks.
- **Upgrading from the single-deck version.** The old `ANKI_DECK`,
  `ANKI_NOTE_TYPE`, `FIELD_*` and `FORVO_PREFERRED_COUNTRY` settings are copied
  to the database on the first start and not read again. Use `/setup` from then
  on.
