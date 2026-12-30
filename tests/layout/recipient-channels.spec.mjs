//
// tests/layout/recipient-channels.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// DESIGN.md "Optional field groups": a switched-off notification channel hides its whole field group
// (not just disables it) in the Edit Recipient dialog; the switch keeps focus; validation skips it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test as base } from "@playwright/test";
import { recipientScripts, startStaticAppServer } from "./test-support.mjs";
import { collectPageErrors } from "./page-errors.mjs";
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const MODALS = path.join(ROOT, "app", "templates", "settings", "modals.html");
const SCRIPTS = recipientScripts();
const TOAST_MARKUP = readFileSync(path.join(ROOT, "app", "templates", "base.html"), "utf8")
	.match(/^\t\t<div class="[^"]*\btoast-container\b[^"]*"[^>]*>[\s\S]*?^\t\t<\/div>/m)?.[0];
assert.ok(TOAST_MARKUP, "base.html must contain the shared toast block");
const PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/static/css/bootstrap.min.css"><link rel="stylesheet" href="/static/css/material-icons.css"><link rel="stylesheet" href="/static/css/gentelella-layout.css"><link rel="stylesheet" href="/static/css/ui.css">
</head><body><button type="button" id="opener">Open</button>
${readFileSync(MODALS, "utf8").replace(/\{#[\s\S]*?#\}/g, "")}
${TOAST_MARKUP}
${SCRIPTS.map((src) => `<script src="/static/js/${src}"></script>`).join("")}</body></html>`;
const VIEWPORTS = [
	{ name: "1280x720", width: 1280, height: 720 },
	{ name: "390x844", width: 390, height: 844 },
	{ name: "320x640", width: 320, height: 640 },
	{ name: "css-640x360", width: 640, height: 360 }, // CSS viewport only (DPR 1); no zoom, no text enlargement
];

async function transitionModal(page, modalId, transition) {
	await page.evaluate(async ({ id, action }) => {
		const modal = document.getElementById(id);
		const instance = window.bootstrap.Modal.getOrCreateInstance(modal);
		const eventName = action === "show" ? "shown.bs.modal" : "hidden.bs.modal";
		const settled = new Promise((resolve) => modal.addEventListener(eventName, resolve, { once: true }));
		instance[action]();
		await settled;
	}, { id: modalId, action: transition });
}
const SHOTS = process.env.JUSTUP_CHANNEL_SHOTS;
const test = base.extend({
	base: [async ({}, use) => {
		const server = await startStaticAppServer({ root: ROOT, renderPage: () => PAGE });
		try {
			await use(server.baseUrl);
		} finally {
			await server.close();
		}
	}, { scope: "worker" }],
});
const ID = { signal: "edit-recipient-signal-enabled", email: "edit-recipient-email-enabled" };
// Everything a channel owns; none of it may be reachable or visible while its switch is off.
const GROUP = { signal: ["edit-recipient-phone", "edit-recipient-phone-help", "edit-recipient-test-signal"], email: ["edit-recipient-email", "edit-recipient-email-help", "edit-recipient-test-email"] };
const state = (page) => page.evaluate((groups) => {
	const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
	const out = {};
	for (const [channel, ids] of Object.entries(groups)) out[channel] = ids.map((id) => visible(document.getElementById(id)));
	out.hint = visible(document.getElementById("edit-recipient-test-hint"));
	out.active = document.activeElement?.id;
	return out;
}, GROUP);
const allVisible = (s, channel, expected) => assert.deepEqual(s[channel], [expected, expected, expected], `${channel} group visible=${expected}: ${JSON.stringify(s)}`);
const rgbChannels = (color) => color.match(/[\d.]+/g).slice(0, 3).map(Number);
const relativeLuminance = (color) => {
	const [r, g, b] = rgbChannels(color).map((value) => {
		const channel = value / 255;
		return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
	});
	return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrastRatio = (foreground, background) => {
	const [lighter, darker] = [relativeLuminance(foreground), relativeLuminance(background)].sort((a, b) => b - a);
	return (lighter + 0.05) / (darker + 0.05);
};
const blend = (foreground, background, opacity) => {
	const foregroundChannels = rgbChannels(foreground);
	const backgroundChannels = rgbChannels(background);
	return `rgb(${foregroundChannels.map((value, index) => Math.round(value * opacity + backgroundChannels[index] * (1 - opacity))).join(", ")})`;
};
// Tab through the whole dialog twice and report every id that received focus.
const tabOrder = async (page) => {
	const seen = new Set();
	await page.focus("#edit-recipient-name");
	for (let n = 0; n < 16; n += 1) {
		await page.keyboard.press("Tab");
		seen.add(await page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName));
	}
	return seen;
};
const geometry = (page) => page.evaluate(async () => {
	const de = document.documentElement, modal = document.getElementById("editRecipientModal");
	// Bootstrap emits `shown` from a timer that can fire before a slow engine finished the slide-in;
	// measure the resting geometry only (same rule as the modal audit in harness.mjs).
	for (let i = 0; i < 100 && modal.getAnimations({ subtree: true }).some((a) => a.playState === "running"); i++) await new Promise((r) => setTimeout(r, 30));
	await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
	const content = modal.querySelector(".modal-content").getBoundingClientRect();
	const footer = modal.querySelector(".modal-footer").getBoundingClientRect();
	const body = modal.querySelector(".modal-body");
	const problems = [];
	if (de.scrollWidth > de.clientWidth + 1) problems.push("page overflows horizontally");
	if (body.scrollWidth > body.clientWidth + 1) problems.push("dialog body overflows horizontally");
	if (content.left < -1 || content.right > de.clientWidth + 1 || content.top < -1 || content.bottom > innerHeight + 1) problems.push(`dialog outside the viewport ${JSON.stringify(content)}`);
	if (footer.bottom > innerHeight + 1 || footer.top < -1) problems.push("footer not visible");
	for (const btn of modal.querySelectorAll(".modal-footer .btn")) if (btn.getBoundingClientRect().bottom > innerHeight + 1) problems.push("footer button outside the viewport");
	// A channel row is separated by exactly one rule: no two adjacent visible borders.
	const rows = [...modal.querySelectorAll(".ju-channel")];
	const gaps = rows.map((row) => getComputedStyle(row).borderTopWidth);
	if (new Set(gaps).size !== 1) problems.push(`inconsistent channel separators ${gaps}`);
	return { problems, width: Math.round(content.width) };
});
const shoot = async (page, name, theme, viewport) => {
	if (SHOTS) await page.locator("#editRecipientModal .modal-content").screenshot({ path: path.join(SHOTS, `${name}-${theme}-${viewport}.png`) });
};

test("Add and Edit Recipient separate channel and recipient settings groups @modal @recipient-channels", async ({ page, base }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto(base);
	for (const [modalId, prefix] of [["addRecipientModal", "recipient-"], ["editRecipientModal", "edit-recipient-"]]) {
		await transitionModal(page, modalId, "show");
		const structure = await page.evaluate((namePrefix) => {
			const modal = document.querySelector(`#${namePrefix === "recipient-" ? "addRecipientModal" : "editRecipientModal"}`);
			const groups = [...modal.querySelectorAll("fieldset")];
			const channels = groups.find((group) => group.querySelector("legend")?.textContent.includes("Notification Channels"));
			const settings = groups.find((group) => group.querySelector("legend")?.textContent.trim() === "Recipient Settings");
			const channelSwitches = ["signal", "email"].map((channel) => channels?.querySelector(`#${namePrefix}${channel}-enabled`));
			const settingSwitches = ["enabled", "all-targets"].map((setting) => settings?.querySelector(`#${namePrefix}${setting}`));
			return {
				channels: Boolean(channels && channelSwitches.every(Boolean)),
				settings: Boolean(settings && settingSwitches.every(Boolean)),
				channelHasRecipientSwitches: Boolean(channels?.querySelector(`#${namePrefix}enabled, #${namePrefix}all-targets`)),
				settingBorder: settings ? getComputedStyle(settings).borderTopWidth : "0px",
				separation: channels && settings ? settings.getBoundingClientRect().top - channels.getBoundingClientRect().bottom : -1,
				settingIds: settingSwitches.map((control) => control?.id),
			};
		}, prefix);
		assert.equal(structure.channels, true, `${modalId}: Signal and Email must remain in Notification Channels`);
		assert.equal(structure.settings, true, `${modalId}: recipient-wide switches must be in Recipient Settings`);
		assert.equal(structure.channelHasRecipientSwitches, false, `${modalId}: recipient settings leaked into channels`);
		assert.notEqual(structure.settingBorder, "0px", `${modalId}: recipient settings need a visible section boundary`);
		assert.ok(structure.separation >= 8, `${modalId}: groups are too close (${structure.separation}px)`);
		for (const id of structure.settingIds) {
			const control = page.locator(`#${id}`);
			const before = await control.isChecked();
			await control.focus();
			await page.keyboard.press("Space");
			assert.equal(await control.isChecked(), !before, `${id} must toggle from the keyboard`);
		}
		await transitionModal(page, modalId, "hide");
	}
});

