// Run with `npm test` (node --test). No dependencies: fetch is stubbed on
// globalThis, and every outbound call is recorded so the tests can assert on
// exactly what would have reached GitHub and Telegram.

import { test, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";

import worker from "../src/index.js";

const ENV = {
  GH_TOKEN: "gh-test-token",
  GH_REPO: "owner/repo",
  GH_REF: "main",
  TELEGRAM_BOT_TOKEN: "tg-test-token",
  TELEGRAM_CHAT_ID: "4242",
  WEBHOOK_SECRET: "s3cret",
};

const RUN = "123456789";
const DAY = "2026-10-29";
const GH = "https://api.github.com/repos/owner/repo";

const DRAFT_KEYBOARD = {
  inline_keyboard: [
    [
      { text: "✅ Publish", callback_data: `ap:${RUN}` },
      { text: "🔁 Regenerate", callback_data: `rg:${RUN}` },
      { text: "✖ Skip", callback_data: `sk:${RUN}` },
    ],
  ],
};

let calls;
let routes;
const realFetch = globalThis.fetch;

// routes: "METHOD url" -> Response factory. Telegram always answers ok.
function stub() {
  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || "GET";
    const body = init.body ? JSON.parse(init.body) : undefined;
    const call = { method, url: String(url), body, headers: init.headers || {} };
    calls.push(call);
    if (call.url.startsWith("https://api.telegram.org/")) {
      return json({ ok: true, result: true });
    }
    const route = routes[`${method} ${call.url}`];
    if (!route) return json({ message: `unrouted ${method} ${call.url}` }, 404);
    return route(call);
  };
}

function json(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function empty(status) {
  return new Response(null, { status });
}

function update(data, { fromId = 4242, markup = DRAFT_KEYBOARD, text = "APPROVE TO PUBLISH" } = {}) {
  return {
    update_id: 1,
    callback_query: {
      id: "cbq-1",
      from: { id: fromId },
      data,
      message: { message_id: 77, chat: { id: 4242 }, text, reply_markup: markup },
    },
  };
}

function post(body, secret = ENV.WEBHOOK_SECRET) {
  const headers = { "Content-Type": "application/json" };
  if (secret !== null) headers["X-Telegram-Bot-Api-Secret-Token"] = secret;
  return new Request("https://bot.example.workers.dev/", {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
}

const tgCalls = (method) =>
  calls.filter((c) => c.url.startsWith("https://api.telegram.org/") && c.url.endsWith(`/${method}`));
const ghCalls = () => calls.filter((c) => c.url.startsWith("https://api.github.com/"));
const lastAnswer = () => tgCalls("answerCallbackQuery").at(-1).body;

const PENDING = [
  { environment: { id: 11, name: "github-pages" }, current_user_can_approve: true },
  { environment: { id: 99, name: "publish" }, current_user_can_approve: true },
];

beforeEach(() => {
  calls = [];
  routes = {};
  stub();
});

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("a bad or missing secret is refused with 401 and nothing is called", async () => {
  for (const secret of ["wrong", "", null]) {
    const res = await worker.fetch(post(update(`ap:${RUN}`), secret), ENV, {});
    assert.equal(res.status, 401);
  }
  assert.equal(calls.length, 0);
});

test("an unset WEBHOOK_SECRET fails closed", async () => {
  const res = await worker.fetch(post(update(`ap:${RUN}`), ""), { ...ENV, WEBHOOK_SECRET: "" }, {});
  assert.equal(res.status, 401);
});

test("only POST is accepted", async () => {
  const res = await worker.fetch(new Request("https://bot.example.workers.dev/"), ENV, {});
  assert.equal(res.status, 405);
  assert.equal(calls.length, 0);
});

test("updates that are not callback queries are ignored with 200", async () => {
  const res = await worker.fetch(post({ update_id: 2, message: { text: "hi" } }), ENV, {});
  assert.equal(res.status, 200);
  assert.equal(calls.length, 0);
});

test("a tap from anyone but the owner is answered 'Not allowed' and does nothing", async () => {
  const res = await worker.fetch(post(update(`ap:${RUN}`, { fromId: 1 })), ENV, {});
  assert.equal(res.status, 200);
  assert.equal(ghCalls().length, 0);
  assert.equal(tgCalls("editMessageReplyMarkup").length, 0);
  assert.equal(lastAnswer().text, "Not allowed");
});

test("ap approves the publish environment's id, after removing the buttons", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([{ id: 1 }]);

  const res = await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);

  const approve = ghCalls().find((c) => c.method === "POST");
  assert.deepEqual(approve.body, {
    environment_ids: [99],
    state: "approved",
    comment: "Approved from Telegram",
  });
  assert.equal(approve.headers.Authorization, "Bearer gh-test-token");
  assert.equal(approve.headers.Accept, "application/vnd.github+json");
  assert.equal(approve.headers["X-GitHub-Api-Version"], "2022-11-28");
  assert.equal(approve.headers["User-Agent"], "ai-signals-bot");

  // Buttons are gone before GitHub is touched.
  const removeAt = calls.findIndex((c) => c.url.endsWith("/editMessageReplyMarkup"));
  const firstGh = calls.findIndex((c) => c.url.startsWith("https://api.github.com/"));
  assert.ok(removeAt !== -1 && removeAt < firstGh);
  assert.deepEqual(calls[removeAt].body.reply_markup, { inline_keyboard: [] });

  const edit = tgCalls("editMessageText").at(-1).body;
  assert.match(edit.text, /✅ Approved - publishing now$/);
  assert.equal(edit.reply_markup, undefined);
  assert.equal(tgCalls("answerCallbackQuery").length, 1);
});

test("ap with nothing pending on a finished run says so and keeps the buttons off", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`GET ${GH}/actions/runs/${RUN}`] = () => json({ status: "completed" });

  const res = await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);
  assert.equal(ghCalls().filter((c) => c.method === "POST").length, 0);
  assert.equal(lastAnswer().text, "Nothing is waiting for approval on this run");
  // Only the removal; nothing restores them.
  assert.equal(tgCalls("editMessageReplyMarkup").length, 1);
});

