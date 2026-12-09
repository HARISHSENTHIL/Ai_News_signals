// Telegram button -> GitHub, on Cloudflare's free Workers plan.
//
// GitHub Actions cannot receive a webhook, and the old design that polled
// getUpdates from a scheduled job lost posts (see ARCHITECTURE.md). So the
// decision still lives where it did - the `publish` environment's review on
// GitHub - and this Worker is only a remote finger on GitHub's own buttons:
// a tap arrives here as a Telegram webhook, and we call the same REST endpoint
// the Approve / Reject buttons in the GitHub UI call.
//
// Nothing is stored here. Every callback carries the run id (or the date) it
// acts on, so a tap on a week-old message still addresses the right run, and
// GitHub - not this Worker - decides whether that run is still waiting.
//
// Free-plan budget: 10 ms CPU per request (network waits are not counted) and
// 50 subrequests per invocation. The longest path here is seven fetches.

const GH_API = "https://api.github.com";
const TG_API = "https://api.telegram.org";
const ENVIRONMENT = "publish";

const RUN_ID = /^\d{1,20}$/;
const DATE = /^\d{4}-\d{2}-\d{2}$/;

// Status lines appended to the message on success, so the chat itself records
// what was done and when the buttons went away.
const STATUS = {
  ap: "✅ Approved - publishing now",
  sk: "✖ Skipped",
  rg: "🔁 Regenerating - new draft in ~3 min",
  rc: "🗑 Retract started",
};

const WARNING_PREFIX = "⚠ ";
const ALREADY_PUBLISHED = "Already published - retract it first to regenerate";

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") {
      return new Response("method not allowed", { status: 405, headers: { Allow: "POST" } });
    }
    const presented = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!(await secretMatches(presented, env.WEBHOOK_SECRET))) {
      return new Response("unauthorized", { status: 401 });
    }

    // From here on Telegram always gets a 200. Anything else makes it retry the
    // same update, and a retried "approve" is exactly the double tap the button
    // removal below exists to prevent.
    let update;
    try {
      update = await request.json();
    } catch {
      return ok();
    }
    const query = update && update.callback_query;
    if (!query) return ok();

    try {
      await handleCallback(query, env);
    } catch (err) {
      // A bug here must not turn into a Telegram retry loop. Still clear the
      // spinner, without echoing anything that might contain a secret.
      console.error("callback failed:", err && err.name);
      await tg(env, "answerCallbackQuery", {
        callback_query_id: query.id,
        text: "Something went wrong in the bot - check the GitHub run",
        show_alert: true,
      });
    }
    return ok();
  },

  async scheduled(event, env, ctx) {
    // The daily start, off GitHub's cron (which drops runs under load and stays
    // in run.yml as a backup). Firing twice in a day is harmless: run.yml's plan
    // step skips a day that already has a draft. `scheduled` makes the run
    // behave like a GitHub cron run rather than a manual dispatch, so it does
    // not re-ask for approval on a day that is already drafted.
    const res = await dispatch(env, "run.yml", { scheduled: "true" });
    if (!res.ok) {
      const reason = await describe(res);
      // A dead token should surface on the day it dies, not as a missing post.
      await tg(env, "sendMessage", {
        chat_id: env.TELEGRAM_CHAT_ID,
        text: `Daily trigger failed: ${reason}\nGitHub's own cron is still the backup.`,
      });
      throw new Error(`dispatch run.yml failed: ${reason}`);
    }
  },
};

// --- callbacks ---------------------------------------------------------------