for (const viewport of VIEWPORTS) {
	for (const theme of ["light", "dark"]) {
		test(`Edit Recipient hides the fields of a switched-off channel at ${viewport.name} ${theme} @modal @recipient-channels`, async ({ page, base }) => {
			const errors = [];
			collectPageErrors(page, errors);
			page.on("console", (m) => { if (m.type() === "error" && !m.text().startsWith("Failed to load resource")) errors.push(m.text()); }); // the static harness has no favicon
			await page.setViewportSize({ width: viewport.width, height: viewport.height });
			await page.goto(base);
			await page.evaluate((t) => {
				document.documentElement.setAttribute("data-bs-theme", t);
				window.__patches = [];
				const respond = (body) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
				window.apiFetch = (url, options) => {
					if (options && options.method === "PATCH") { window.__patches.push(JSON.parse(options.body)); return respond({ warnings: [] }); }
					if (url === "/recipients/1") return respond({ id: 1, name: "Martin", is_enabled: true, enable_for_all_targets: false, phone: "", email: "martin@example.com", targets: [] });
					return respond([]);
				};
			}, theme);
			await page.focus("#opener");
			await page.evaluate(() => window.SettingsPage.Recipients.editRecipient(1));
			await page.waitForFunction(() => document.getElementById("editRecipientModal").classList.contains("show") && !document.querySelector(".modal-backdrop.fade:not(.show)"));
			const check = async (label) => {
				const g = await geometry(page);
				assert.deepEqual(g.problems, [], `${label}: ${g.problems.join("; ")}`);
				return g.width;
			};

			// Signal off, Email on (the reported screenshot): only the Signal header remains.
			let s = await state(page);
			allVisible(s, "signal", false);
			allVisible(s, "email", true);
			assert.equal(s.hint, true, "saved-values hint stays while a Send test is visible");
			const order = await tabOrder(page);
			for (const id of GROUP.signal) assert.ok(!order.has(id), `${id} reachable by Tab`);
			assert.ok(order.has(ID.signal) && order.has("edit-recipient-email") && order.has("edit-recipient-test-email"), `tab order ${[...order]}`);
			assert.equal(await page.getAttribute(`#${ID.signal}`, "aria-controls"), "edit-recipient-phone-container");
			assert.equal(await page.getAttribute("#edit-recipient-phone-container", "hidden") !== null, true);
			const width = await check("signal off");
			await shoot(page, "signal-off", theme, viewport.name);

			// Signal on: the group appears, focus stays on the switch, the first field is not focused.
			await page.focus(`#${ID.signal}`);
			await page.keyboard.press("Space");
			s = await state(page);
			allVisible(s, "signal", true);
			assert.equal(s.active, ID.signal, "focus left the switch when the group appeared");
			assert.equal(await check("both on"), width, "dialog width jumped");
			await page.fill("#edit-recipient-phone", "+4915112345678");
			await shoot(page, "both-on", theme, viewport.name);

			// Signal off and on again within the open dialog keeps the entered value; focus stays on the switch.
			await page.focus(`#${ID.signal}`);
			await page.keyboard.press("Space");
			s = await state(page);
			allVisible(s, "signal", false);
			assert.equal(s.active, ID.signal);
			await page.keyboard.press("Space");
			assert.equal(await page.inputValue("#edit-recipient-phone"), "+4915112345678", "value lost on off/on");
			await page.keyboard.press("Space");

			// Both off: at least one channel is required, shown as a field error; hint and groups are hidden.
			await page.focus(`#${ID.email}`);
			await page.keyboard.press("Space");
			s = await state(page);
			allVisible(s, "signal", false);
			allVisible(s, "email", false);
			assert.equal(s.hint, false, "saved-values hint shown without a Send test");
			await page.click("#edit-recipient-btn");
			await page.waitForSelector("#edit-recipient-signal-enabled-field-error");
			assert.match(await page.textContent("#edit-recipient-signal-enabled-field-error"), /at least one notification channel/i);
			assert.equal(await page.evaluate(() => window.__patches.length), 0, "saved without any channel");
			await check("both off");
			await shoot(page, "both-off", theme, viewport.name);

			// Switching a channel on clears the error; saving with only Email sends phone null.
			await page.focus(`#${ID.email}`);
			await page.keyboard.press("Space");
			assert.equal(await page.locator(".ju-field-error:visible").count(), 0, "channel error not cleared");
			s = await state(page);
			allVisible(s, "email", true);
			await page.focus("#edit-recipient-btn");
			await page.keyboard.press("Enter");
			await page.waitForFunction(() => window.__patches.length >= 1);
			const sent = await page.evaluate(() => window.__patches[0]);
			assert.equal(sent.phone, null);
			assert.equal(sent.email, "martin@example.com");
			assert.deepEqual(errors, [], errors.join("\n"));
		});
	}
}

