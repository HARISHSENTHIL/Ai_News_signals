# Architecture

One daily LinkedIn post about AI news, drafted by two LLM calls and published
only after you approve it with a tap in Telegram. No server, no database, no
agent framework — a linear pipeline run once a day by GitHub Actions, plus a
stateless Cloudflare Worker (free plan) that turns the tap into a GitHub API call.

**December 2026:** the single card became a carousel (cover, one slide per top
story with a code-computed trust badge, "Also today", "By the numbers", close),
posted to LinkedIn as a PDF document; approval moved to Telegram buttons; the
daily start moved to a Cloudflare cron with GitHub's cron as backup; sources
grew from 48 to 76. Sections below describe the parts that did not change in
their original detail; the new parts are summarised in section 5.

```
                               07:43 IST   run.yml · job: draft
  ┌──────────┐   ┌───────┐   ┌─────────┐   ┌───────┐   ┌────────┐   ┌──────────┐
  │ 48 srcs  │──▶│ dedup │──▶│ curate  │──▶│ write │──▶│ render │──▶│ Telegram │
  │ keyless  │   │ 3 way │   │ LLM #1  │   │ LLM#2 │   │ JPEG   │   │ card+link│
  └──────────┘   └───────┘   └─────────┘   └───────┘   └────────┘   └──────────┘
      ~32s          0.1s        ~40s         ~20s        ~8s             │
                                                                        │
   ┌────────────────────────────────────────────────────────────────────┘
   │  run.yml · job: publish   ──  parks in "Waiting" until you approve
   ▼
  ┌────────────┐   ┌──────────┐   ┌──────────────┐
  │ env review │──▶│ LinkedIn │──▶│ posted.jsonl │
  │  30 days   │   │ 3 calls  │   │   history    │
  └────────────┘   └──────────┘   └──────────────┘
```

Why one workflow and not two: **GitHub Actions cannot receive a webhook**, so
the approval used to be a Telegram button that a second scheduled job polled
for. That job could only see a press if it happened to run *after* you tapped.
On 2026-10-29 GitHub delivered 2 of its 15 scheduled checks and both ran hours
after the window had closed; two days of posts were lost that way.

The fix was to stop simulating a webhook. A GitHub **environment review** is a
first-class pause: the `publish` job sits in `Waiting` until a required
reviewer approves, for up to 30 days, and that environment's secrets are not
placed on a runner until then. Telegram still shows you the card — it just no
longer decides anything.

---

## 1. Where the news comes from

**48 sources — 46 RSS feeds plus two keyless JSON APIs. Every one is free.** No API key, no signup, no quota
to manage. They are not treated as equals — each carries a *tier* that decides
what it is allowed to do.

| Tier | Meaning | May state a fact? | May be cited? | May raise a rank? |
|---|---|---|---|---|
| `PRIMARY` | The announcement itself | ✅ | ✅ | ✅ |
| `REPORTED` | Journalism about it | ✅ with attribution | ✅ | ✅ |
| `SIGNAL` | People are talking about it | ❌ | ❌ | ✅ |

This is enforced in code, not in a prompt: `verify.py` builds its fact corpus
from PRIMARY + REPORTED only, and `curate.py` refuses to cite a SIGNAL item.

### PRIMARY — 20 feeds, the labs' own words

OpenAI · Google DeepMind · Google AI · Google Research · Mistral ·
Hugging Face · Allen AI · Meta Newsroom · Meta Engineering ·
Microsoft Research · NVIDIA · NVIDIA Newsroom · Epoch AI · METR ·
arXiv cs.AI · arXiv cs.CL

**Meta Newsroom** (`about.fb.com/news/feed/`) is Meta's real announcement
channel — `ai.meta.com/blog/rss/` is 404, which is why this was previously
covered only by a Google News proxy. **Epoch AI** publishes compute and trend
datasets with citable numbers; **METR** publishes pre-deployment
dangerous-capability evaluations, the only source here that reports what a
frontier model *can do* rather than that it shipped.

Plus **GitHub release feeds** — vLLM, Ollama, llama.cpp, Transformers. A
shipped version is the hardest fact available: the release either exists or it
doesn't.

Plus **Hugging Face Hub JSON** (keyless): papers ranked by community upvotes
(≥20) and models by likes (≥80). This is the one source that surfaces a model
*on the day it lands*, before any journalist writes it up.

### REPORTED — 23 feeds, press and analysis