test("ap before the publish job exists asks to retry and restores the buttons", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`GET ${GH}/actions/runs/${RUN}`] = () => json({ status: "in_progress" });

  await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  const edits = tgCalls("editMessageReplyMarkup");
  assert.deepEqual(edits.at(-1).body.reply_markup, DRAFT_KEYBOARD);
  assert.match(lastAnswer().text, /Not ready yet/);
});

test("sk rejects the pending publish deployment", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);

  await worker.fetch(post(update(`sk:${RUN}`)), ENV, {});
  const reject = ghCalls().find((c) => c.method === "POST");
  assert.equal(reject.body.state, "rejected");
  assert.deepEqual(reject.body.environment_ids, [99]);
  assert.match(tgCalls("editMessageText").at(-1).body.text, /✖ Skipped$/);
});

test("sk falls back to cancelling the run when nothing is pending (wait-timer mode)", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`POST ${GH}/actions/runs/${RUN}/cancel`] = () => empty(202);

  const res = await worker.fetch(post(update(`sk:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);
  const posts = ghCalls().filter((c) => c.method === "POST");
  assert.deepEqual(posts.map((c) => c.url), [`${GH}/actions/runs/${RUN}/cancel`]);
  assert.match(tgCalls("editMessageText").at(-1).body.text, /✖ Skipped$/);
});

test("sk cancels when the pending entry is a wait timer the owner cannot review", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () =>
    json([{ environment: { id: 99, name: "publish" }, current_user_can_approve: false }]);
  routes[`POST ${GH}/actions/runs/${RUN}/cancel`] = () => empty(202);

  await worker.fetch(post(update(`sk:${RUN}`)), ENV, {});
  const posts = ghCalls().filter((c) => c.method === "POST");
  assert.deepEqual(posts.map((c) => c.url), [`${GH}/actions/runs/${RUN}/cancel`]);
});

test("rg rejects the pending deployment, then dispatches run.yml with regen", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () => empty(204);

  await worker.fetch(post(update(`rg:${RUN}`)), ENV, {});
  const posts = ghCalls().filter((c) => c.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[0].body.state, "rejected");
  assert.equal(posts[1].url, `${GH}/actions/workflows/run.yml/dispatches`);
  assert.deepEqual(posts[1].body, { ref: "main", inputs: { regen: "true" } });
  assert.match(tgCalls("editMessageText").at(-1).body.text, /🔁 Regenerating/);
});

test("rg refuses to regenerate a day whose publish job succeeded", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`GET ${GH}/actions/runs/${RUN}/jobs`] = () =>
    json({ jobs: [
      { name: "draft", conclusion: "success" },
      { name: "publish", conclusion: "success" },
    ] });

  const res = await worker.fetch(post(update(`rg:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);
  assert.equal(ghCalls().filter((c) => c.method === "POST").length, 0);
  const msg = "Already published - retract it first to regenerate";
  assert.equal(lastAnswer().text, msg);
  const edit = tgCalls("editMessageText").at(-1).body;
  assert.match(edit.text, new RegExp(`${msg}$`));
  assert.equal(edit.reply_markup, undefined);
  // Only the removal; the buttons are not restored.
  assert.equal(tgCalls("editMessageReplyMarkup").length, 1);
});