test("Edit Recipient closes on Save before the server answers and reopens on failure @modal @recipient-channels", async ({ page, base }) => {
	const errors = [];
	collectPageErrors(page, errors);
	await page.goto(base);
	await page.evaluate(() => {
		window.__toasts = [];
		window.justUpToast = { show: (m, t) => window.__toasts.push([t, m]) };
		const json = (body) => ({ ok: true, status: 200, json: () => Promise.resolve(body) });
		window.apiFetch = (url, options) => {
			if (options && options.method === "PATCH") {
				return new Promise((resolve) => { window.__finishPatch = resolve; });
			}
			if (url === "/recipients/1") return Promise.resolve(json({ id: 1, name: "Martin", is_enabled: true, enable_for_all_targets: false, phone: "", email: "martin@example.com", targets: [] }));
			return Promise.resolve(json([]));
		};
	});
	await page.evaluate(() => window.SettingsPage.Recipients.editRecipient(1));
	await page.waitForFunction(() => document.getElementById("editRecipientModal").classList.contains("show"));
	await page.click("#edit-recipient-btn");
	await page.waitForFunction(() => !document.getElementById("editRecipientModal").classList.contains("show"));
	assert.equal(await page.evaluate(() => typeof window.__finishPatch), "function", "request still pending");
	await page.evaluate(() => window.__finishPatch({ ok: false, status: 500, headers: new Headers(), text: () => Promise.resolve("boom"), json: () => Promise.resolve({ detail: "Backend exploded" }), clone() { return this; } }));
	await page.waitForFunction(() => document.getElementById("editRecipientModal").classList.contains("show"));
	assert.equal(await page.inputValue("#edit-recipient-name"), "Martin", "form values lost");
	await page.waitForFunction(() => window.__toasts.some(([t]) => t === "danger"));
	assert.equal(await page.isVisible("#edit-recipient-error"), true);
	assert.deepEqual(errors, [], errors.join("\n"));
});

