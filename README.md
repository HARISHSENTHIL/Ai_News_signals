# AI Signals

An autonomous daily AI-news post for LinkedIn (Instagram when Meta approves it). It
reads 76 free sources, collapses the same story arriving from several of them, writes
a swipeable carousel (and a single-card fallback) with a caption, and waits for you
to tap **Publish** in Telegram before anything goes public.

Runs on GitHub Actions plus a free Cloudflare Worker. Everything except the LLM is free.

```
sources ──► dedup ──► cluster + rank ──► write ──► render ──────► Telegram ──► LinkedIn
 71 feeds   url/title     LLM call 1    LLM call 2  9 slides +     album +      PDF carousel
 + 3 JSON   matching     (OpenRouter)  (OpenRouter) PDF + card    [Publish]    (or the card)
 + HN, HF                                                         button
```

Each story slide carries a trust badge (Confirmed / Reported / Unconfirmed), a
coverage meter and facts labelled for its kind of news. The badge and meter are
computed in code from the source tiers, never by the model.

## Cost

| | |
|---|---|
| LLM | **≈ $4.40/month** (Haiku curation + Opus writing) — measured, not estimated |
| Sources | $0 — every source is keyless |
| Hosting | $0 — GitHub Actions (public repo) + Cloudflare Workers free plan |
| Approval | $0 — Telegram bot + the Worker; ~5 of the free plan's 100,000 requests a day |
| Images | $0 — keyless Openverse, or a generated gradient |

Measured on a real run (2026-12-07) at OpenRouter's prices: curation on Haiku 5.5
is 44.2k in / 10.1k out ($0.010), writing on Opus 5.5 is 7.7k in / 5.3k out
($0.136) - $0.146 a day. The carousel's per-story facts tripled the writing
call's output (it was 2.0k in / 2.0k out, $0.051). Writing is now where the money
goes: `WRITE_MODEL=anthropic/claude-sonnet-5.5` halves it, `WRITE_EFFORT=medium`
trims the reasoning tokens. Keep `CURATE_MODEL` on Haiku - all-Opus curation alone
would be ~$0.38 a day.

## Why these sources

The X API has no usable free read tier (pay-per-use, ~$0.005/read), and Reddit's
official Data API free tier is non-commercial with gated registration. Reddit's
**public `.rss` feeds** need no key at all, and anything trending on X reaches
Hacker News or the AI subreddits within hours. Anthropic and Meta publish no working
public RSS, so they are covered by keyless Google News queries.

## Why the model does the deduplication

Hashing (MinHash/SimHash) only catches near-verbatim reposts. Six outlets reporting
one announcement in six different wordings share too few tokens to match — see
`tests/test_source_overlap.py`, which pins this down with real captured headlines.
So the cheap stages run first (canonical URL, then title overlap), and only the
survivors — about 100 items — go to one model call that clusters *and* ranks them
for roughly two cents. Embeddings plus graph clustering would be the move past
~1,000 items/day; at this volume they are strictly worse.

## Setup

### 1. Repo

Make it **public**. That gives unlimited Actions minutes and, more importantly, free
public image hosting — Instagram fetches the card from a URL itself, so the JPEG has
to be publicly reachable. Secrets live in Actions secrets, not in the code.

### 2. Telegram (the approval gate)

