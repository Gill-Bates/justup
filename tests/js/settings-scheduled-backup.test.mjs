//
// tests/js/settings-scheduled-backup.test.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Scheduled backup card in Settings > Backup: a failed save must not leave an unsaved value on screen.
import assert from "node:assert/strict";
import test from "node:test";

function el() {
  const listeners = {};
  return {
    value: "", checked: false, dataset: {}, textContent: "", disabled: false, children: [],
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener(type, fn) { (listeners[type] ??= []).push(fn); },
    fire: async (type, target) => { for (const fn of listeners[type] ?? []) await fn({ currentTarget: target, preventDefault() {} }); },
    setAttribute() {}, removeAttribute() {},
    appendChild(child) { this.children.push(child); },
    replaceChildren() { this.children = []; },
  };
}
const nodes = {};
for (const id of ["backup-btn", "backup-scheduled-enabled", "backup-scheduled-scope", "backup-retention-days",
  "scheduled-last-backup-time", "scheduled-backups-tbody"]) {
  nodes[id] = el();
}
globalThis.document = {
  readyState: "complete", body: { addEventListener() {} }, addEventListener() {},
  getElementById: (id) => nodes[id] ?? null, querySelector: () => null, querySelectorAll: () => [], createElement: () => el(),
};
const stored = {
  scheduled_enabled: false, scheduled_scope: "settings", retention_days: 30, last_scheduled_backup_at: null,
  backups: [{ filename: "a", content: "settings_metrics_7d", size_bytes: 1, created_at: null }],
};
let offline = false;
globalThis.window = {
  justUpToast: { success() {}, warning() {}, error() {}, info() {} },
  apiFetch: async () => {
    if (offline) throw new Error("offline");
    return { ok: true, status: 200, json: async () => stored };
  },
};

const { initStorage } = await import("../../app/static/js/settings.storage.js");
initStorage();
await new Promise((resolve) => setImmediate(resolve));

test("the list shows each backup's content", () => {
  const [row] = nodes["scheduled-backups-tbody"].children;
  assert.equal(row.children[1].textContent, "Settings + 7 days metrics");
});

test("a save without a server answer reverts the controls", async () => {
  offline = true;
  for (const [id, property, changed, saved] of [
    ["backup-scheduled-enabled", "checked", true, false],
    ["backup-scheduled-scope", "value", "settings_metrics_7d", "settings"],
    ["backup-retention-days", "value", "7", "30"],
  ]) {
    nodes[id][property] = changed;
    await nodes[id].fire("change", nodes[id]);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(nodes[id][property], saved, id);
  }
});
