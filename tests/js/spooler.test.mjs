//
// tests/js/spooler.test.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const src = readFileSync(new URL("../../app/static/js/settings.spooler.js", import.meta.url), "utf8");
const statusBadgeSrc = readFileSync(new URL("../../app/static/js/utils/status-badge.js", import.meta.url), "utf8");

const parseUtcTimestamp = (() => { const w = {}; vm.runInNewContext(readFileSync(new URL("../../app/static/js/utils/utc-time.js", import.meta.url), "utf8"), { window: w }); return w.parseUtcTimestamp; })();
function makeEl(extra = {}) {
  const listeners = {};
  return {
    value: "", textContent: "", innerHTML: "", disabled: false, isConnected: true,
    classList: { contains: () => true },
    addEventListener(type, fn) { (listeners[type] ??= []).push(fn); },
    count: (type) => (listeners[type] ?? []).length,
    fire: (type) => Promise.all((listeners[type] ?? []).map((fn) => fn({ preventDefault() {} }))),
    querySelectorAll: () => [],
    ...extra,
  };
}

function build({ withLive = false } = {}) {
  let dom = {};
  const intervals = new Map();
  let nextTimer = 1;
  const requests = [];
  const liveSubs = [];
  const stateListeners = [];
  let liveState = "connected";
  const live = {
    state: () => liveState,
    subscribe(types, handler, opts) {
      const sub = { types, handler, opts, active: true };
      liveSubs.push(sub);
      return () => { sub.active = false; };
    },
    onState(fn) {
      const entry = { fn, active: true };
      stateListeners.push(entry);
      return () => { entry.active = false; };
    },
    push(event) {
      liveSubs.filter((s) => s.active && s.types.includes(event.type)).forEach((s) => s.handler([event]));
    },
    setState(next) {
      liveState = next;
      stateListeners.filter((s) => s.active).forEach((s) => s.fn(next));
    },
    activeCount: () => liveSubs.filter((s) => s.active).length + stateListeners.filter((s) => s.active).length,
  };
  const ctx = vm.createContext({
    console: { error() {} },
    escapeHtml: (s) => String(s),
    parseUtcTimestamp,
    URLSearchParams,
    AbortController,
    setInterval: (fn) => { intervals.set(nextTimer, fn); return nextTimer++; },
    clearInterval: (id) => intervals.delete(id),
    apiFetch: (url, opts) => new Promise((resolve, reject) => {
      const req = { url, method: opts?.method, signal: opts?.signal, resolve, reject };
      opts?.signal?.addEventListener?.("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
      requests.push(req);
    }),
    confirm: () => true,
    confirmAction: async () => true,
  });
  if (withLive) ctx.JustUpLive = { client: live };
  ctx.window = ctx;
  vm.runInContext(statusBadgeSrc, ctx);
  ctx.document = { getElementById: (id) => dom[id] ?? null, querySelectorAll: () => [] };
  const fragment = () => {
    dom = {};
    for (const id of ["spooler-stat-queue", "spooler-flush-btn",
      "confirm-spooler-clear-log-btn", "spooler-filter-status", "spooler-filter-channel",
      "spooler-log-body", "spooler-pagination", "spooler-log-info", "spooler-pane", "spooler-health-text",
      "spooler-stat-failed", "spooler-stat-sent", "spooler-stat-processing", "spooler-health-dot"]) dom[id] = makeEl();
    return dom;
  };
  return { ctx, fragment, intervals, requests, live, current: () => dom };
}

test("repeated init on the same DOM keeps one listener set and no poller", () => {
  const h = build({ withLive: true });
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  h.ctx._initSpoolerTab();
  h.ctx._initSpoolerTab();
  assert.equal(dom["spooler-filter-status"].count("change"), 1);
  assert.equal(h.intervals.size, 0);
  assert.equal(h.live.activeCount(), 2);
});

test("a replaced fragment is rebound and unsubscribes the previous SSE listeners", () => {
  const h = build({ withLive: true });
  h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  assert.equal(h.live.activeCount(), 2);
  const fresh = h.fragment();
  h.ctx._initSpoolerTab();
  assert.equal(fresh["spooler-filter-status"].count("change"), 1);
  assert.equal(h.intervals.size, 0);
  assert.equal(h.live.activeCount(), 2);
});

test("SSE subscription cleans up once the bound fragment is gone", () => {
  const h = build({ withLive: true });
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  assert.equal(h.live.activeCount(), 2);
  dom["spooler-stat-queue"].isConnected = false;
  h.live.push({ type: "queue.snapshot", data: { pending: 1, failed: 0 } });
  assert.equal(h.live.activeCount(), 0);
});

test("pushed queue.snapshot updates stats, flush state, and filtered log without fetching", () => {
  const h = build({ withLive: true });
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  const before = h.requests.length;
  dom["spooler-filter-status"].value = "failed";
  h.live.push({
    type: "queue.snapshot",
    data: {
      pending: 0, failed: 1, sent: 2, processing: 0, failed_recent: 1, channels: {}, cooldowns: [],
      log: {
        total: 3, complete: true, limit: 200,
        entries: [
          { notification_type: "alert", status: "sent", channel_type: "email", recipient_address: "ok@example", retry_count: 0 },
          { notification_type: "alert", status: "failed", channel_type: "signal", recipient_address: "bad@example", retry_count: 2 },
        ],
      },
    },
  });
  assert.equal(h.requests.length, before);
  assert.equal(dom["spooler-stat-failed"].textContent, "1");
  assert.equal(dom["spooler-stat-sent"].textContent, "2");
  assert.equal(dom["spooler-flush-btn"].disabled, false);
  assert.match(dom["spooler-log-body"].innerHTML, /bad@example/);
  assert.doesNotMatch(dom["spooler-log-body"].innerHTML, /ok@example/);
  h.live.setState("reconnecting");
  assert.match(dom["spooler-health-text"].textContent, /may be stale/);
});

test("an older log response never overwrites a newer one", async () => {
  const h = build();
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  const logs = () => h.requests.filter((r) => r.url.includes("/log"));
  const before = logs().length;
  dom["spooler-filter-status"].value = "failed";
  dom["spooler-filter-status"].fire("change");
  assert.equal(logs().length, before + 1);
  const [older, newer] = logs().slice(-2);
  const body = (name) => ({ ok: true, json: async () => ({ total: 1, entries: [{ notification_type: "alert", status: "sent", channel_type: "email", recipient_address: name, retry_count: 0 }] }) });
  newer.resolve(body("newer@example"));
  await new Promise((r) => setImmediate(r));
  older.resolve(body("older@example"));
  await new Promise((r) => setImmediate(r));
  assert.match(dom["spooler-log-body"].innerHTML, /newer@example/);
  assert.doesNotMatch(dom["spooler-log-body"].innerHTML, /older@example/);
});

test("log timestamps preserve existing UTC and non-UTC offsets", async () => {
  const h = build();
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  const request = h.requests.filter((item) => item.url.includes("/log")).at(-1);
  const timestamps = ["2026-11-01T19:30:00+00:00", "2026-11-01T19:30:00+02:00"];
  request.resolve({ ok: true, json: async () => ({ total: timestamps.length, entries: timestamps.map((updated_at) => ({
    notification_type: "alert", status: "sent", channel_type: "email", recipient_address: "ops@example.com", retry_count: 0, updated_at,
  })) }) });
  await new Promise((resolve) => setImmediate(resolve));
  for (const timestamp of timestamps) {
    const expected = new Date(timestamp).toLocaleString(undefined, {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
    assert.ok(dom["spooler-log-body"].innerHTML.includes(expected));
  }
});
test("failed handoffs with an empty active queue are not shown as healthy", async () => {
  const h = build();
  const dom = h.fragment();
  for (const id of ["spooler-health", "spooler-health-dot", "spooler-health-text"]) dom[id] = makeEl();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  const stats = h.requests.filter((r) => r.url.includes("/stats")).at(-1);
  stats.resolve({ ok: true, json: async () => ({ pending: 0, processing: 0, failed: 3, failed_recent: 3, sent: 5, channels: {}, cooldowns: [] }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.match(dom["spooler-health-text"].textContent, /3 handoff failure/);
  assert.match(dom["spooler-health-dot"].className, /ju-status-dot--danger/);
  assert.equal(dom["spooler-health-dot"].textContent, "");
});
test("old failures outside the 24 h window do not turn the state red", () => {
  const h = build();
  h.fragment();
  vm.runInContext(src, h.ctx);
  const { healthState } = h.ctx._spoolerInternals;
  assert.match(healthState({ pending: 0, processing: 0, failed: 3, failed_recent: 0, cooldowns: [] }).tone, /neutral/);
  assert.match(healthState({ failed: 3, cooldowns: [] }).tone, /^danger$/);
  assert.match(healthState({ failed_recent: 0, max_retry_count: 2, cooldowns: [] }).text, /retried/);
});
test("status labels say accepted/handoff and never claim delivery", () => {
  const h = build();
  h.fragment();
  vm.runInContext(src, h.ctx);
  const { statusBadge } = h.ctx._spoolerInternals;
  for (const status of ["sent", "pending", "failed", "processing", "other"]) assert.doesNotMatch(statusBadge(status, 1), /material-icons|<i\b|<svg/, "a status badge holds no icon");
  assert.match(statusBadge("sent", 0), />\s*Sent<\/span>$/);
  assert.doesNotMatch(statusBadge("sent", 0), /title=/);
  assert.match(statusBadge("pending", 0), /Waiting for handoff/);
  assert.match(statusBadge("pending", 2), /Retrying handoff/);
  assert.match(statusBadge("failed", 3), /Handoff failed/);
  for (const status of ["sent", "pending", "failed", "processing"]) assert.doesNotMatch(statusBadge(status, 1), /[Dd]elivered/);
});

test("channel column is icon-only with an accessible name", () => {
  const h = build();
  h.fragment();
  vm.runInContext(src, h.ctx);
  const { channelIcon } = h.ctx._spoolerInternals;
  for (const [type, icon, name] of [["email", "email", "Email"], ["signal", "chat", "Signal"]]) {
    const html = channelIcon(type);
    assert.match(html, new RegExp(`title="${name}"`));
    assert.match(html, new RegExp(`aria-hidden="true">${icon}</span>`));
    assert.match(html, new RegExp(`<span class="visually-hidden">${name}</span>`));
    assert.equal(html.replace(/<[^>]*>/g, "").replace(icon, "").replace(name, ""), "", "no further visible text");
  }
});

test("status label 'Sent' is used in the template and 'Accepted by server' is gone", () => {
  const tpl = readFileSync(new URL("../../app/templates/settings/spooler.html", import.meta.url), "utf8");
  assert.match(tpl, /<option value="sent">Sent<\/option>/);
  assert.match(tpl, /text-uppercase">Sent<\/div>/);
  assert.doesNotMatch(tpl + src, /Accepted by server/);
});

for (const [eventUrl, expected] of [
  ["/ui/targets/42?from=2026-11-06T09%3A30%3A00Z&to=2026-11-06T11%3A30%3A00Z", true],
  [null, false], ["https://evil.invalid/ui/targets/42?from=x", false],
  ["/ui/targets/420?from=x", false],
]) test(`event links require the matching local target path: ${eventUrl}`, async () => {
  const h = build();
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  const request = h.requests.filter(r => r.url.includes("/log")).at(-1);
  request.resolve({ ok: true, json: async () => ({ total: 1, entries: [{
    target_id: 42, target_name: "Safe target", notification_type: "alert", channel_type: "email",
    status: "sent", recipient_address: "synthetic@example.invalid", event_url: eventUrl,
  }] }) });
  await new Promise(resolve => setImmediate(resolve));
  const html = dom["spooler-log-body"].innerHTML;
  assert(html.includes(expected ? eventUrl : 'href="/ui/targets/42"'));
  assert.equal(html.includes("Event unavailable"), !expected);
  assert(!html.includes("evil.invalid"));
});

test("a deleted target has no fabricated target or event link", async () => {
  const h = build();
  const dom = h.fragment();
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  h.requests.filter(r => r.url.includes("/log")).at(-1).resolve({ ok: true, json: async () => ({ total: 1, entries: [{
    target_id: 42, target_name: null, notification_type: "alert", channel_type: "email", status: "sent", event_url: null,
  }] }) });
  await new Promise(resolve => setImmediate(resolve));
  assert(dom["spooler-log-body"].innerHTML.includes("Target unavailable"));
  assert(!dom["spooler-log-body"].innerHTML.includes('href="/ui/targets/42'));
});

test("a log page beyond the shrunken total reloads the last valid page once", async () => {
  const h = build();
  const dom = h.fragment();
  let onPageClick = null;
  dom["spooler-pagination"].querySelectorAll = () => [{
    getAttribute: () => "2",
    addEventListener: (type, fn) => { onPageClick = fn; },
  }];
  vm.runInContext(src, h.ctx);
  h.ctx._initSpoolerTab();
  const logs = () => h.requests.filter((r) => r.url.includes("/log"));
  const tick = () => new Promise((r) => setImmediate(r));
  const entry = { notification_type: "alert", status: "sent", channel_type: "email", recipient_address: "ops@example", retry_count: 0 };
  logs().at(-1).resolve({ ok: true, json: async () => ({ total: 150, entries: [entry] }) });
  await tick();
  onPageClick.call({ getAttribute: () => "2" }, { preventDefault() {} });
  assert.match(logs().at(-1).url, /offset=100/);
  logs().at(-1).resolve({ ok: true, json: async () => ({ total: 10, entries: [] }) });
  await tick();
  assert.match(logs().at(-1).url, /offset=0/);
  const count = logs().length;
  logs().at(-1).resolve({ ok: true, json: async () => ({ total: 10, entries: [entry] }) });
  await tick();
  assert.equal(logs().length, count, "no further reload");
  assert.match(dom["spooler-log-body"].innerHTML, /ops@example/);
});

const tick = () => new Promise((resolve) => setImmediate(resolve));
const statsReply = (data, ok = true) => ({ ok, json: async () => data });
const statsRequest = (h) => h.requests.filter((request) => request.url.endsWith("/stats")).at(-1);
const freshStats = (pending, failed, extra = {}) => ({ pending, failed, processing: 0, sent: 0, channels: {}, ...extra });

test("flush is disabled before known stats and sent/processing logs cannot enable it", async () => {
  const h = build(); const dom = h.fragment(); vm.runInContext(src, h.ctx);
  assert.equal(dom["spooler-flush-btn"].disabled, true);
  statsRequest(h).resolve(statsReply(freshStats(0, 0, { sent: 8, processing: 4, failed_recent: 3 })));
  await tick();
  assert.equal(dom["spooler-flush-btn"].disabled, true);
  await dom["spooler-flush-btn"].fire("click");
  assert.equal(h.requests.some((request) => request.url.endsWith("/flush")), false);
});

for (const [pending, failed] of [[1, 0], [0, 1]]) {
  test(`flush accepts known queue counts ${pending}/${failed} and waits for post-delete stats`, async () => {
    const h = build(); const dom = h.fragment(); vm.runInContext(src, h.ctx);
    statsRequest(h).resolve(statsReply(freshStats(pending, failed))); await tick();
    assert.equal(dom["spooler-flush-btn"].disabled, false);
    const action = dom["spooler-flush-btn"].fire("click"); await tick();
    assert.equal(dom["spooler-flush-btn"].disabled, true);
    await dom["spooler-flush-btn"].fire("click");
    const deletes = h.requests.filter((request) => request.url.endsWith("/flush"));
    assert.equal(deletes.length, 1); assert.equal(deletes[0].method, "DELETE");
    deletes[0].resolve(statsReply({ deleted: 1 })); await tick();
    assert.equal(dom["spooler-flush-btn"].disabled, true);
    statsRequest(h).resolve(statsReply(freshStats(0, 0))); await action;
    assert.equal(dom["spooler-flush-btn"].disabled, true);
  });
}

for (const data of [null, {}, { pending: -1, failed: 0 }, { pending: "1", failed: 0 }, { pending: 0, failed: 0.5 }]) {
  test(`invalid stats disable flush and expose unavailable state: ${JSON.stringify(data)}`, async () => {
    const h = build(); const dom = h.fragment(); vm.runInContext(src, h.ctx);
    statsRequest(h).resolve(statsReply(data)); await tick();
    assert.equal(dom["spooler-flush-btn"].disabled, true);
    assert.equal(dom["spooler-health-text"].textContent, "Queue status unavailable");
  });
}

test("a newer empty/error snapshot wins over an older pending response", async () => {
  const h = build(); const dom = h.fragment(); vm.runInContext(src, h.ctx);
  const older = statsRequest(h); h.ctx._initSpoolerTab();
  statsRequest(h).resolve(statsReply(freshStats(0, 0))); await tick();
  older.resolve(statsReply(freshStats(2, 0))); await tick();
  assert.equal(dom["spooler-flush-btn"].disabled, true);
  h.ctx._initSpoolerTab(); statsRequest(h).resolve(statsReply({}, false)); await tick();
  assert.equal(dom["spooler-health-text"].textContent, "Queue status unavailable");
});

test("stats from a replaced fragment do not enable the current button", async () => {
  const h = build(); h.fragment(); vm.runInContext(src, h.ctx);
  const older = statsRequest(h); const current = h.fragment(); h.ctx._initSpoolerTab();
  older.resolve(statsReply(freshStats(2, 0))); await tick();
  assert.equal(current["spooler-flush-btn"].disabled, true);
  statsRequest(h).resolve(statsReply(freshStats(0, 1))); await tick();
  assert.equal(current["spooler-flush-btn"].disabled, false);
});

test("a vanished queue during confirmation cannot dispatch a deletion", async () => {
  const h = build(); const dom = h.fragment(); let confirm;
  h.ctx.confirmAction = () => new Promise((resolve) => { confirm = resolve; });
  vm.runInContext(src, h.ctx); statsRequest(h).resolve(statsReply(freshStats(1, 0))); await tick();
  const action = dom["spooler-flush-btn"].fire("click"); await tick();
  h.ctx._initSpoolerTab(); statsRequest(h).resolve(statsReply(freshStats(0, 0))); await tick();
  confirm(true); await tick();
  assert.equal(h.requests.some((request) => request.url.endsWith("/flush")), false);
  statsRequest(h).resolve(statsReply(freshStats(0, 0))); await action;
});

test("failed deletion keeps the button disabled until an authoritative recovery", async () => {
  const h = build(); const dom = h.fragment();
  h.ctx.JuApiError = { message: () => "Synthetic refusal" };
  vm.runInContext(src, h.ctx); statsRequest(h).resolve(statsReply(freshStats(1, 0))); await tick();
  const action = dom["spooler-flush-btn"].fire("click"); await tick();
  h.requests.find((request) => request.url.endsWith("/flush")).resolve(statsReply({}, false)); await tick();
  statsRequest(h).reject(new TypeError("offline")); await action;
  assert.equal(dom["spooler-flush-btn"].disabled, true);
  h.ctx._initSpoolerTab(); statsRequest(h).resolve(statsReply(freshStats(0, 1))); await tick();
  assert.equal(dom["spooler-flush-btn"].disabled, false);
});