for (const conclusion of ["failure", "cancelled", "skipped"]) {
  test(`rg still regenerates after a publish job that ended '${conclusion}'`, async () => {
    routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
    routes[`GET ${GH}/actions/runs/${RUN}/jobs`] = () =>
      json({ jobs: [{ name: "draft", conclusion: "success" }, { name: "publish", conclusion }] });
    routes[`POST ${GH}/actions/runs/${RUN}/cancel`] = () =>
      json({ message: "Cannot cancel a workflow run that is completed." }, 409);
    routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () => empty(204);

    await worker.fetch(post(update(`rg:${RUN}`)), ENV, {});
    const dispatches = ghCalls().filter((c) => c.url.endsWith("/run.yml/dispatches"));
    assert.equal(dispatches.length, 1);
    assert.deepEqual(dispatches[0].body, { ref: "main", inputs: { regen: "true" } });
    assert.match(tgCalls("editMessageText").at(-1).body.text, /🔁 Regenerating/);
  });
}

test("rg on a waiting run rejects without consulting the jobs", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () => empty(204);

  await worker.fetch(post(update(`rg:${RUN}`)), ENV, {});
  assert.ok(!ghCalls().some((c) => c.url.endsWith("/jobs")));
  // One read of pending, not two.
  assert.equal(ghCalls().filter((c) => c.url.endsWith("/pending_deployments") && c.method === "GET").length, 1);
});

test("rg stays inside the free-plan subrequest budget", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  routes[`GET ${GH}/actions/runs/${RUN}/jobs`] = () => json({ jobs: [{ name: "publish", conclusion: "cancelled" }] });
  routes[`POST ${GH}/actions/runs/${RUN}/cancel`] = () => empty(202);
  routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () => empty(204);

  await worker.fetch(post(update(`rg:${RUN}`)), ENV, {});
  assert.ok(calls.length <= 8, `${calls.length} subrequests`);
});

test("rt only swaps in the confirm buttons and dispatches nothing", async () => {
  const markup = { inline_keyboard: [[{ text: "🗑 Retract", callback_data: `rt:${DAY}` }]] };
  await worker.fetch(post(update(`rt:${DAY}`, { markup })), ENV, {});

  assert.equal(ghCalls().length, 0);
  const edit = tgCalls("editMessageReplyMarkup").at(-1).body;
  assert.deepEqual(edit.reply_markup.inline_keyboard[0].map((b) => b.callback_data), [
    `rc:${DAY}`,
    `rx:${DAY}`,
  ]);
  assert.equal(edit.reply_markup.inline_keyboard[0][0].text, "🗑 Yes, delete it");
  assert.equal(tgCalls("answerCallbackQuery").length, 1);
});

