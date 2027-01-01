//
// tests/layout/fixtures.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import { test as base } from "@playwright/test";
import { recordHangDiagnostics } from "./hang-diagnostics.mjs";
import { seed, startApp } from "./harness.mjs";

function parseColor(value) {
	const match = /rgba?\(([^)]+)\)/.exec(value);
	if (!match) throw new Error(`unparsable colour: ${value}`);
	const [r, g, b, alpha = "1"] = match[1].split(/[ ,/]+/).filter(Boolean);
	return { rgb: [r, g, b].map(Number), a: alpha.endsWith("%") ? Number.parseFloat(alpha) / 100 : Number(alpha) };
}

const over = (top, below) => top.rgb.map((c, i) => c * top.a + below[i] * (1 - top.a));
const luminance = (rgb) => {
	const [r, g, b] = rgb.map((value) => {
		const c = value / 255;
		return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
	});
	return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

// WCAG 2 contrast of two computed colours: a translucent background sits on white, the foreground on that background.
export function contrastRatio(foreground, background) {
	const below = over(parseColor(background), [255, 255, 255]);
	const [hi, lo] = [luminance(over(parseColor(foreground), below)), luminance(below)].sort((x, y) => y - x);
	return (hi + 0.05) / (lo + 0.05);
}

// Specs share the worker app, so a target created in beforeAll is removed again.
export async function deleteTargets(browser, app, adminState, ids) {
	const context = await browser.newContext({ storageState: adminState });
	try {
		const page = await context.newPage();
		await page.goto(`${app.base}/`, { waitUntil: "load" });
		const failed = await page.evaluate(async (targetIds) => {
			const statuses = [];
			for (const id of targetIds) statuses.push((await window.apiFetch(`/targets/${id}`, { method: "DELETE" })).status);
			return statuses.filter((status) => status !== 200 && status !== 204);
		}, ids.filter((id) => Number.isInteger(id)));
		if (failed.length) throw new Error(`target cleanup failed: ${failed.join(", ")}`);
	} finally {
		await context.close();
	}
}

export const test = base.extend({
	hangDiagnostics: [recordHangDiagnostics, { auto: true }],
	app: [async ({}, use) => {
		const app = await startApp();
		try {
			await use(app);
		} finally {
			await app.stop();
		}
	}, { scope: "worker", timeout: 90_000 }],
	adminState: [async ({ app, browser }, use) => {
		await use(await seed(browser, app));
	}, { scope: "worker", timeout: 90_000 }],
});