test("mocked Signal lookup warnings reach the create and background edit toast @modal @recipient-channels", async ({ page, base }) => {
	const warning = "Could not verify Signal registration: signal-cli timed out";
	await page.goto(base);
	await page.evaluate((message) => {
		window.__toastCalls = [];
		const show = window.justUpToast.show.bind(window.justUpToast);
		window.justUpToast.show = (text, type) => {
			window.__toastCalls.push([type, text]);
			show(text, type);
		};
		const response = (body, status = 200) => ({ ok: status < 400, status, json: () => Promise.resolve(body) });
		const recipient = { id: 1, name: "Martin", is_enabled: true, enable_for_all_targets: false, phone: "+4915100000001", email: null, targets: [] };
		window.apiFetch = (url, options = {}) => {
			if (url === "/signal/status") return Promise.resolve(response({ reachable: true, registered: true, linked: true }));
			if (url === "/recipients" && options.method === "POST") return Promise.resolve(response({ recipient, warnings: [message] }, 201));
			if (url === "/recipients" && !options.method) return Promise.resolve(response([]));
			if (url === "/recipients/1" && options.method === "PATCH") return Promise.resolve(response({ recipient, warnings: [message] }));
			if (url === "/recipients/1") return Promise.resolve(response(recipient));
			return Promise.resolve(response([]));
		};
	}, warning);

	await transitionModal(page, "addRecipientModal", "show");
	await page.fill("#recipient-name", "Martin");
	await page.check("#recipient-signal-enabled");
	await page.fill("#recipient-phone", "+4915100000001");
	await page.click("#add-recipient-btn");
	await page.waitForFunction(() => window.__toastCalls.length === 1);
	assert.deepEqual(await page.evaluate(() => window.__toastCalls), [["warning", warning]]);
	assert.equal(await page.locator("#global-toast").getAttribute("class").then((value) => value.includes("text-bg-warning")), true);
	assert.equal((await page.locator("#global-toast-body .ju-warning").innerText()).replace(/\s+/g, " ").trim(), `warning ${warning}`);
	assert.equal(await page.locator("#global-toast .btn-close").evaluate((el) => el.classList.contains("btn-close-white")), false);

	await page.evaluate(() => window.SettingsPage.Recipients.editRecipient(1));
	await page.waitForFunction(() => document.getElementById("editRecipientModal").classList.contains("show"));
	await page.fill("#edit-recipient-phone", "+4915100000002");
	await page.click("#edit-recipient-btn");
	await page.waitForFunction(() => window.__toastCalls.length === 2);
	assert.deepEqual(await page.evaluate(() => window.__toastCalls), [["warning", warning], ["warning", warning]]);
	assert.equal((await page.locator("#global-toast-body .ju-warning").innerText()).replace(/\s+/g, " ").trim(), `warning ${warning}`);
});