Techmeme · TechCrunch · The Verge · Ars Technica · WIRED · The Register ·
The Decoder · MIT Tech Review · The Guardian

Compute and datacentre buildout, which is upstream of most AI news:
**DCD** · **The Next Platform**

The Chinese AI ecosystem, reported in English on the day: **Pandaily** ·
**SCMP Tech**

Analysis newsletters, low volume and high signal per item: Import AI ·
Interconnects · Simon Willison · Latent Space · **Transformer**

**Five Google News queries.** Google News is used where a publisher has no
feed at all, and the entries are relabelled with the real publisher's name
from the feed's `<source>` element — so a story collected here is cited as
TechCrunch or Reuters, never as "Google News".

```
news.google.com/rss/search?q=Anthropic+Claude+when:2d
news.google.com/rss/search?q="Meta AI"+OR+Llama+when:2d
news.google.com/rss/search?q=DeepSeek+OR+Moonshot+OR+Zhipu+OR+MiniMax+AI+when:2d
news.google.com/rss/search?q=Qwen+OR+Alibaba+AI+model+when:2d
news.google.com/rss/search?q="AI Act" OR "AI regulation" OR "AI executive order"
```

Anthropic has no feed (`/rss.xml`, `/news/rss.xml` and
`alignment.anthropic.com/feed.xml` all 404). Neither do **DeepSeek, Moonshot,
Zhipu, MiniMax or Baidu** — each was checked for a `rel=alternate` link and has
none — and Qwen's own blog stopped publishing in September 2025. Those labs are
the largest uncovered share of real model releases, so the queries are the only
keyless route to them.

Policy is the one beat where a query beats the primary sources outright: the
Federal Register AI search, whitehouse.gov presidential actions, NIST news and
the EU digital-strategy feed are all live and all returned **zero** items inside
the 48h window, while the policy query returned 27 AI-relevant items out of 32.

### SIGNAL — 3 feeds + Hacker News

`r/LocalLLaMA` · Lobsters · Lemmy, plus **Hacker News** through the keyless
Algolia endpoint (≥60 points, last 36h).

> **Why only one subreddit?** Reddit tightened its public `.rss` to roughly one
> request per minute in June 2026. A measured run got `429` on three of four
> before the time budget ran out. So the single most valuable subreddit stays
> and the rest were cut — they were SIGNAL anyway, so nothing citable was lost.

### What we deliberately don't use

| Rejected | Why |
|---|---|
| **X / Twitter API** | No usable free read tier in 2026; ~$0.005 per post read. Anything trending on X reaches HN and r/LocalLLaMA within hours anyway. |
| **Reddit official API** | Free tier is non-commercial only and registration is gated behind manual approval. The public `.rss` needs none of that. |
| **GDELT** (global news index) | Researched, built, **then measured and removed.** Its corroboration count tracked *wire syndication*, not newsworthiness: the top "story" was one AP markets piece carried by thirteen local papers. 13–15s per request on a global rate limiter, and 250 articles yielded 29 usable. We count our own 37 independent desks instead. |
| **Embedding-based dedup** | Overkill at ~150 items/day. Documented as the upgrade path past ~1,000/day. |

### The cost of all of this

**₹0.** Every source above is keyless and free. The only line item is the LLM.

| Stage | Model | Tokens | Cost |
|---|---|---|---|
| Curate | Haiku 5.5 | 35,766 in / 6,926 out | $0.007 |
| Write | Opus 5.5 | 2,488 in / 2,068 out | $0.051 |
| | | **per day** | **$0.058** |
| | | **per month** | **≈ $1.75** |

Measured, not estimated. Both routed through **OpenRouter** — one key, no
direct provider keys. Model ids are OpenRouter's (`anthropic/claude-opus-5.5`,
dots not dashes) and are overridable via Actions variables, so you can trade
cost for quality without a code change.

---

## 2. How it runs, with real times

### 07:43 IST — `run.yml` · job `draft`

**Step 1 · Collect (~32 seconds, measured)**

| Source group | Items | Seconds |
|---|---|---|
| RSS (46 feeds, concurrent) | 210 | 28.2 |
| Hacker News | 5 | 2.4 |
| Hugging Face | 7 | 1.0 |
| **raw total** | **146** | **31.6** |

Each feed has a hard `cap` so arXiv or Reddit volume cannot drown the labs.
Reddit is fetched serially with a 4s gap and a 15s total budget; everything
else goes in parallel.

