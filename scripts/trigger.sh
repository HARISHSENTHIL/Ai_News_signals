#!/usr/bin/env sh
# Start the daily run from a clock that is actually ours.
#
#     sh scripts/trigger.sh
#
# GitHub's `schedule` trigger is the only free timer inside Actions and it has
# no SLA. Its docs say queued jobs "may be dropped" under load, and when that
# happens no run is created at all - there is nothing late to wait for and
# nothing in the Actions tab to notice. Measured on this repo: 2026-10-28 and
# 2026-10-29 fired 5h31m and 5h41m late, and on 2026-10-30 both of that day's
# slots were dropped outright and the day produced no post.
#
# So the schedule stays as a free backup and this runs from cron on a machine
# we control, where a timer firing is not somebody else's capacity decision.
# A `workflow_dispatch` is created synchronously rather than queued for a
# scheduler, which is the whole point.
#
# Running this more than once a day is harmless by design: the workflow's first
# step decides from the repo whether the day already has a card and exits in
# about twenty seconds if it does. It is safe to pair with the GitHub crons.
#
# Setup on the VPS:
#   1. Fine-grained token at https://github.com/settings/personal-access-tokens
#      - Repository access: only HARISHSENTHIL/Ai_News_signals
#      - Permissions: Actions -> Read and write. Nothing else.
#      Scoped this narrowly, the token can start workflows in this one repo and
#      cannot read a secret, push a commit or touch anything else.
#   2. umask 077; echo 'ghp_...' > ~/.ai-signals-token
#   3. crontab -e, and note the VPS is probably not on IST:
#      13 2 * * *  /bin/sh /opt/ai-signals/trigger.sh >> /var/log/ai-signals.log 2>&1
#
# Cron mails the output of a failing job, so a dead token surfaces on the day
# it dies rather than silently costing posts.

set -eu

REPO="${REPO:-HARISHSENTHIL/Ai_News_signals}"
WORKFLOW="${WORKFLOW:-run.yml}"
REF="${REF:-main}"
TOKEN_FILE="${TOKEN_FILE:-$HOME/.ai-signals-token}"

# Read from a file by default so the token is not in the crontab, in the
# process list, or in this repo. GITHUB_TOKEN overrides it for a one-off.
if [ -n "${GITHUB_TOKEN:-}" ]; then
    token="$GITHUB_TOKEN"
elif [ -r "$TOKEN_FILE" ]; then
    token="$(cat "$TOKEN_FILE")"
else
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ')  no token: set GITHUB_TOKEN or create $TOKEN_FILE" >&2
    exit 1
fi

# --fail would hide the body, and the body is where GitHub explains a refusal
# ("Resource not accessible by personal access token" for a missing Actions
# permission). So take the code and the body, and decide here.
out="$(
    curl -sS -X POST \
        -w '\n%{http_code}' \
        -H "Authorization: Bearer $token" \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        "https://api.github.com/repos/$REPO/actions/workflows/$WORKFLOW/dispatches" \
        -d "{\"ref\":\"$REF\"}"
)"
code="$(printf '%s' "$out" | tail -n1)"
body="$(printf '%s' "$out" | sed '$d')"

stamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
case "$code" in
    2*)
        # A dispatch returns no body, so there is no run id to echo back.
        echo "$stamp  dispatched $WORKFLOW on $REF ($code)"
        ;;
    *)
        echo "$stamp  dispatch failed ($code): $body" >&2
        exit 1
        ;;
esac