test("toast text, icons and close controls keep AA contrast in both themes @modal @toast-contrast", async ({ page, base }) => {
	const failures = [];
	await page.goto(base);
	for (const viewport of [{ width: 1280, height: 720 }, { width: 390, height: 844 }]) {
		await page.setViewportSize(viewport);
		for (const theme of ["light", "dark"]) {
			await page.evaluate((value) => document.documentElement.setAttribute("data-bs-theme", value), theme);
			for (const variant of ["success", "danger", "info", "warning"]) {
				await page.evaluate((value) => window.justUpToast.show("Contrast sample", value), variant);
				await page.waitForFunction(() => document.getElementById("global-toast").classList.contains("show"));
				const colors = await page.evaluate(() => {
					const toast = document.getElementById("global-toast");
					const body = document.getElementById("global-toast-body");
					const text = body.querySelector(".ju-warning") || body.querySelector("span:last-child");
					const icon = body.querySelector(".material-icons");
					const close = toast.querySelector(".btn-close");
					return {
						background: getComputedStyle(toast).backgroundColor,
						text: getComputedStyle(text).color,
						icon: getComputedStyle(icon).color,
						close: close.classList.contains("btn-close-white") ? "rgb(255, 255, 255)" : "rgb(0, 0, 0)",
						closeOpacity: Number(getComputedStyle(close).opacity),
					};
				});
				const closeColor = blend(colors.close, colors.background, colors.closeOpacity);
				for (const [part, foreground] of [["text", colors.text], ["icon", colors.icon], ["close", closeColor]]) {
					const ratio = contrastRatio(foreground, colors.background);
					if (ratio < 4.5) failures.push({ viewport, theme, variant, part, ratio: Number(ratio.toFixed(2)), colors });
				}
			}
		}
	}
	assert.deepEqual(failures, [], `toast contrast below 4.5:1: ${JSON.stringify(failures)}`);
});