**Lookback window** — not "yesterday", a rolling window per source:

| Source | Looks back |
|---|---|
| RSS | **48 hours** |
| Hugging Face | 48 hours |
| Hacker News | 36 hours |
| Google News | `when:2d` |

48h rather than 24h because The Register's AI section and the weekly analysis
newsletters routinely publish just past the 36h mark and were being dropped
unread. The window is a safety net for slow publishers — it is **not** what
prevents repeats. `state/seen.json` is, with a 30-day memory of every URL.

**Step 2 · Dedup, three stages, cheap → expensive (0.1s + the LLM call)**

1. **Canonical URL hash** — strip `utm_*`, `ref`, fragments, AMP; normalise
   host and trailing slash. Drops exact duplicates and anything in
   `seen.json`.
2. **Title token-set Jaccard ≥ 0.72** — pure stdlib, no model. Collapses
   `"OpenAI launches X"` against `"OpenAI Launches X | TechCrunch"`.
3. **Same-event clustering** — the LLM, below. This is the one that catches the
   same story told in genuinely different words.

146 → 144 after stages 1–2. Then the top **160** candidates by tier × weight ×
votes go to the model; that cap is the main cost dial (~220 prompt tokens each).

**Step 3 · Curate — LLM call #1 (~40s)**

All surviving headlines in, structured clusters out. One call does clustering
*and* ranking. The last 14 posts go in the prompt so it won't re-post
yesterday's story from a new angle.

```json
{
  "headline": "Anthropic previews a personal agent app",
  "member_ids": [12, 47, 88, 103],
  "primary_url": "https://www.anthropic.com",
  "importance": 8,
  "why_it_matters": "First consumer-facing agent product from a frontier lab."
}
```

Then **we** add what the model never sees — `corroboration`, the count of
distinct feeds in the cluster:

```
score = importance + min(corroboration, 5) × 0.4
```

Four independent desks landing on one story is real evidence. The weight is
deliberately small so it breaks ties without overruling judgement.

**Step 4 · Write — LLM call #2 (~20s)**

Takes the top clusters, returns the card copy and the caption. The schema
*requires* every story to carry a `source_url`, and the code rejects the
response if that URL was not in its input:

```
ValueError: Model cited a url that was not in its input
```

Then `verify.py` scans the draft for entities that appear in no PRIMARY or
REPORTED source. It never blocks — it annotates the Telegram message so you
know where to look. This exists because prompt rules alone didn't stop the
model inventing a competitor on 2026-10-23.

**Step 5 · Render (~8s)** — **HTML + CSS, not AI image generation.**

Jinja2 template → headless Chromium → **1080×1350 JPEG at q90**. The text is a
real CSS layout with a `--s` scale variable and a JS auto-fit pass, so long
headlines shrink rather than overflow. The background is a real photograph from
Pexels → Pixabay → Openverse, falling through on failure to a generated mesh
gradient, so the renderer never hard-depends on a third party.

AI image generation was rejected: it costs per image, it can't render text
reliably, and the brand drifts between runs.

**Step 6 · Send (~2s)** — Telegram `sendPhoto`, then the caption as copyable
text, then a link to the run that is waiting for your review. No buttons: the
decision is not Telegram's to take.

**Card on your phone by about 07:48.** Collection sits this late on purpose —
02:00 UTC is 7pm US Pacific the previous day, so it closes the US working day.
The old 00:45 UTC cut off at 5:45pm Pacific and missed the late-afternoon
announcements. The `:13` is not cosmetic: GitHub's docs name the start of the
hour as a high-load window where scheduled runs get dropped, and on 2026-10-30
a `0 2` primary and a `30 4` catch-up were both dropped outright.

### What's on the card vs. in the caption

| | Card (the image) | Caption |
|---|---|---|
| Hook + subhook | ✅ | — |
| **Leads** (3–5) | category tag + headline + one-line detail + source | headline + detail |
| **Briefs** (0–4) | category tag + headline, under `ALSO TODAY` | headline + detail |
| Source | **name only** (`Anthropic`) | **name + full URL** |
| Hashtags | — | 5, as LinkedIn `{hashtag\|\#\|tag}` templates |

**Two shelves, because a fixed count is wrong in both directions.** A heavy day
should not be cut to five, and a thin day should not be padded to five. The
model marks each story `lead` or `brief`; `write._shelve` forces the result into
the sizes the card can render.