async function handleCallback(query, env) {
  const answer = (text, alert = false) =>
    tg(env, "answerCallbackQuery", {
      callback_query_id: query.id,
      ...(text ? { text: text.slice(0, 200) } : {}),
      ...(alert ? { show_alert: true } : {}),
    });

  // Only the owner. The chat id of a private chat is the user's id, so the
  // same secret identifies both.
  if (!query.from || String(query.from.id) !== String(env.TELEGRAM_CHAT_ID)) {
    return answer("Not allowed");
  }

  const parsed = parse(query.data);
  if (!parsed) return answer("Unrecognised button", true);

  const message = query.message;
  if (!message || !message.chat) return answer("This button has expired", true);

  const target = { chat_id: message.chat.id, message_id: message.message_id };
  const original = message.reply_markup || { inline_keyboard: [] };
  const baseText = stripWarning(message.text || "");
  const { action, arg } = parsed;

  // The two retract steps that only rearrange buttons; nothing on GitHub moves.
  if (action === "rt") {
    await tg(env, "editMessageReplyMarkup", { ...target, reply_markup: confirmKeyboard(arg) });
    return answer("Delete the post? Confirm below.");
  }
  if (action === "rx") {
    await tg(env, "editMessageReplyMarkup", { ...target, reply_markup: retractKeyboard(arg) });
    return answer("Kept");
  }

  // Double-tap safety: take the buttons away before anything irreversible, so a
  // second tap - or a Telegram redelivery - has nothing to press.
  await tg(env, "editMessageReplyMarkup", { ...target, reply_markup: { inline_keyboard: [] } });

  let outcome;
  try {
    outcome = await ACTIONS[action](env, arg);
  } catch (err) {
    outcome = { error: String((err && err.message) || err) };
  }

  if (outcome.error) {
    // Put the buttons back so the owner can try again, and say why on the
    // message as well as in the toast - a toast vanishes in two seconds.
    await tg(env, "editMessageText", {
      ...target,
      text: clip(`${baseText}\n\n${WARNING_PREFIX}${outcome.error}`),
      reply_markup: original,
    });
    return answer(outcome.error, true);
  }
  if (outcome.retry) {
    // Not a failure, just early: restore the buttons and leave the text alone.
    await tg(env, "editMessageReplyMarkup", { ...target, reply_markup: original });
    return answer(outcome.retry, true);
  }

  await tg(env, "editMessageText", { ...target, text: clip(`${baseText}\n\n${outcome.status}`) });
  return answer(outcome.toast || outcome.status);
}

const ACTIONS = {
  async ap(env, runId) {
    const pending = await pendingPublish(env, runId);
    if (pending.error) return pending;
    if (!pending.entry) {
      // The publish job only appears once the draft job has finished, which
      // can be a minute after the card lands. Tell "too early" apart from
      // "too late" so an early tap is not mistaken for a dead run.
      const run = await gh(env, "GET", `/actions/runs/${runId}`);
      if (run.ok) {
        const body = await run.json();
        if (body.status !== "completed") {
          return { retry: "Not ready yet - the draft job is still finishing. Try again in a minute." };
        }
      }
      return {
        status: "Nothing is waiting for approval on this run (already approved, rejected or expired)",
        toast: "Nothing is waiting for approval on this run",
      };
    }
    const res = await review(env, runId, pending.entry, "approved", "Approved from Telegram");
    if (!res.ok) return { error: `Approve failed: ${await describe(res)}` };
    return { status: STATUS.ap };
  },

  async sk(env, runId) {
    const result = await skip(env, runId);
    if (result.error) return result;
    return { status: result.noop ? "✖ Nothing to skip - the run had already finished" : STATUS.sk };
  },

  async rg(env, runId) {
    const pending = await pendingPublish(env, runId);
    if (pending.error) return pending;
    if (!pending.entry) {
      // Nothing waiting can mean the day already went out. A regenerate then
      // would draft over a live post, so it has to be retracted first.
      const published = await publishSucceeded(env, runId);
      if (published.error) return published;
      if (published.yes) return { status: ALREADY_PUBLISHED, toast: ALREADY_PUBLISHED };
    }
    const result = await skip(env, runId, pending);
    if (result.error) return result;
    const res = await dispatch(env, "run.yml", { regen: "true" });
    if (!res.ok) return { error: `Skipped, but the regenerate did not start: ${await describe(res)}` };
    return { status: STATUS.rg };
  },

  async rc(env, date) {
    const res = await dispatch(env, "retract.yml", { date });
    if (!res.ok) return { error: `Retract did not start: ${await describe(res)}` };
    return { status: STATUS.rc };
  },
};

// Reject the waiting publish job, or cancel the run when there is no review to
// reject - the wait-timer configuration has no reviewer step at all, and a run
// whose draft job is still going has not reached the gate yet.
async function skip(env, runId, known) {
  const pending = known || (await pendingPublish(env, runId));
  if (pending.error) return pending;
  if (pending.entry && pending.entry.current_user_can_approve !== false) {
    const res = await review(env, runId, pending.entry, "rejected", "Skipped from Telegram");
    if (!res.ok) return { error: `Skip failed: ${await describe(res)}` };
    return {};
  }
  const res = await gh(env, "POST", `/actions/runs/${runId}/cancel`);
  if (res.status === 409) return { noop: true }; // already completed
  if (!res.ok) return { error: `Cancel failed: ${await describe(res)}` };
  return {};
}

