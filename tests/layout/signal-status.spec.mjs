//
// tests/layout/signal-status.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { test, expect } from "@playwright/test";
import { startStaticAppServer } from "./test-support.mjs";

for (const width of [320, 1280]) {
for (const next of ['offline', 'unlinked']) {
	test(`Signal initial linked status uses the cache-aware endpoint before ${next} at ${width}px @signal-status`, async ({ page }) => {
		const root = fileURLToPath(new URL("../../", import.meta.url));
		const fragment = readFileSync(new URL("../../app/templates/settings/signal.html", import.meta.url), "utf8")
			.replace(/{#[\s\S]*?#}/g, "").replace(/{%[\s\S]*?%}/g, "").replace(/{{[\s\S]*?}}/g, "");
		const server = await startStaticAppServer({ root, renderPage: () => `<!doctype html><html lang="en"><head>
			<meta name="viewport" content="width=device-width,initial-scale=1"><title>Signal status contract</title>
			<link rel="stylesheet" href="/static/css/bootstrap.min.css"><link rel="stylesheet" href="/static/css/ui.css">
			</head><body><main>${fragment}</main><script src="/static/js/utils/status-badge.js"></script></body></html>` });
		const errors = [];
		page.on("pageerror", error => errors.push(error.message));
		await page.setViewportSize({ width, height: 720 });
		try {
			await page.goto(server.baseUrl);
			await page.addScriptTag({ url: server.baseUrl + "static/js/bootstrap.bundle.min.js" });
			await page.addScriptTag({ url: server.baseUrl + "static/js/utils/warning.js" });
			await page.evaluate(() => {
				window.statusRequests = [];
				window.signalStatusReply = { healthy: true, reachable: true, registered_accounts: ["+49***78"], error: null };
				window.apiFetch = async (url) => {
					window.statusRequests.push(url);
					return { ok: true, status: 200, json: async () => window.signalStatusReply };
				};
				document.getElementById("signal_enabled").checked = true;
			});
			const initialize = () => page.evaluate(async () => {
				const actions = await import("/static/js/settings.signal-actions.js");
				actions.cleanupSignal(); await actions.initSignal();
			});
			await initialize();
			await page.getByRole('button', { name: 'Device Actions', exact: true }).click();
			await expect(page.locator('#signal-setup-collapse')).toHaveClass(/show/);
			await expect(page.locator("#signal-status-badges")).toContainText("Linked");
			await expect(page.locator("#signal-linked-account-section")).toBeVisible();
			await expect(page.locator("#signal-linked-account-section")).toContainText("Account: +49***78");
			await initialize();
			await expect(page.locator("#signal-linked-account-section")).toBeVisible();
			await expect(page.locator("#signal-linked-account-section")).toContainText("Device linked");
			assert.deepEqual(await page.evaluate(() => window.statusRequests),
				["/settings/signal/status", "/settings/signal/status"]);
			await page.evaluate(async state => {
				window.signalStatusReply = state === 'offline'
					? { healthy: false, reachable: false, registered_accounts: [], error: "Synthetic offline" }
					: { healthy: true, reachable: true, registered_accounts: [], error: null };
				await (await import("/static/js/settings.signal-status.js")).loadSignalStatus({ forceRefresh: true });
			}, next);
			await expect(page.locator('#signal-setup-collapse')).toHaveClass(/show/);
			await expect(page.locator("#signal-status-badges")).toContainText(next === 'offline' ? 'Offline' : 'Not linked');
			await expect(page.locator("#signal-linked-account-section")).toBeHidden();
			assert.equal(await page.evaluate(() => window.statusRequests.at(-1)), "/settings/signal/status?refresh=true");
			assert.deepEqual(errors, []);
		} finally { await server.close(); }
	});
}
}
