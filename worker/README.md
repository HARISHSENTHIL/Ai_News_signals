# ai-signals-bot (Cloudflare Worker)

Turns a tap on a Telegram button into the matching GitHub API call, so the
daily post can be approved from the chat and publishes right after the tap.

```
Telegram button -> Telegram webhook -> this Worker -> GitHub REST API
```

GitHub Actions cannot receive a webhook, and polling Telegram from a scheduled
job lost posts (ARCHITECTURE.md, section 2). So the decision still belongs to
the `publish` environment's review on GitHub. This Worker only presses GitHub's
own Approve / Reject for you. It stores nothing: every button carries the run
id (or date) it acts on, and GitHub decides whether that run is still waiting.
If the Worker is down, GitHub's Approve button in the Actions tab still works,
and the link to it is in the same Telegram message.

Everything here runs on free tiers: Cloudflare Workers Free (100k requests a
day, 10 ms CPU per request, cron triggers included), the Telegram Bot API and
the GitHub REST API.

## What the buttons do

| Button | callback_data | GitHub call |
|---|---|---|
| ✅ Publish | `ap:<run_id>` | approve the run's pending `publish` deployment |
| ✖ Skip / ✖ Stop it | `sk:<run_id>` | reject it, or cancel the run if there is no review to reject (wait-timer mode) |
| 🔁 Regenerate | `rg:<run_id>` | skip as above, then dispatch `run.yml` with `regen=true`; refused if that run's `publish` job already succeeded (retract first) |
| 🗑 Retract | `rt:<date>` | nothing yet: shows a confirm step |
| 🗑 Yes, delete it | `rc:<date>` | dispatch `retract.yml` with that date |
| Cancel | `rx:<date>` | nothing: puts the Retract button back |

The buttons are removed before any GitHub call, so a second tap has nothing to
press. If the call fails they come back and the message says why. Only taps
from `TELEGRAM_CHAT_ID` are acted on.

The Worker also has a daily cron (02:13 UTC = 07:43 IST) that dispatches
`run.yml` with `scheduled=true` (so the run behaves like a GitHub cron run and
does not re-ask for approval on a day already drafted), because GitHub's own `schedule` trigger drops runs under load. The
GitHub cron stays as a backup. Two starts on the same day are harmless: the
workflow's plan step skips a day that already has a draft. If the dispatch
fails (an expired token, say), the Worker sends you a Telegram message.

## Setup (one time, about 10 minutes)

### 1. A GitHub token for the Worker

At <https://github.com/settings/personal-access-tokens/new> create a
**fine-grained** personal access token:

- **Resource owner**: your account
- **Expiration**: up to you. When it expires the buttons and the daily trigger
  stop working, and the Worker tells you in Telegram the next morning.
- **Repository access**: *Only select repositories* -> `HARISHSENTHIL/Ai_News_signals`
- **Repository permissions**:
  - **Actions**: Read and write (read runs, cancel, dispatch workflows)
  - **Deployments**: Read and write (approve or reject the pending `publish` deployment)
  - Metadata: Read-only is added automatically

Nothing else. This token cannot read secrets or push code.

### 2. Deploy the Worker

Needs Node 18 or later and a free Cloudflare account. From the repo root:

```sh
cd worker
npx wrangler login                      # opens the browser once

npx wrangler secret put GH_TOKEN        # the token from step 1
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put TELEGRAM_CHAT_ID
openssl rand -hex 32                    # copy this, it is your WEBHOOK_SECRET
npx wrangler secret put WEBHOOK_SECRET  # paste it

npx wrangler deploy
```

`GH_REPO` and `GH_REF` are plain vars in `wrangler.toml` (they are not secret).
`deploy` prints the Worker URL, something like
`https://ai-signals-bot.<your-subdomain>.workers.dev`.

### 3. Point Telegram at the Worker

```sh
export TELEGRAM_BOT_TOKEN=...           # or put both in .env at the repo root
export WEBHOOK_SECRET=...               # the same value as in step 2
sh scripts/set_telegram_webhook.sh https://ai-signals-bot.<your-subdomain>.workers.dev
```

It registers the webhook with `secret_token` (Telegram then sends it in the
`X-Telegram-Bot-Api-Secret-Token` header and the Worker rejects anything
without it) and `allowed_updates=["callback_query"]`, then prints
`getWebhookInfo`. Check that `url` is right and `last_error_message` is absent.
The script never prints the bot token.

Setting a webhook disables `getUpdates` for this bot. Nothing in this project
uses `getUpdates` any more, so that is expected. You can no longer read your
chat id from `getUpdates` afterwards, so do step 2 before this one.

### 4. Check the `publish` environment

Repo -> Settings -> Environments -> `publish`:

- Keep yourself as a **Required reviewer**.
- **Prevent self-review** must be **OFF**. The Worker approves with your own
  token, and runs started by the Worker's cron are triggered by you, so with
  self-review prevented GitHub refuses the approval.

For the wait-timer configuration (`VETO_MINUTES` set), the message shows only
✖ Stop it and 🔁 Regenerate. Stop it cancels the run, which needs only the
Actions permission.

## Testing

```sh
cd worker
npm test            # node --test, no dependencies
node --check src/index.js
```

The tests stub `fetch` and check every call that would reach GitHub or
Telegram. To try the deployed Worker, start a run (`gh workflow run run.yml`)
and tap the buttons on the draft. `npx wrangler tail` streams the Worker's
logs, which never include tokens.

## Free-plan limits it stays inside

- **10 ms CPU per request.** Waiting on the network does not count. Each tap
  does a little JSON work and a SHA-256 of the secret.
- **50 subrequests per invocation.** The longest path (Regenerate on a run
  with nothing pending) makes seven fetches: remove buttons, read pending, read
  jobs, cancel, dispatch, edit message, answer.
- **100,000 requests a day.** A few taps a day.