1. Message [@BotFather](https://t.me/BotFather), `/newbot`, keep the token.
2. Send your new bot any message.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `message.chat.id`.
   Do this first: step 4 sets a webhook, and a webhook switches `getUpdates` off.
4. Deploy the approval Worker (free, ~10 minutes, once): follow
   [`worker/README.md`](worker/README.md). It needs one fine-grained token for this
   repo with **Actions** and **Deployments** read-and-write, and the `publish`
   environment must keep you as required reviewer with **Prevent self-review off**.
   Until it is deployed, GitHub's own Approve button keeps working as before.

### 3. Meta (Instagram publishing)

Nothing else blocks on this — the pipeline runs end to end to Telegram without it.

1. Instagram app → Settings → Account type → switch to **Professional**.
2. [developers.facebook.com](https://developers.facebook.com) → create an app →
   add the **Instagram** product → Instagram API with Instagram Login.
3. Request `instagram_business_basic` and `instagram_business_content_publish`,
   then submit for **App Review**. This takes days to weeks.
4. Generate a long-lived token and note your Instagram user id.
5. `python scripts/check_ig.py` — verifies the token, the account type and the quota.
6. `python scripts/check_ig.py --container` — proves Meta can actually fetch your
   card URL. This is the step most likely to fail. It never publishes anything.

### 3b. LinkedIn (no App Review)

Worth doing first. LinkedIn's `w_member_social` is self-serve, so this can be
live in about twenty minutes while Instagram is still queued behind Meta.

1. [linkedin.com/developers/apps](https://www.linkedin.com/developers/apps) →
   create an app. It must be linked to a LinkedIn **company page**, which you
   can create in a minute and never post to — it is only there to own the app.
2. Products tab → add **Share on LinkedIn** (grants `w_member_social`) and
   **Sign In with LinkedIn using OpenID Connect** (lets us read your person
   URN). Both are instant.
3. Auth tab → add the redirect URL `http://localhost:8765/callback`, and copy the
   client id and secret into `.env`.
4. `python scripts/linkedin_auth.py` — opens a browser, you approve once, and it
   prints `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_PERSON_URN` and
   `LINKEDIN_TOKEN_EXPIRES_AT`.
5. `python scripts/check_linkedin.py` — confirms the token, the scope and the URN
   agree. `--caption` also shows the escaped commentary.

**The one ongoing chore.** LinkedIn issues programmatic refresh tokens only to
approved Marketing Developer Platform partners, so a self-serve app's 60-day
token cannot be renewed in the background the way the Instagram one can. Step 4
has to be repeated about six times a year. `preflight()` warns for the last ten
days and `refresh-token.yml` cannot help; this is the honest cost of skipping
App Review.

### 4. Background images (nothing required)

Providers are tried in order; the first that answers wins:

| | Key | Notes |
|---|---|---|
| Pexels | required | Best quality. **Key issuance was paused as of Oct 2026** |
| Pixabay | required | [Open signup](https://pixabay.com/api/docs/), commercial use, no attribution |
| Openverse | **none** | Keyless. Restricted to CC0/public-domain so it is safe on a brand account |
| Gradient | — | Always works |

With no keys set at all you still get real photos, via Openverse. Add a Pixabay key
if you want a bigger, better-curated pool.

Openverse carries a lot of NonCommercial and ShareAlike work, which is the wrong fit
for a branded post that overlays text on it. We request CC0/public-domain only and
accept the smaller pool.

### 5. Secrets and variables

Repo → Settings → Secrets and variables → Actions.

**Secrets:** `OPENROUTER_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
`PIXABAY_API_KEY` (optional), `IG_USER_ID`, `IG_ACCESS_TOKEN`, `META_APP_ID`, `META_APP_SECRET`,
`SECRETS_PAT` (a fine-grained PAT with `secrets: write`, only for token refresh),
`LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_PERSON_URN`.

**Variables:** `PUBLIC_BASE_URL` = `https://raw.githubusercontent.com/<you>/<repo>/main`,
`BRAND_NAME` = `AI Signals`, `BRAND_HANDLE` = `@aisignals`,
`STORIES_PER_POST` = `5`, `DESTINATIONS` = `instagram`, `linkedin`, or
`instagram,linkedin`, `LINKEDIN_TOKEN_EXPIRES_AT` = the date `linkedin_auth.py`
printed. Optionally `CURATE_MODEL` / `WRITE_MODEL` to override the default
`anthropic/claude-opus-5.5`.

`LINKEDIN_FORMAT` / `INSTAGRAM_FORMAT` = `carousel` (default) or `card`. Both are
rendered every day, so switching takes effect on the next publish with no re-run,
and a day with no slides falls back to the card on its own.

`DESTINATIONS` is what lets LinkedIn run alone until Instagram is approved. One
destination failing never costs you the other — both are attempted and the
Telegram reply says what landed and what did not.

## Running it

```bash
pip install -e ".[dev]"
playwright install chromium
cp .env.example .env          # then fill it in

python -m newsletter.pipeline draft --dry-run   # renders to out/dry-run/, sends nothing
python -m newsletter.pipeline draft             # real run: Telegram, state, commit
python -m newsletter.pipeline publish           # publishes the day's draft
python -m newsletter.pipeline retract --date 2026-12-07   # deletes that day's post
pytest                                          # 301 tests, no network, no API key
(cd worker && npm test)                         # 28 Worker tests, no network
python scripts/check_linkedin_document.py       # live: can your token post a PDF carousel?
```

`--dry-run` touches no state, so you can run it as often as you like while tuning.

## Schedule

| Workflow | When (UTC) | When (IST) | What |
|---|---|---|---|
| `run.yml` | 02:13 daily | 07:43 | Build the post, send it, then wait for your approval |
| `run.yml` | 03:47 daily | 09:17 | Catch-up — no-ops if the day already has a draft |
| `run.yml` | 05:29 daily | 10:59 | Catch-up |
| `run.yml` | 08:11 daily | 13:41 | Catch-up, last resort |
| `refresh-token.yml` | Mondays 04:00 | Mon 09:30 | Refresh the 60-day Instagram token |
| `retract.yml` | on demand | — | Delete a published post and re-open the day |

**The clock lives on your VPS, not on GitHub.** `scripts/trigger.sh` runs from cron
there and creates the run through the API. A `workflow_dispatch` is created
synchronously instead of queued for GitHub's scheduler, so a firing timer is our
decision rather than somebody else's spare capacity. The four `schedule` entries above
stay on as a free backup — running both is harmless, because a run that finds the day
already drafted exits in about twenty seconds. Setup is in the script's header: a
fine-grained token with `Actions: read and write` on this repo alone, and nothing else.

**One workflow, two jobs.** `draft` builds the post and sends it to Telegram; `publish`
is a second job in the same run, gated on the `publish` environment. GitHub holds that
job — for up to 30 days — so nothing polls for a decision and there is no window to
miss.

**Which way the gate faces is a setting, not code.** The `publish` environment takes
either protection rule, and they are opposites:

| Rule on `publish` | Behaviour | `VETO_MINUTES` |
|---|---|---|
| Wait timer, 60 | **Posts by itself** after 60 min unless you cancel the run | set to `60` |
| Required reviewers | Nothing posts until you approve | leave unset |

Set the repo variable `VETO_MINUTES` to match the timer. It changes nothing about when
the post goes out — GitHub owns the timer — it only decides whether the last Telegram
message reads *"POSTS AUTOMATICALLY IN 60 MIN"* or *"APPROVE TO PUBLISH"*. Those
describe opposite systems, and being told the wrong one is how a post you meant to stop
goes out.

A wait timer sends no push notification, because it is not a review request. The
Telegram card is the alert, and the veto is **Cancel workflow run**.

### Taking a post back down

Publishing on a timer means a bad draft can go out while nobody is looking. The answer
is not a longer timer — it is `retract.yml`: dispatch it with a date and the post is
deleted, which also re-opens the day so a regenerated card can replace it.

```sh
python -m newsletter.pipeline retract --date 2026-10-30   # locally
```

It is driven off `state/posted.jsonl` rather than an argument, so what gets deleted is
provably what went out, and a takedown that fails is never recorded as done. Verified
against the live API: a `w_member_social` token **is** accepted for
`DELETE /rest/posts/{urn}`, which the Posts API permissions table does not say.

Collection runs at 07:43 IST rather than earlier because that is what closes the US
working day: 02:00 UTC is 7pm Pacific the previous day, where the old 00:45 UTC was
5:45pm and missed the late-afternoon announcements. The post goes out ~20 seconds after
you approve, so approving around 09:00 IST lands it in the Indian morning.

Every minute in that table is odd on purpose — see below.

### Don't trust the clock

GitHub's `schedule` trigger is best-effort, and the docs say so plainly: *"The schedule
event can be delayed during periods of high loads"* and *"if the load is sufficiently
high enough, some queued jobs may be dropped."* Measured here, not guessed:

| Date | Scheduled | Actually ran | Late by |
|---|---|---|---|
| 2026-10-28 | `draft`, 00:45 UTC | 06:16 UTC | **5h 31m** |
| 2026-10-29 | `draft`, 00:45 UTC | 06:26 UTC | **5h 41m** |
| 2026-10-29 | `publish`, 15 checks 01:30–03:50 UTC | 2 checks, 07:29 and 07:57 UTC | 13 dropped; the 2 that ran were ~4h past the last slot |
| 2026-10-30 | `run`, 02:00 and 04:30 UTC | **neither** | both dropped; no run was ever created |

The first two days lost their post to the polling window, which had closed hours
*before* the card it was meant to publish existed. That part is fixed by not depending
on the clock at all: the approval is a GitHub environment review with a 30-day window,
so a late start costs a late post rather than the day.

2026-10-30 is the other failure mode, and it is the one that still bites — not a late
run but **no run**. Nothing was queued, so there was nothing for the gate to hold. The
fix is the rest of that same doc sentence, which the first version of this schedule
ignored: *"High load times include the start of every hour... To decrease the chance of
delay, schedule your workflow to run at a different time of the hour."* The crons were
`0 2` and `30 4` — the top and the half hour. They are now four odd minutes spread
across the morning, so a drop has to happen four times to cost a day, and adjacent
slots do not share a load window.

Four slots are affordable because a catch-up that finds the day already drafted decides
so from `git` and the standard library *before* the install step, and exits in about
twenty seconds without building Chromium.

But four odd minutes only lower the odds; they cannot make a timer we do not own fire.
Three days of measurements against three failures is not a basis for calling this
automatic, so the primary trigger is `scripts/trigger.sh` on the VPS and GitHub's
schedule is demoted to a backup. If both somehow fail the fallback is one tap on **Run
workflow** — or the local commands below.

## When automation fails — run it by hand

Everything the workflows do, you can do locally. The whole fallback is five commands.

```bash
cd ~/Documents/PERSONAL/Ai_news_letter
source .venv/bin/activate

git pull --rebase --autostash            # 1. ALWAYS first — see below
python -m newsletter.pipeline draft      # 2. builds the post, sends card to Telegram
python -m newsletter.pipeline publish    # 3. posts it to LinkedIn

git add out/ state/                      # 4. record it
git commit -m "publish $(date -u +%F)"
git push                                 # 5.
```

**Step 1 is not optional.** The workflows commit `state/seen.json` and
`state/posted.jsonl` back to the repo — that state is the database. Skip the pull and
you draft from a stale `seen.json`, risk re-posting stories the bot already used, and
your push collides with the bot's commit.

**Step 5 is not optional either.** Without it the next run has no record that today
happened, and tomorrow's ranker may serve the same five stories again.

There is no approval gate locally — running `publish` yourself *is* the approval. The
gate only exists in CI, where it is the `publish` environment's required reviewer.

### Things that go wrong, and what they mean

| What you see | What it means | Do this |
|---|---|---|
| `no draft for <date> - nothing to publish` | No draft exists locally for today | `git pull`, then run `draft` |
| `nothing new today - every candidate was already seen` | Every story was used on an earlier day | Normal if you re-run days later; otherwise check `state/seen.json` |
| `linkedin ... N days left` where N < 10 | The 60-day token is expiring | `python scripts/linkedin_auth.py` |

### Useful variants

```bash
python -m newsletter.pipeline draft --dry-run        # renders to out/dry-run/, sends nothing,
                                                     # touches no state — safe to repeat
python -m newsletter.pipeline publish --date 2026-10-28   # act on a specific day
python scripts/check_linkedin.py                     # token, scope and URN agree?
python scripts/linkedin_auth.py                      # re-mint the 60-day token
```

### Did the automation actually run?

The Actions tab shows this, but the API is faster and unambiguous — a *scheduled* run
that fired hours late looks identical to an on-time one in the UI:

```bash
curl -s "https://api.github.com/repos/HARISHSENTHIL/Ai_News_signals/actions/runs?per_page=10" \
  | python3 -c "import json,sys
for r in json.load(sys.stdin)['workflow_runs']:
    print(f\"{r['name']:9} #{r['run_number']:<3} {r['event']:17} {str(r['conclusion']):10} {r['created_at']}\")"
```

Compare `created_at` against the cron in the table above. `event=schedule` means cron
fired it; `event=workflow_dispatch` means a human did.

## Tuning

Nearly everything lives in `src/newsletter/config.py`: the feed list with per-source
weights and caps, the dedup thresholds, `LEADS_MIN` / `LEADS_MAX` / `BRIEFS_MAX`, and
the model plus effort level for each call. Any OpenRouter model works as long as its `supported_parameters`
include `structured_outputs` — check before switching:
`curl -s https://openrouter.ai/api/v1/models | jq '.data[] | select(.id=="<id>")'`. Voice and editorial judgement live in the `SYSTEM` prompts in
`curate.py` (what counts as important) and `write.py` (how it reads).

The card layout is `src/newsletter/render/template.html.j2`. Copy length varies run to
run, so the renderer measures the content and shrinks it until it fits rather than
assuming a fixed amount of text.

## Not built yet

- **Carousel.** The template system is built for it; the renderer is single-card.
- **LinkedIn company pages.** Posting as *you* is built and needs no review.
  Posting as a *company page* needs `w_organization_social` from the Community
  Management API. That API is **open to all developers** through the standard
  application — not partner-gated — at 500 calls/app/day on the development tier.
  The publisher takes an author URN, so this is a config change plus that approval.
- **A LinkedIn-shaped card.** Both platforms currently get the same 1080×1350
  portrait image. LinkedIn's feed favours 1200×1200 or 1200×628, so the card is
  taller than ideal there. The renderer takes a size, so this is a small change.
