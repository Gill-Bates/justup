//
// tests/layout/card-overlays.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Overlays that leave their card stay whole (DESIGN.md DC-CARD-6, section 3.3): an open dropdown menu is hit-testable at
// its corners and a chart tooltip lies inside its canvas, so no card, plot or panel clips either.
import assert from "node:assert/strict";
import { test } from "./fixtures.mjs";
import { waitForVisualStability } from "./harness.mjs";
import { waitForChartReady } from "./test-support.mjs";

const TARGET_PATH = "/ui/targets/4";

test("an open dropdown menu is not clipped by its card @card-overlays", async ({ browser, app, adminState }) => {
	const context = await browser.newContext({ viewport: { width: 390, height: 844 }, storageState: adminState });
	const page = await context.newPage();
	try {
		await page.goto(app.base + TARGET_PATH, { waitUntil: "load" });
		await waitForVisualStability(page);
		await page.click("#target-more-toggle");
		const menu = page.locator(".target-detail-more-menu");
		await menu.waitFor({ state: "visible" });
		await waitForVisualStability(page);
		const result = await menu.evaluate((el) => {
			const r = el.getBoundingClientRect();
			const probes = [[r.left + 2, r.top + 2], [r.right - 2, r.top + 2], [r.left + 2, r.bottom - 2], [r.right - 2, r.bottom - 2]];
			return { hit: probes.map(([x, y]) => { const hit = document.elementFromPoint(x, y); return !!hit && el.contains(hit); }), inside: r.left >= 0 && r.right <= innerWidth && r.top >= 0 };
		});
		assert.deepEqual(result.hit, [true, true, true, true], "every corner of the open menu is on top of the page");
		assert.equal(result.inside, true, "the menu lies inside the viewport");
	} finally {
		await context.close();
	}
});

for (const id of ["chart-combined", "chart-uptime"]) {
	test(`${id} tooltip lies inside its canvas @card-overlays`, async ({ browser, app, adminState }) => {
		const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, storageState: adminState });
		const page = await context.newPage();
		try {
			await page.goto(app.base + TARGET_PATH, { waitUntil: "load" });
			await waitForChartReady(page, id, { withData: true });
			await page.locator(`#${id}`).scrollIntoViewIfNeeded();
			await waitForVisualStability(page);
			// The tooltips open on a data point only; the rightmost points are where a wide one is most likely cut off.
			const points = await page.evaluate((canvasId) => {
				const canvas = document.getElementById(canvasId);
				const rect = canvas.getBoundingClientRect();
				const chart = window.Chart.getChart(canvas);
				return chart.data.datasets.flatMap((dataset, index) => chart.isDatasetVisible(index) ? chart.getDatasetMeta(index).data : [])
					.map((element) => element.tooltipPosition(true))
					.filter(({ x, y }) => Number.isFinite(x) && Number.isFinite(y))
					.sort((a, b) => b.x - a.x).slice(0, 5)
					.map(({ x, y }) => ({ x: rect.left + x, y: rect.top + y }));
			}, id);
			let measured = 0;
			for (const point of points) {
				await page.mouse.move(point.x, point.y, { steps: 4 });
				await page.waitForTimeout(250); // deliberate window: the tooltip may legitimately stay hidden, so there is no state to wait for
				const tip = await page.evaluate((canvasId) => {
					const canvas = document.getElementById(canvasId);
					const t = window.Chart.getChart(canvas).tooltip;
					if (!t || !t.opacity || !t.width) return null;
					return { x: t.x, y: t.y, w: t.width, h: t.height, cw: canvas.clientWidth, ch: canvas.clientHeight };
				}, id);
				if (!tip) continue;
				measured += 1;
				assert.ok(tip.x >= -0.5 && tip.y >= -0.5 && tip.x + tip.w <= tip.cw + 0.5 && tip.y + tip.h <= tip.ch + 0.5, `tooltip cut off: ${JSON.stringify(tip)}`);
			}
			assert.ok(measured > 0, "no tooltip appeared, so nothing was checked");
		} finally {
			await context.close();
		}
	});
}
