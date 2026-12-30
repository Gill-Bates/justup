//
// tests/js/live-events.test.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const sandbox = { window: {} };
vm.runInNewContext(readFileSync(new URL("../../app/static/js/live-events.js", import.meta.url), "utf8"), sandbox);
const { createLiveClient } = sandbox.window.JustUpLive;

const settle = () => new Promise((resolve) => setImmediate(resolve));

test("a stream that connects while the session check is in flight stays connected", async () => {
  const sources = [];
  let answerSession;
  class FakeEventSource {
    constructor() { this.listeners = {}; sources.push(this); }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    close() {}
  }
  const client = createLiveClient({
    EventSource: FakeEventSource,
    setTimer: () => 1,
    clearTimer: () => {},
    isHidden: () => false,
    dispatchDom: () => {},
    fetchHealth: async () => true,
    fetchSession: () => new Promise((resolve) => { answerSession = resolve; }),
    goLogin: () => {},
    reload: () => {},
  });
  client.start();
  const states = [];
  client.onState((next) => states.push(next));
  // A failed HTTP request starts the recovery while the first stream is still opening.
  client.reportHttpFailure();
  await settle();
  assert.equal(typeof answerSession, "function");
  sources[0].listeners["system.heartbeat"]({ data: "{}" });
  answerSession(200);
  await settle();
  assert.equal(client.state(), "connected");
  assert.deepEqual(states, ["connected"]);
});