The split is the model's call, not a score cutoff, because a cutoff cannot make
it. Two consecutive days of `score`:

```
2026-10-27   8.2 6.4 5.4 4.8 4.8 4.4 4.4 4.4
2026-10-28   9.0 7.6 7.2 6.4 5.8 5.6 5.4 5.4
```

A threshold of 6.0 selects 2 stories on the 27th and 4 on the 28th; 5.0 selects
3 and 8. Importance is scored relative to each day's own pool rather than on an
absolute scale, and the scores bunch — four of the 28th's sit within 0.4 of one
another — so any arithmetic cut swings the count by several stories.

Shelf sizes come from a render measurement against real copy (fit scale, leads
using the model's own 160-char detail lines):

| leads \ briefs | 0 | 1 | 2 | 3 |
|---|---|---|---|---|
| **3** | 100% | 92% | 90% | 90% |
| **4** | 88% | 82% | 80% | 78% |
| **5** | 76% | 74% | 74% | 74% |

A lead costs ~6 points of scale, a brief 1–2. That asymmetry is the point:
**3 leads + 3 briefs puts 6 stories on the card at 90%, more legible than 5
leads alone at 76%.** Nothing ships below `MIN_SCALE`: a card that still
overflows there loses its weakest brief, then lead (down to `LEADS_MIN`), and
is measured again. Only the card loses them - the caption keeps every story.

**The left column is a category, not a number.** `01 02 03` carried no
information; `MODEL` / `SECURITY` / `POLICY` uses the same pixels to tell the
reader what kind of news it is. The vocabulary is closed (`models.CATEGORIES`,
`NEWS` as the catch-all) because the column is a fixed 136px — the widest
rendered label is `RESEARCH` at 119px — and a longer label would break the
alignment every headline depends on.

Citations live in the caption only. LinkedIn's `little` text format has exactly
four element types — `TextElement`, `MentionElement`, `HashtagElement`,
`HashtagTemplate` — and **none attaches a URL to custom anchor text**, so a
"source" word cannot be made clickable. Raw URLs auto-linkify, which is why the
caption carries them in full. On Instagram caption links are not clickable at
all.

### The approval — `run.yml` · job `publish`

Not a schedule at all. The job declares `environment: publish`, which carries a
required reviewer, so GitHub holds it:

```
draft job finishes  ──▶  publish job enters "Waiting"
                           │
                           │  GitHub push notification on your phone
                           │  (plus the card and link already on Telegram)
                           │
                           ▼  you tap Approve
                         LinkedIn  ──▶  posted.jsonl  ──▶  commit
```

**Approve and it posts in about 20 seconds.** The job starts on approval and
all it does is install the package and make three LinkedIn calls — no Chromium,
no model call, which is why it is so much lighter than the draft job.

**There is no last check.** The window is 30 days. A card that arrives at noon
because cron ran late is still publishable at noon, and one you ignore until
tomorrow is still there tomorrow. The only thing that expires is the run
itself, after 30 days, at which point the job fails.

The gate faces whichever way the `publish` environment is configured, and the two
rules are opposites: **required reviewers** means nothing posts until you act,
**wait timer** means everything posts unless you act. The repo variable
`VETO_MINUTES` exists only so the Telegram message describes the right one - it
cannot change the timer, which GitHub owns. Under a wait timer there is no push
notification, since nothing is requesting a review; the card is the alert and
the veto is cancelling the run.

Unattended posting is only reasonable because it can be undone. `retract.yml`
takes a date, deletes that day's post, and records the takedown so
`already_published()` reports the day as open again - so a bad card can be
pulled and a regenerated one posted in its place. It is driven off the history
file rather than an argument, and a failed takedown is never written as done,
because history saying "gone" while the post is still up would let a
replacement be stacked on top of it.

Rejecting instead of approving fails the run — that is how a day gets skipped,
and the red entry in the Actions tab is cosmetic. Regenerating is a
`workflow_dispatch` of `run.yml` with `regen: true`: it records the standing
draft's headlines as rejected, so the ranker will not serve them back, then
rebuilds.

Three further crons — 09:17, 10:59 and 13:41 IST — exist only to recover a run
GitHub dropped outright. Each decides from `git` and the standard library,
before the install step, whether the day already has a draft, and exits in
about twenty seconds if it does, so they cost nothing to leave running. They
are spread rather than bunched because a load window takes out neighbours.

Each catch-up that finds a card with nothing published also parks its own
publish job for review, since it cannot see whether the primary's job made it.
So more than one approval can be waiting on one card. `publish_now()` reads the
history file and refuses to post a date twice, which is what keeps the spares
harmless — approve any one of them.

---

## 3. Publishing

### LinkedIn — live today

Three calls, and LinkedIn takes the **bytes**, not a URL:

```
POST /rest/images?action=initializeUpload   → uploadUrl + image URN
PUT  <uploadUrl>   (the JPEG itself)
POST /rest/posts   → post id in the x-restli-id response header
```

Two things that bite:

**`commentary` is parsed as "little text".** `\ | { } @ [ ] ( ) < > # * _ ~`
are all markup and must be backslash-escaped *even as plain text* — which
matters because `_` and `~` appear in ordinary article URLs. Hashtags are not
`#tag` but a template: `{hashtag|\#|AI}`.

**The post appears as you, not as the page.** `w_member_social` posts to
`urn:li:person:…`. The Company Page exists only because app registration demands
one. Posting as the page needs `w_organization_social` from the Community
Management API - an application-and-review product, but open to all developers
rather than partner-gated (LinkedIn docs li-lms-2026-10). Its Development tier
allows 500 calls/day against the 3 a post costs, and expires after 12 months.

**The token cannot auto-refresh.** LinkedIn grants programmatic refresh tokens
only to approved Marketing Developer Platform partners. A self-serve app gets a
60-day access token and no way to renew it, so it is re-minted by hand with
`scripts/linkedin_auth.py` — roughly **six times a year**. `preflight()` warns
at 10 days left and a weekly workflow nags on Telegram at 14, so an expiry is
never discovered on a morning the post is due.

What LinkedIn does *not* need: App Review (adding the self-serve "Share on
LinkedIn" product is enough), and a public image host.

### Instagram — wired, waiting on Meta

Code is complete and tested. It cannot publish until Meta's App Review clears
`instagram_business_content_publish`, which takes weeks. Meta **fetches** the
image rather than accepting bytes, which is why the public repo matters: it
makes `raw.githubusercontent.com` a free CDN Meta can reach.

Flip it on with one Actions variable, no code change:

```
DESTINATIONS=linkedin,instagram
```

One failing destination never costs you the other — every destination is
attempted, then reported together.

---

## 4. State and stack

No database. Three files committed back to the repo by the workflow:

| Path | Role |
|---|---|
| `state/seen.json` | 30-day URL memory — **this is what prevents repeats** |
| `state/posted.jsonl` | History; also fed to the ranker |
| `out/<date>/card.jpg` | The card. For Instagram this path *is* the public URL |

There used to be a fourth, `state/tg_offset`, holding the Telegram cursor. It
is gone with the polling it existed for — and it was itself a liability: the
cursor advanced past presses it declined to match, which deleted them from
Telegram permanently while the run reported success.

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.12 (3.10-compatible) | — |
| Orchestration | **none** — plain functions | Linear scheduled job with structured outputs. LangGraph/CrewAI sell resumable state and approval loops this doesn't need; Pydantic AI is mid-2.0-beta churn. |
| LLM access | `openai` SDK → OpenRouter | One key. `provider: {require_parameters: true}` is load-bearing — without it OpenRouter may route to an endpoint that silently ignores `response_format`. |
| Schemas | Pydantic → strict JSON schema | No numeric bounds (strict mode rejects them); ranges are stated in descriptions and clamped in code. |
| Runtime | Actions cron, public repo | Free minutes + free image hosting. |
| Rendering | Playwright + Jinja2 | Full CSS control, any webfont, ~2s. |
| Approval | GitHub environment review | Free on public repos, 30-day window, approvable from the mobile app with push notifications. Environment secrets stay off the runner until approval. |
| Notification | Telegram bot | Free, instant, shows the card where you actually look. Send-only. |
| Tests | pytest, 301 passing; Worker: node --test, 28 passing | Dedup, canonicalisation, LinkedIn escaping, citation fallback, card shelving, publish exit codes. |

**Known rough edges:** Actions cron is best-effort and badly so — measured here
at 5h41m late, with 13 of 15 scheduled checks dropped in one day, and on
2026-10-30 both of that day's slots dropped with no run created at all. No head
start absorbs that, which is why the approval window is 30 days rather than
timed, and why there are four odd-minute slots instead of one round-numbered
one. If every slot is dropped the schedule has simply failed, and the recovery
is a manual dispatch; removing GitHub's cron from the critical path entirely
would mean triggering the workflow from somewhere else, which costs a stored
token. Google News hands out opaque redirects, so we
cite the publisher domain from the feed's `<source>` element instead — and
prefer a sibling feed's deep link when one exists. Meta's docs contradict
themselves on the daily publish cap, so we read `content_publishing_limit` live
rather than hardcoding it.


---

## 5. The carousel and Telegram approval (December 2026)

### Approval: a tap, not a web page

```
draft job ─► Telegram: slide album, caption, [✅ Publish] [🔁 Regenerate] [✖ Skip]
                │ tap
                ▼
     Cloudflare Worker (worker/src/index.js, free plan)
       checks X-Telegram-Bot-Api-Secret-Token and that the tap is yours
       ap:<run> ─► POST /actions/runs/<run>/pending_deployments  (approve "publish")
       sk:<run> ─► reject it, or cancel the run under a wait timer
       rg:<run> ─► reject, then dispatch run.yml with regen=true
       rt:<date> ─► confirm, then dispatch retract.yml
                ▼
publish job (unchanged gate) ─► LinkedIn ─► Telegram "Published ✓" [🗑 Retract]
```

The GitHub environment review is still the gate - the Worker only presses its
button - so the 30-day window, the environment's secrets staying off the runner,
and GitHub's own Approve button all still hold. Buttons are removed before the
GitHub call, so a double tap cannot approve twice; `publish_now()` refusing a
published date is the second line. A catch-up run that parks its own publish job
sends buttons for *its* run, so Publish never points at a run with nothing waiting.
The Worker's cron (02:13 UTC) dispatches run.yml; GitHub's own crons stay as the
backup and no-op when the day is drafted.

### What a slide says, and who decides it

| Element | Source | Model involved? |
|---|---|---|
| Trust badge: Confirmed / Reported / Unconfirmed | `deck.py`: a PRIMARY member → Confirmed; report language in the sources → Unconfirmed; else Reported | **No** |
| Coverage meter | Distinct quotable outlets in the cluster | **No** |
| "Also reported by" | Other quotable outlets | **No** |
| Previously on AI Signals | Curate names a past headline; code accepts it only if it matches `posted.jsonl` exactly | Proposes, code verifies |
| Facts (1-3, labels by category) | Writer, from member titles and summaries; labels from a closed vocabulary, repaired in code | Yes, grounded |
| By the numbers | Writer proposes; code drops any figure whose digits are not in a quotable source | Yes, verified |
| Closing question | Writer; must end in "?", no claims | Yes |

`verify.py` scans facts, numbers and the question as well as the caption.

### Rendering and publishing

`render/slides.py` renders each slide in Chromium, measures it, shrinks to 72%
and then drops the weakest item before it would ever clip; the PDF embeds the
same JPEGs. The single card is still rendered every day, so `LINKEDIN_FORMAT` /
`INSTAGRAM_FORMAT` (`carousel` or `card`) switch with no re-run, and any carousel
failure - at render or publish time - falls back to the card. LinkedIn takes the
PDF through the Documents API (`content.media` = `urn:li:document`); whether a
member token may read the processing status is unconfirmed, so the publisher
falls back to a blind wait and retries only on 400/409/422, never on 5xx, to
avoid a double post. `scripts/check_linkedin_document.py` settles it live.
Slide JPEGs are gitignored and committed only when Instagram (which fetches by
URL) is a destination; the PDF is committed for the publish job.

### Sources added

26 feeds (Anthropic's Claude blog and news mirror, Apple ML, Microsoft Source,
Gemini, Amazon, Google Cloud AI, IBM, Together, Databricks, Salesforce, PyTorch,
Cursor, SGLang, Unsloth, ComfyUI, The Batch, The Rundown, SemiAnalysis,
ChinaTalk, CNBC, Analytics India Magazine, ET Tech AI, Google News for India AI
and xAI) and three keyless fetchers: Anthropic's own sitemap (first-party, with
publish dates read from each page), OpenRouter's model list (a model available
by API today, with its price) and new repos from 22 lab GitHub orgs (the only
first-party route to DeepSeek, Qwen, Moonshot and MiniMax). GitHub release
feeds now skip pre-releases, and day-precision feed dates get the rest of their
day before the 48h cut. Feeds are fetched one task per feed - they had been
running serially in a single pool task: 71 feeds now take ~8.5s.
