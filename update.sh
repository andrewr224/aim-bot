#!/usr/bin/env bash
# Get the newest version of the bot, rebuild its image and restart it.
# Your .env, decks and waiting words are kept.
set -euo pipefail

# In a function, so that bash has read all of it before git pull replaces this file.
main() {
    cd "$(dirname "$(readlink -f "$0")")"

    echo "Getting the newest version…"
    git pull --ff-only

    echo "Building the image…"
    podman build -t anki-bot .

    echo "Restarting the bot…"
    systemctl --user restart anki-bot
    sleep 5
    if ! systemctl --user is-active --quiet anki-bot; then
        echo "The bot did not start. Its last messages:" >&2
        journalctl --user -u anki-bot -n 20 --no-pager >&2
        exit 1
    fi
    echo "Done. The bot is running $(git log -1 --format='%h, %s')"
}

main "$@"
exit