for (const viewport of VIEWPORTS.slice(0, 3)) {
	test(`shared toast stays at the bottom and dismisses at ${viewport.name} in both themes @modal @toast-position`, async ({ page, base }, testInfo) => {
		const errors = [];
		page.on("pageerror", (error) => errors.push(String(error)));
		page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()); });
		page.on("response", (response) => { if (response.status() >= 500) errors.push(`${response.status()} ${response.url()}`); });
		await page.setViewportSize({ width: viewport.width, height: viewport.height });
		const measurements = [];
		// Both themes share one placement/dismissal audit; tone contrast has its own existing audit.
		for (const theme of ["light", "dark"]) {
			await page.emulateMedia({ colorScheme: theme });
			await page.goto(base);
			await page.evaluate((value) => document.documentElement.setAttribute("data-bs-theme", value), theme);
			const toast = page.locator("#global-toast");
			const container = page.locator(".ui-toast-container");
			await expect(toast).toHaveCount(1);
			await expect(container).toHaveCount(1);
			for (const name of ["position-fixed", "bottom-0", "end-0", "p-3"]) {
				await expect(container).toHaveClass(new RegExp(`\\b${name}\\b`));
			}
			await expect(container).not.toHaveClass(/\btop-0\b/);
			await expect(toast).toHaveAttribute("role", "alert");
			await expect(toast).toHaveAttribute("aria-live", "assertive");
			await expect(toast).toHaveAttribute("aria-atomic", "true");
			await page.evaluate(() => window.justUpToast.show("Settings saved", "success"));
			await expect(toast).toBeVisible();
			await expect(toast).toHaveClass(/\bshow\b/);
			await expect(toast).not.toHaveClass(/\bshowing\b/);
			await page.evaluate(async () => {
				await document.fonts.ready;
				await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
			});
			await expect.poll(() => toast.evaluate((element) => element.getAnimations({ subtree: true })
				.filter((animation) => animation.playState === "running" && Number.isFinite(animation.effect.getComputedTiming().endTime)).length)).toBe(0);
			const geometry = await container.evaluate((element) => {
				const toast = element.querySelector(".toast");
				const styles = getComputedStyle(element);
				return {
					container: element.getBoundingClientRect().toJSON(), toast: toast.getBoundingClientRect().toJSON(),
					position: styles.position, bottom: styles.bottom, zIndex: styles.zIndex,
					paddingBottom: parseFloat(styles.paddingBottom), paddingRight: parseFloat(styles.paddingRight),
					viewport: { width: innerWidth, height: innerHeight },
				};
			});
			measurements.push({ theme, ...geometry });
			const tolerance = 1; // CSS-pixel rounding at viewport and padding boundaries.
			assert.equal(geometry.position, "fixed");
			assert.equal(geometry.bottom, "0px");
			assert.equal(geometry.zIndex, "1080");
			assert.ok(Math.abs(geometry.container.bottom - viewport.height) <= tolerance, JSON.stringify(geometry));
			assert.ok(geometry.container.top > viewport.height / 2, `toast container stretched or top-anchored: ${JSON.stringify(geometry)}`);
			assert.ok(geometry.toast.top > viewport.height / 2 && geometry.toast.left >= 0 && geometry.toast.right <= viewport.width && geometry.toast.bottom <= viewport.height, JSON.stringify(geometry));
			assert.ok(geometry.paddingBottom > 0);
			assert.ok(Math.abs(viewport.height - geometry.toast.bottom - geometry.paddingBottom) <= tolerance, JSON.stringify(geometry));
			if (viewport.width > 576) {
				assert.ok(geometry.paddingRight > 0);
				assert.ok(Math.abs(viewport.width - geometry.toast.right - geometry.paddingRight) <= tolerance, JSON.stringify(geometry));
			} else {
				assert.ok(geometry.container.width <= 360 + tolerance, JSON.stringify(geometry));
				assert.ok(Math.abs((geometry.toast.left + geometry.toast.right) / 2 - viewport.width / 2) <= tolerance, JSON.stringify(geometry));
			}
			const close = toast.getByRole("button", { name: "Close", exact: true });
			await expect(close).toHaveAttribute("type", "button");
			await expect(close).toHaveAttribute("data-bs-dismiss", "toast");
			await expect(close).toHaveClass(/\bbtn-close-white\b/);
			await page.screenshot({ path: testInfo.outputPath(`toast-${theme}.png`) });
			await close.click();
			await expect(toast).toBeHidden();
			await page.evaluate(() => window.justUpToast.show("Settings saved", "success"));
			await expect(toast).toBeVisible();
			await expect(toast).not.toHaveClass(/\bshowing\b/);
			await page.getByRole("button", { name: "Open", exact: true }).focus();
			await page.keyboard.press("Tab");
			await expect(close).toBeFocused();
			await page.keyboard.press("Enter");
			await expect(toast).toBeHidden();
		}
		await testInfo.attach("toast-geometry", { body: JSON.stringify(measurements, null, 2), contentType: "application/json" });
		assert.deepEqual(errors, [], errors.join("\n"));
	});
}