// Whether this run's publish job ran to success - i.e. the day is live.
async function publishSucceeded(env, runId) {
  const res = await gh(env, "GET", `/actions/runs/${runId}/jobs`);
  if (!res.ok) return { error: `Could not read the run's jobs: ${await describe(res)}` };
  const body = await res.json();
  const jobs = (body && Array.isArray(body.jobs)) ? body.jobs : [];
  return { yes: jobs.some((j) => j && j.name === ENVIRONMENT && j.conclusion === "success") };
}

async function pendingPublish(env, runId) {
  const res = await gh(env, "GET", `/actions/runs/${runId}/pending_deployments`);
  if (!res.ok) return { error: `Could not read the run: ${await describe(res)}` };
  const list = await res.json();
  const entry = Array.isArray(list)
    ? list.find((d) => d && d.environment && d.environment.name === ENVIRONMENT)
    : undefined;
  return { entry };
}

function review(env, runId, entry, state, comment) {
  return gh(env, "POST", `/actions/runs/${runId}/pending_deployments`, {
    environment_ids: [entry.environment.id],
    state,
    comment,
  });
}

function dispatch(env, workflow, inputs) {
  const body = { ref: env.GH_REF || "main" };
  if (inputs) body.inputs = inputs;
  return gh(env, "POST", `/actions/workflows/${workflow}/dispatches`, body);
}

// --- parsing and keyboards ---------------------------------------------------

function parse(data) {
  if (typeof data !== "string" || data.length > 64) return null;
  const match = /^(ap|sk|rg|rt|rc|rx):(.+)$/.exec(data);
  if (!match) return null;
  const [, action, arg] = match;
  const valid = ["ap", "sk", "rg"].includes(action) ? RUN_ID.test(arg) : isDate(arg);
  return valid ? { action, arg } : null;
}

function isDate(value) {
  if (!DATE.test(value)) return false;
  const d = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
}

function confirmKeyboard(date) {
  return {
    inline_keyboard: [
      [
        { text: "🗑 Yes, delete it", callback_data: `rc:${date}` },
        { text: "Cancel", callback_data: `rx:${date}` },
      ],
    ],
  };
}

function retractKeyboard(date) {
  return { inline_keyboard: [[{ text: "🗑 Retract", callback_data: `rt:${date}` }]] };
}

function stripWarning(text) {
  // A previous failure appended a warning line; a retry replaces it rather
  // than stacking a new one under it.
  const marker = `\n\n${WARNING_PREFIX}`;
  const at = text.lastIndexOf(marker);
  return at === -1 ? text : text.slice(0, at);
}

function clip(text) {
  return text.length <= 4096 ? text : text.slice(0, 4095) + "…";
}

// --- transport ---------------------------------------------------------------

function gh(env, method, path, body) {
  return fetch(`${GH_API}/repos/${env.GH_REPO}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "ai-signals-bot",
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
}

async function describe(res) {
  let detail = "";
  try {
    const body = await res.json();
    detail = body && body.message ? body.message : "";
  } catch {
    // no JSON body
  }
  return `GitHub ${res.status}${detail ? ` - ${detail}` : ""}`.slice(0, 180);
}

// Telegram calls never throw: a failed edit must not stop the GitHub call from
// being reported, and the URL carries the bot token so it is never logged.
async function tg(env, method, payload) {
  try {
    const res = await fetch(`${TG_API}/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) console.warn(`telegram ${method} returned ${res.status}`);
    return res;
  } catch (err) {
    console.warn(`telegram ${method} failed: ${err && err.name}`);
    return null;
  }
}

function ok() {
  return new Response("ok", { status: 200 });
}

// Hash both sides first so the comparison runs over equal-length digests: the
// loop takes the same time whatever the input, and a short guess does not leak
// the secret's length.
async function secretMatches(presented, expected) {
  if (!expected) return false; // unconfigured means closed, never open
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(presented)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  const x = new Uint8Array(a);
  const y = new Uint8Array(b);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}
