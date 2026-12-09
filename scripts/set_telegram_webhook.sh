#!/usr/bin/env sh
# Point the Telegram bot's webhook at the Cloudflare Worker.
#
#     sh scripts/set_telegram_webhook.sh https://ai-signals-bot.<you>.workers.dev
#
# Reads TELEGRAM_BOT_TOKEN and WEBHOOK_SECRET from the environment, or from .env
# at the repo root if they are not set. WEBHOOK_SECRET must be the same value
# you gave `npx wrangler secret put WEBHOOK_SECRET`: Telegram sends it back in
# the X-Telegram-Bot-Api-Secret-Token header on every update, and the Worker
# refuses anything without it. Telegram allows 1-256 characters of A-Z a-z 0-9
# _ and -; `openssl rand -hex 32` makes a good one.
#
# Only callback_query updates are delivered: the Worker acts on button taps and
# nothing else. Setting a webhook disables getUpdates for this bot, which
# nothing in this project uses any more.
#
# The token is never echoed. It goes to curl through a config file on stdin
# rather than the command line, so it is not in the process list either.

set -eu

url="${1:-}"
case "$url" in
    https://*) ;;
    *)
        echo "usage: sh scripts/set_telegram_webhook.sh https://<worker>.workers.dev" >&2
        exit 2
        ;;
esac

root="$(cd "$(dirname "$0")/.." && pwd)"

# Pull one KEY=value out of .env without sourcing it (sourcing would run it).
from_dotenv() {
    [ -r "$root/.env" ] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$root/.env" \
        | tail -n1 | sed -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-$(from_dotenv TELEGRAM_BOT_TOKEN)}"
WEBHOOK_SECRET="${WEBHOOK_SECRET:-$(from_dotenv WEBHOOK_SECRET)}"

if [ -z "$TELEGRAM_BOT_TOKEN" ]; then
    echo "TELEGRAM_BOT_TOKEN is not set (environment or .env)" >&2
    exit 1
fi
if [ -z "$WEBHOOK_SECRET" ]; then
    echo "WEBHOOK_SECRET is not set (environment or .env)" >&2
    exit 1
fi
case "$WEBHOOK_SECRET" in
    *[!A-Za-z0-9_-]*)
        echo "WEBHOOK_SECRET may only use A-Z a-z 0-9 _ -" >&2
        exit 1
        ;;
esac
if [ "${#WEBHOOK_SECRET}" -gt 256 ]; then
    echo "WEBHOOK_SECRET is longer than Telegram's 256 characters" >&2
    exit 1
fi

# curl reads its URL and form fields from a config on stdin, so neither the
# token-bearing URL nor the webhook secret appears in argv.
tg() {
    method="$1"
    shift
    {
        printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$TELEGRAM_BOT_TOKEN" "$method"
        for field in "$@"; do
            printf 'data-urlencode = "%s"\n' "$field"
        done
    } | curl -sS --config -
}

# The URL was checked to start with https:// and contains no quotes in any
# sane case; the secret was checked against Telegram's character set above.
case "$url" in *\"*|*\\*) echo "worker url contains a quote or backslash" >&2; exit 2 ;; esac

echo "setWebhook -> $url"
tg setWebhook \
    "url=$url" \
    "secret_token=$WEBHOOK_SECRET" \
    'allowed_updates=[\"callback_query\"]' \
    "drop_pending_updates=true"
echo

echo "getWebhookInfo:"
tg getWebhookInfo
echo