test("rx restores the single Retract button", async () => {
  await worker.fetch(post(update(`rx:${DAY}`)), ENV, {});
  assert.equal(ghCalls().length, 0);
  assert.deepEqual(tgCalls("editMessageReplyMarkup").at(-1).body.reply_markup, {
    inline_keyboard: [[{ text: "🗑 Retract", callback_data: `rt:${DAY}` }]],
  });
});

test("rc dispatches retract.yml with the date", async () => {
  routes[`POST ${GH}/actions/workflows/retract.yml/dispatches`] = () => empty(204);

  await worker.fetch(post(update(`rc:${DAY}`)), ENV, {});
  const posts = ghCalls();
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { ref: "main", inputs: { date: DAY } });
  assert.match(tgCalls("editMessageText").at(-1).body.text, /🗑 Retract started$/);
});

test("malformed callback_data is rejected without touching GitHub", async () => {
  const bad = [
    "ap:12ab",
    "ap:",
    "zz:123",
    "rc:2026-13-45",
    "rc:26-10-29",
    "rt:2026-10-29;rm",
    `sk:${"9".repeat(70)}`,
    "ap:123/../../x",
  ];
  for (const data of bad) {
    calls = [];
    const res = await worker.fetch(post(update(data)), ENV, {});
    assert.equal(res.status, 200, data);
    assert.equal(ghCalls().length, 0, data);
    assert.equal(tgCalls("editMessageReplyMarkup").length, 0, data);
    assert.equal(lastAnswer().text, "Unrecognised button", data);
  }
});

test("a GitHub failure restores the buttons, reports the error and still returns 200", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () =>
    json({ message: "Resource not accessible by personal access token" }, 403);

  const res = await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);

  const edit = tgCalls("editMessageText").at(-1).body;
  assert.deepEqual(edit.reply_markup, DRAFT_KEYBOARD);
  assert.match(edit.text, /⚠ Approve failed: GitHub 403 - Resource not accessible/);
  const answer = lastAnswer();
  assert.equal(answer.show_alert, true);
  assert.match(answer.text, /403/);
});

test("a retry after a failure replaces the warning line instead of stacking it", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);

  const text = "APPROVE TO PUBLISH\n\n⚠ Approve failed: GitHub 500";
  await worker.fetch(post(update(`ap:${RUN}`, { text })), ENV, {});
  assert.equal(
    tgCalls("editMessageText").at(-1).body.text,
    "APPROVE TO PUBLISH\n\n✅ Approved - publishing now",
  );
});

test("a thrown network error still answers the callback and returns 200", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => {
    throw new TypeError("network down");
  };
  const res = await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  assert.equal(res.status, 200);
  assert.equal(tgCalls("answerCallbackQuery").length, 1);
  assert.deepEqual(tgCalls("editMessageText").at(-1).body.reply_markup, DRAFT_KEYBOARD);
});

test("the bot token never appears in a GitHub call", async () => {
  routes[`GET ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json(PENDING);
  routes[`POST ${GH}/actions/runs/${RUN}/pending_deployments`] = () => json([]);
  await worker.fetch(post(update(`ap:${RUN}`)), ENV, {});
  for (const c of ghCalls()) assert.ok(!JSON.stringify(c).includes("tg-test-token"));
});

test("scheduled dispatches run.yml marked as a scheduled run", async () => {
  routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () => empty(204);
  await worker.scheduled({ cron: "13 2 * * *" }, ENV, {});
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].body, { ref: "main", inputs: { scheduled: "true" } });
});

test("a failed scheduled dispatch tells the owner and throws", async () => {
  routes[`POST ${GH}/actions/workflows/run.yml/dispatches`] = () =>
    json({ message: "Bad credentials" }, 401);
  await assert.rejects(worker.scheduled({}, ENV, {}), /Bad credentials/);
  assert.match(tgCalls("sendMessage")[0].body.text, /Daily trigger failed: GitHub 401/);
});