test("Signal switch stays off while the Signal account is not registered @modal @recipient-channels", async ({ page, base }) => {
	const errors = [];
	collectPageErrors(page, errors);
	await page.goto(base);
	await page.evaluate(() => {
		const json = (body) => ({ ok: true, status: 200, json: () => Promise.resolve(body) });
		const rec = (phone) => json({ id: 1, name: "Martin", is_enabled: true, enable_for_all_targets: false, phone, email: "martin@example.com", targets: [] });
		window.__signalRegistered = null;
		window.__signalStatusResolved = false;
		window.__signalStatusCalls = 0;
		window.apiFetch = (url) => {
			if (url === "/signal/status") {
				window.__signalStatusCalls += 1;
				return Promise.resolve({
					ok: true,
					status: 200,
					json: () => {
						window.__signalStatusResolved = true;
						return Promise.resolve({ reachable: true, registered: window.__signalRegistered, linked: true, accounts: [] });
					},
				});
			}
			if (url === "/recipients/1") return Promise.resolve(rec(window.__phone));
			if (url === "/recipients/2") return Promise.resolve(rec(""));
			return Promise.resolve(json([]));
		};
		window.__phone = "";
	});
	await page.evaluate(() => {
		const tab = document.createElement("button");
		tab.id = "signal-tab";
		tab.type = "button";
		tab.addEventListener("click", () => { window.__signalTabClicks = (window.__signalTabClicks || 0) + 1; });
		document.body.prepend(tab);
	});
	// An unknown status leaves the Add switch available because no negative result has been established.
	await transitionModal(page, "addRecipientModal", "show");
	await page.waitForFunction(() => window.__signalStatusResolved);
	assert.equal(await page.isDisabled("#recipient-signal-enabled"), false);
	assert.equal(await page.locator("#recipient-signal-gate").getAttribute("hidden"), "");
	await transitionModal(page, "addRecipientModal", "hide");
	// A definite negative gates Add and its link closes the dialog before opening Signal settings.
	await page.evaluate(() => { window.__signalRegistered = false; window.__signalStatusResolved = false; });
	await transitionModal(page, "addRecipientModal", "show");
	await page.waitForFunction(() => window.__signalStatusResolved && !document.getElementById("recipient-signal-gate").hidden);
	assert.equal(await page.isDisabled("#recipient-signal-enabled"), true);
	await page.click("#recipient-signal-gate [data-open-signal-tab]");
	await page.waitForFunction(() => !document.getElementById("addRecipientModal").classList.contains("show") && window.__signalTabClicks === 1);

	const open = async () => {
		// Bootstrap ignores hide() while the show transition runs, so wait for the shown event.
		await page.evaluate(async () => {
			const modal = document.getElementById("editRecipientModal");
			const shown = new Promise((resolve) => modal.addEventListener("shown.bs.modal", resolve, { once: true }));
			await window.SettingsPage.Recipients.editRecipient(1);
			await shown;
		});
	};
	// No phone saved: the switch is locked and the hint explains why.
	await open();
	await page.waitForSelector("#edit-recipient-signal-gate:not([hidden])");
	assert.equal(await page.isDisabled("#edit-recipient-signal-enabled"), true);
	assert.equal(await page.getAttribute("#edit-recipient-signal-enabled", "aria-disabled"), "true");
	await transitionModal(page, "editRecipientModal", "hide");
	// Signal already active: shown and switchable off, but not back on.
	await page.evaluate(() => { window.__phone = "+4915112345678"; });
	await open();
	await page.waitForSelector("#edit-recipient-signal-gate:not([hidden])");
	assert.equal(await page.isDisabled("#edit-recipient-signal-enabled"), false);
	assert.equal(await page.isChecked("#edit-recipient-signal-enabled"), true);
	await page.uncheck("#edit-recipient-signal-enabled");
	await page.waitForFunction(() => document.getElementById("edit-recipient-signal-enabled").disabled);
	assert.deepEqual(errors, [], errors.join("\n"));
});
