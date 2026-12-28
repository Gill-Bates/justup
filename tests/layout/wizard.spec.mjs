//
// tests/layout/wizard.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import assert from "node:assert/strict";
import { test as baseTest } from "./fixtures.mjs";

const test = baseTest.extend({
	storageState: async ({ adminState }, use) => {
		await use(adminState);
	},
});
// A stuck step fails after a minute instead of the 3-minute default.
test.setTimeout(60_000);
// Check-step progressive disclosure of the target wizard: fields appear only for active checks.
const HTTP_FIELDS = ["#wizard-http-url", "#wizard-method", "#wizard-codes"];
const TLS_FIELDS = ["#wizard-ignore-cert"];
const TCP_FIELDS = ["#wizard-tcp-summary"];
const TOGGLES = { http: "#wizard-http", ping: "#wizard-ping", tcp: "#wizard-tcp", cert: "#wizard-cert" };
const VIEWPORTS = [{ name: "390x844", width: 390, height: 844 }, { name: "320x640", width: 320, height: 640 }, { name: "1280x720", width: 1280, height: 720 }];
const SCAN_ID = "123e4567-e89b-12d3-a456-426614174000";

async function stubPortScan(page) {
	await page.route("**/network-scans**", async route => {
		const method = route.request().method();
		if (method === "DELETE") return route.fulfill({ status: 204 });
		const job = {
			id: SCAN_ID, host: "mail.example.org", protocols: ["tcp", "udp"],
			status: method === "POST" ? "queued" : "completed",
			result: method === "POST" ? null : {
				hosts: [{ address: "mail.example.org", status: "up", ports: [
					{ protocol: "tcp", port: 443, state: "open", service: { name: "https", method: "probed" } },
					{ protocol: "udp", port: 53, state: "open", service: { name: "domain", method: "probed" } },
					{ protocol: "udp", port: 161, state: "open|filtered", service: { name: "snmp", method: "table" } },
				] }], complete: true,
			}
		};
		return route.fulfill({ status: method === "POST" ? 202 : 200, contentType: "application/json", body: JSON.stringify(job) });
	});
}

// Ports are typed into the one visible picker input and added with Enter.
async function typePorts(page, text) {
	const input = page.locator("#wizard-manual-ports");
	await input.fill(text);
	await input.press("Enter");
}
async function openChecksStep(page, app, { profile, address, ports }) {
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator(`input[name="profile"][value="${profile}"]`).check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill(address);
	if (ports) await typePorts(page, ports);
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	await page.locator("#wizard-advanced > summary").click();
}

async function reachableIds(page) {
	// Walk the whole tab order of the checks step and collect the ids that receive focus.
	await page.locator("#step-checks-title").focus();
	const ids = new Set();
	for (let index = 0; index < 40; index += 1) {
		await page.keyboard.press("Tab");
		const id = await page.evaluate(() => document.activeElement?.id || "");
		if (id) ids.add(id);
		if (id === "wizard-next") break;
	}
	return ids;
}


test("TCP target: HTTP and TLS fields are not rendered or reachable, the port field is @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "tcp", address: "tcp.example.org", ports: "22,443" });
	assert.equal(await page.locator("#wizard-tcp").isChecked(), true);
	assert.equal(await page.locator("#wizard-http").isChecked(), false);
	for (const selector of [...HTTP_FIELDS, ...TLS_FIELDS]) {
		assert.equal(await page.locator(selector).isHidden(), true, `${selector} must be hidden`);
	}
	for (const selector of TCP_FIELDS) assert.equal(await page.locator(selector).isVisible(), true, `${selector} must be visible`);
	assert.equal(await page.locator("#wizard-group-tcp input[type=text]").count(), 0, "step 3 has no second port input");
	assert.equal(await page.locator("#wizard-extra-ports").count(), 0);
	assert.match(await page.locator("#wizard-tcp-summary").innerText(), /TCP ports:\s*22, 443/);
	const reachable = await reachableIds(page);
	for (const selector of [...HTTP_FIELDS, ...TLS_FIELDS]) {
		assert.equal(reachable.has(selector.slice(1)), false, `${selector} must not be in the tab order`);
	}
	assert.equal(await page.getByRole("button", { name: "Edit ports" }).first().isVisible(), true);
	// Interval, retries, retention and auto-close stay available.
	for (const id of ["wizard-interval", "wizard-retries", "wizard-alert-delay", "wizard-retention", "wizard-auto-close"]) {
		assert.equal(reachable.has(id), true, `${id} stays reachable`);
	}
});

async function enablePingAndContinue(page) {
	await page.locator(TOGGLES.ping).setChecked(true, { force: true });
	await page.getByRole("button", { name: "Continue" }).click();
}

test("Down Alert Delay shows the default 5 min from the preview, is not sent unchanged and appears in the review @wizard", async ({ app, page }) => {
	const previews = [];
	page.on("request", (request) => {
		if (request.method() === "POST" && new URL(request.url()).pathname === "/targets/preview") previews.push(request.postDataJSON());
	});
	await openChecksStep(page, app, { profile: "custom", address: "delay-default.example.org" });
	const delay = page.locator("#wizard-alert-delay");
	assert.equal(await delay.isVisible(), true);
	assert.equal(await delay.inputValue(), "5", "the default comes from the preview");
	assert.equal(await delay.getAttribute("min"), "1");
	assert.equal(await delay.getAttribute("max"), "10");
	assert.equal(await page.getByLabel("Down alert delay (minutes)").count(), 1, "the field has a label with its unit");
	await enablePingAndContinue(page);
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
	assert.equal(previews.length, 2);
	assert.equal("down_alert_delay_minutes" in previews[1].overrides, false, "an untouched field sends no override");
	await page.getByRole("button", { name: "Continue" }).click();
	assert.match(await page.locator("#wizard-summary").innerText(), /Down alert delay\s*5 min/);
});

test("a changed Down Alert Delay is sent as an override and shown in the review @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "custom", address: "delay-override.example.org" });
	await page.locator("#wizard-alert-delay").fill("7");
	const previewed = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/targets/preview" && request.postDataJSON().overrides?.down_alert_delay_minutes === 7);
	await enablePingAndContinue(page);
	await previewed;
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Continue" }).click();
	assert.match(await page.locator("#wizard-summary").innerText(), /Down alert delay\s*7 min/);
	let body = null;
	await page.route("**/targets", async route => {
		if (route.request().method() !== "POST") return route.fallback();
		body = route.request().postDataJSON();
		return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "stop" }) });
	});
	await page.getByRole("button", { name: "Start monitoring" }).click();
	await page.locator("#wizard-error:not(.d-none)").waitFor();
	assert.equal(body.down_alert_delay_minutes, 7);
});

test("a Down Alert Delay outside 1 to 10 blocks Continue with a field error @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "custom", address: "delay-invalid.example.org" });
	await page.locator(TOGGLES.ping).setChecked(true, { force: true });
	const delay = page.locator("#wizard-alert-delay");
	for (const value of ["0", "11", ""]) {
		await delay.fill(value);
		await page.getByRole("button", { name: "Continue" }).click();
		assert.equal(await page.locator("#step-checks-title").isVisible(), true, `"${value}" keeps the checks step open`);
		assert.equal(await delay.getAttribute("aria-invalid"), "true", `"${value}" marks the field invalid`);
		assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-alert-delay");
	}
	await delay.fill("10");
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
});


test("ports are entered once: the checks step shows a summary and an Edit ports action @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "tcp", address: "once.example.org", ports: "25" });
	assert.match(await page.locator("#wizard-tcp-summary").innerText(), /TCP ports:\s*25/);
	await page.getByRole("button", { name: "Edit ports" }).click();
	await page.locator("#step-address-title").waitFor({ state: "visible" });
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-manual-ports", "the visible manual input is focused");
	await typePorts(page, "587");
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	assert.match(await page.locator("#wizard-tcp-summary").innerText(), /TCP ports:\s*25, 587/);
	// Back keeps working and the ports survive the round trip.
	await page.getByRole("button", { name: "Back" }).click();
	assert.equal(await page.locator("#wizard-ports").inputValue(), "25,587");
	assert.deepEqual(await page.locator("[data-port-chips] .tag-input__text").allInnerTexts(), ["TCP 25", "TCP 587"]);
});

test("TCP on without a port blocks Continue with an inline error and a jump action @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "custom", address: "none.example.org" });
	await page.locator(TOGGLES.tcp).setChecked(true, { force: true });
	assert.match(await page.locator("#wizard-tcp-summary").innerText(), /None chosen yet/);
	assert.equal(await page.locator("#wizard-ports").inputValue(), "", "no port is invented");
	await page.getByRole("button", { name: "Continue" }).click();
	assert.match(await page.locator("#wizard-tcp-summary-error").innerText(), /Choose at least one TCP port\./);
	assert.equal(await page.locator("#step-checks-title").isVisible(), true, "still on the checks step");
	assert.equal(await page.evaluate(() => document.activeElement?.dataset.editPorts), "tcp");
	await page.getByRole("button", { name: "Edit ports" }).click();
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-manual-ports");
});

test("address-step port errors focus the visible input, never a hidden backing field @wizard", async ({ app, page }) => {
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator('input[name="profile"][value="tcp"]').check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill("focus.example.org");
	await page.getByRole("button", { name: "Continue" }).click();
	assert.equal(await page.locator("#step-address-title").isVisible(), true, "still on the address step");
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-manual-ports");
	assert.equal(await page.locator("#wizard-manual-ports").getAttribute("aria-invalid"), "true");
	assert.match(await page.locator("#wizard-manual-ports-field-error").innerText(), /Choose at least one TCP or UDP port/);
	assert.equal(await page.locator("#wizard-manual-ports-field-error").getAttribute("role"), null, "a field error carries no role (DC-FORM-11)");
	assert.match(await page.locator("#wizard-manual-ports").getAttribute("aria-describedby"), /wizard-manual-ports-field-error/);
	assert.equal(await page.locator("#wizard-error").isVisible(), false, "a field error is not repeated in the request-level alert");
	// Text that was typed but not added is taken over; invalid text blocks Continue at the same input.
	await page.locator("#wizard-manual-ports").fill("70000");
	await page.getByRole("button", { name: "Continue" }).click();
	assert.equal(await page.locator("#step-address-title").isVisible(), true);
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-manual-ports");
	assert.match(await page.locator("#wizard-manual-ports-field-error").innerText(), /70000/);
	await page.locator("#wizard-manual-ports").fill("8443");
	assert.equal(await page.locator("#wizard-manual-ports").getAttribute("aria-invalid"), null, "typing clears the error state");
	assert.equal(await page.locator("#wizard-manual-ports-field-error").count(), 0);
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	assert.equal(await page.locator("#wizard-ports").inputValue(), "8443", "pending text counts as chosen");
});

test("a port check on a website profile reveals the port fields from Edit ports @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "website", address: "https://site.example.org/" });
	await page.locator(TOGGLES.tcp).setChecked(true, { force: true });
	await page.getByRole("button", { name: "Edit ports" }).click();
	assert.equal(await page.locator("#wizard-manual-ports").isVisible(), true);
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-manual-ports");
});

test("the submitted payload keeps tcp_ports and udp_ports from the address step @wizard", async ({ app, page }) => {
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator('input[name="profile"][value="custom"]').check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill("payload.example.org");
	await typePorts(page, "22, 443 udp:53");
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	await page.locator(TOGGLES.tcp).setChecked(true, { force: true });
	await page.locator("#wizard-udp").setChecked(true, { force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Continue" }).click();
	let body = null;
	await page.route("**/targets", async route => {
		if (route.request().method() !== "POST") return route.fallback();
		body = route.request().postDataJSON();
		return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "stop" }) });
	});
	await page.getByRole("button", { name: "Start monitoring" }).click();
	await page.locator("#wizard-error:not(.d-none)").waitFor();
	assert.equal(body.tcp_ports, "22,443");
	assert.equal(body.udp_ports, "53");
});

test("toggles show and hide their field groups, with keyboard and announcement @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "tcp", address: "toggle.example.org", ports: "443" });
	await page.locator(TOGGLES.http).focus();
	await page.keyboard.press("Space");
	for (const selector of [...HTTP_FIELDS, ...TLS_FIELDS]) {
		assert.equal(await page.locator(selector).isVisible(), true, `${selector} visible with HTTP`);
	}
	assert.match(await page.locator("#wizard-checks-status").innerText(), /HTTP/i);
	assert.equal(await page.evaluate(() => document.activeElement?.id), "wizard-http", "focus stays on the toggle");
	await page.keyboard.press("Space");
	for (const selector of [...HTTP_FIELDS, ...TLS_FIELDS]) {
		assert.equal(await page.locator(selector).isHidden(), true, `${selector} hidden again`);
	}
	for (let mask = 0; mask < 16; mask += 1) {
		const state = { http: Boolean(mask & 1), ping: Boolean(mask & 2), tcp: Boolean(mask & 4), cert: Boolean(mask & 8) };
		for (const [key, selector] of Object.entries(TOGGLES)) await page.locator(selector).setChecked(state[key], { force: true });
		for (const selector of HTTP_FIELDS) assert.equal(await page.locator(selector).isVisible(), state.http, `${selector} for mask ${mask}`);
		for (const selector of TLS_FIELDS) assert.equal(await page.locator(selector).isVisible(), state.http || state.cert, `${selector} for mask ${mask}`);
		for (const selector of TCP_FIELDS) assert.equal(await page.locator(selector).isVisible(), state.tcp, `${selector} for mask ${mask}`);
	}
});

test("the review shows only values of active checks @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "tcp", address: "review.example.org", ports: "22" });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Continue" }).click();
	const summary = await page.locator("#wizard-summary").innerText();
	assert.doesNotMatch(summary, /HTTP method|Ignore certificate errors|Full URL/i);
	assert.match(summary, /TCP ports/i);
});

test("discovered TCP and UDP ports can be selected without saving the wizard @wizard", async ({ app, page }) => {
	await stubPortScan(page);
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator('input[name="profile"][value="custom"]').check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill("mail.example.org");
	await typePorts(page, "22");
	await page.locator("[data-scan-discover] > summary").click();
	await page.locator('[data-scan-protocol="udp"]').check();
	await page.getByRole("button", { name: "Scan ports" }).click();
	await page.locator("[data-scan-results]").waitFor({ state: "visible" });
	assert.equal(await page.locator("[data-scan-results] input:checked").count(), 2, "confirmed ports are preselected, uncertain UDP is not");
	await page.locator("[data-scan-other] > summary").click();
	await page.getByRole("checkbox", { name: /UDP 161/ }).check();
	await page.getByRole("button", { name: "Add selected ports (3)" }).click();
	assert.equal(await page.locator("#wizard-ports").inputValue(), "22,443");
	assert.equal(await page.locator("#wizard-udp-ports").inputValue(), "53,161");
	assert.equal(await page.locator("#wizard-tcp").isChecked(), true);
	assert.equal(await page.locator("#wizard-udp").isChecked(), true);
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	assert.match(await page.locator("#wizard-tcp-summary").innerText(), /22, 443/);
	assert.match(await page.locator("#wizard-udp-summary").innerText(), /53, 161/);
	await page.getByRole("button", { name: "Back" }).click();
	assert.equal(await page.locator('[name="network_scan_id"]').inputValue(), SCAN_ID);
});

test("discovered ports preserve manual entries in target edit @wizard", async ({ app, page }) => {
	await stubPortScan(page);
	await page.goto(`${app.base}/ui/targets/1/edit`);
	// The host lives on the General tab; the port settings on the Network tab.
	await page.locator("#host-input").fill("mail.example.org");
	await page.locator("#target-network-tab").click();
	await page.locator("#enable_tcp_connect").check();
	await page.locator("#tcp_ports_input").fill("22");
	await page.locator("#tcp_ports_input").press("Enter");
	await page.locator("#enable_udp_scan").check();
	await page.locator("#udp_ports").fill("161");
	await page.locator("[data-scan-discover] > summary").click();
	await page.locator('[data-scan-protocol="udp"]').check();
	await page.getByRole("button", { name: "Scan ports" }).click();
	await page.locator("[data-scan-results]").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Add selected ports (2)" }).click();
	assert.match(await page.locator("#tcp_ports").inputValue(), /(?:^|,)22(?:,|$)/);
	assert.match(await page.locator("#tcp_ports").inputValue(), /(?:^|,)443(?:,|$)/);
	assert.equal(await page.locator("#udp_ports").inputValue(), "53,161");
	assert.equal(await page.locator('[name="network_scan_id"]').inputValue(), SCAN_ID);
});

test("the address step scrolls as one region with a long chip list and the actions stay reachable @wizard", async ({ app, page }) => {
	await page.setViewportSize({ width: 320, height: 640 });
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator('input[name="profile"][value="custom"]').check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill("scroll.example.org");
	await typePorts(page, Array.from({ length: 60 }, (_, index) => 2000 + index).join(" "));
	const regions = await page.evaluate(() => [...document.querySelectorAll("body *")]
		.filter((node) => node.offsetParent !== null && ["auto", "scroll"].includes(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight + 1)
		.map((node) => node.className || node.tagName));
	assert.equal(regions.filter((name) => String(name).includes("target-wizard-step")).length, 1, `the wizard step scrolls: ${regions}`);
	assert.deepEqual(regions.filter((name) => !String(name).includes("target-wizard-step") && !/ju-content|main/.test(String(name))), [], "no nested vertical scroll region");
	for (const name of ["Back", "Continue"]) {
		const box = await page.getByRole("button", { name }).boundingBox();
		assert.ok(box && box.y + box.height <= 640 + 1, `${name} stays reachable`);
	}
	assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), true);
});
for (const viewport of VIEWPORTS) {
	for (const theme of ["light", "dark"]) {
		test(`checks step fits ${viewport.name} in ${theme} with HTTP and TCP active @wizard`, async ({ app, page }) => {
			await page.setViewportSize({ width: viewport.width, height: viewport.height });
			await openChecksStep(page, app, { profile: "custom", address: "https://fit.example.org/", ports: "443" });
			await page.evaluate((value) => document.documentElement.setAttribute("data-bs-theme", value), theme);
			await page.locator(TOGGLES.tcp).setChecked(true, { force: true });
			await page.locator(TOGGLES.http).setChecked(true, { force: true });
			for (const selector of [...HTTP_FIELDS, ...TCP_FIELDS]) {
				const box = await page.locator(selector).boundingBox();
				assert.ok(box && box.x >= 0 && box.x + box.width <= viewport.width + 1, `${selector} inside the ${viewport.name} viewport`);
			}
			assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), true, "no horizontal page overflow");
		});
	}
}
// Port discovery needs the Nmap worker: while it is down the scan cannot start and the reason is on screen.
const WORKER_DOWN = { available: false, state: "unavailable", message: "Nmap scan worker is unavailable", detail: "" };
const WORKER_UP = { available: true, state: "ready", message: "", detail: "" };
async function stubWorkerStatus(page, worker) {
	// Registered after stubPortScan so it wins for /network-scans/status.
	await page.route("**/network-scans/status", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(worker.current) }));
}
function countScanStarts(page) {
	const starts = { count: 0 };
	page.on("request", request => { if (request.method() === "POST" && request.url().endsWith("/network-scans")) starts.count += 1; });
	return starts;
}
async function openScanStep(page, app, address = "mail.example.org") {
	await page.goto(`${app.base}/ui/targets/new`);
	await page.locator('input[name="profile"][value="tcp"]').check({ force: true });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#wizard-address").fill(address);
	await typePorts(page, "22, 443");
	await page.locator("[data-scan-discover] > summary").click();
}
test("wizard: scan button is disabled with a visible, announced reason while the worker is down, manual ports still save @wizard", async ({ app, page }) => {
	const worker = { current: WORKER_DOWN };
	await stubPortScan(page);
	await stubWorkerStatus(page, worker);
	const starts = countScanStarts(page);
	await openScanStep(page, app);
	const scan = page.getByRole("button", { name: "Scan ports" });
	await page.locator('[data-scan-action="start"]:disabled').waitFor();
	const notice = page.locator("[data-scan-unavailable]");
	assert.equal(await notice.isVisible(), true, "the reason is visible without clicking");
	assert.match(await notice.innerText(), /Nmap scan worker is unavailable.*enter ports manually/is);
	const describedBy = await scan.getAttribute("aria-describedby");
	assert.ok(describedBy, "the disabled button names its reason");
	assert.match(await page.locator(`#${describedBy}`).innerText(), /Nmap scan worker is unavailable/);
	assert.equal(await notice.evaluate(element => element.closest('[role="status"]') !== null), true, "the reason sits in a live region");
	await scan.click({ force: true });
	assert.equal(starts.count, 0, "a disabled button starts no scan");
	// Protocols and scope stay usable and manual entry is unaffected.
	await page.locator('[data-scan-protocol="udp"]').check();
	await page.locator("[data-scan-profile]").selectOption("extended");
	await typePorts(page, "udp:161");
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-checks-title").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Continue" }).click();
	await page.locator("#step-recipients-title").waitFor({ state: "visible" });
	await page.getByRole("button", { name: "Continue" }).click();
	let body = null;
	await page.route("**/targets", async route => {
		if (route.request().method() !== "POST") return route.fallback();
		body = route.request().postDataJSON();
		return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "stop" }) });
	});
	await page.getByRole("button", { name: "Start monitoring" }).click();
	await page.locator("#wizard-error:not(.d-none)").waitFor();
	assert.equal(body.tcp_ports, "22,443", "manual TCP ports are saved without any scan");
	assert.equal(body.udp_ports, "161", "the manual UDP port is saved without any scan");
});
test("wizard: scan button is enabled and no reason is shown while the worker is available @wizard", async ({ app, page }) => {
	await stubPortScan(page);
	await stubWorkerStatus(page, { current: WORKER_UP });
	const statusSeen = page.waitForResponse("**/network-scans/status");
	await openScanStep(page, app);
	await statusSeen;
	assert.equal(await page.getByRole("button", { name: "Scan ports" }).isEnabled(), true);
	assert.equal(await page.locator("[data-scan-unavailable]").isHidden(), true);
	assert.equal(await page.getByRole("button", { name: "Scan ports" }).getAttribute("aria-describedby"), null);
});
test("wizard: the button follows the worker back and forth via Check again and focus @wizard", async ({ app, page }) => {
	const worker = { current: WORKER_DOWN };
	// A controllable clock lets the 5 s re-check throttle pass without waiting in real time.
	await page.clock.install();
	await stubPortScan(page);
	await stubWorkerStatus(page, worker);
	await openScanStep(page, app);
	const scan = page.getByRole("button", { name: "Scan ports" });
	await page.locator('[data-scan-action="start"]:disabled').waitFor();
	worker.current = WORKER_UP;
	await page.getByRole("button", { name: "Check again" }).click();
	await page.locator('[data-scan-action="start"]:enabled').waitFor();
	assert.equal(await page.locator("[data-scan-unavailable]").isHidden(), true);
	assert.equal(await scan.getAttribute("aria-describedby"), null);
	assert.match(await page.locator("[data-scan-status]").innerText(), /available again/i);
	// Down again; regaining focus re-checks once the 5 s throttle has passed.
	worker.current = WORKER_DOWN;
	await page.clock.fastForward(5200);
	await page.evaluate(() => window.dispatchEvent(new Event("focus")));
	await page.locator('[data-scan-action="start"]:disabled').waitFor();
	assert.equal(await page.locator("[data-scan-unavailable]").isVisible(), true);
});
test("wizard: a refused scan start disables the button with the server reason @wizard", async ({ app, page }) => {
	await stubPortScan(page);
	await stubWorkerStatus(page, { current: WORKER_UP });
	await page.route("**/network-scans", async route => {
		if (route.request().method() !== "POST") return route.fallback();
		return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: { code: "unavailable", message: "Nmap scan worker is restarting" } }) });
	});
	const statusSeen = page.waitForResponse("**/network-scans/status");
	await openScanStep(page, app);
	await statusSeen;
	await page.getByRole("button", { name: "Scan ports" }).click();
	await page.locator('[data-scan-action="start"]:disabled').waitFor();
	assert.match(await page.locator("[data-scan-unavailable]").innerText(), /Nmap scan worker is restarting/);
});
test("target edit: scan button is disabled while the worker is down, manual ports still save @wizard", async ({ app, page }) => {
	await stubPortScan(page);
	await stubWorkerStatus(page, { current: WORKER_DOWN });
	const starts = countScanStarts(page);
	await page.goto(`${app.base}/ui/targets/1/edit`);
	await page.locator("#host-input").fill("mail.example.org");
	await page.locator("#target-network-tab").click();
	await page.locator("[data-scan-discover] > summary").click();
	await page.locator('[data-scan-action="start"]:disabled').waitFor();
	assert.equal(await page.locator("[data-scan-unavailable]").isVisible(), true);
	const describedBy = await page.getByRole("button", { name: "Scan ports" }).getAttribute("aria-describedby");
	assert.match(await page.locator(`#${describedBy}`).innerText(), /Nmap scan worker is unavailable/);
	await page.locator("#enable_tcp_connect").check();
	await page.locator("#tcp_ports_input").fill("22");
	await page.locator("#tcp_ports_input").press("Enter");
	await page.locator("#enable_udp_scan").check();
	await page.locator("#udp_ports").fill("161");
	let body = null;
	await page.route("**/targets/1", async route => {
		if (route.request().method() === "GET") return route.fallback();
		body = route.request().postDataJSON();
		return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "stop" }) });
	});
	// The response exists only after the route handler stored the request body.
	const saved = page.waitForResponse(response => response.url().endsWith("/targets/1") && response.request().method() !== "GET");
	await page.locator('#target-form button[type="submit"]').click();
	await saved;
	assert.match(body.tcp_ports, /(?:^|,)22(?:,|$)/);
	assert.equal(body.udp_ports, "161");
	assert.equal(starts.count, 0);
});

test("every check and advanced switch is a role=switch checkbox inside .ju-switch and names its groups @wizard", async ({ app, page }) => {
	await openChecksStep(page, app, { profile: "custom", address: "switch.example.org" });
	const switches = await page.locator(".form-switch .form-check-input").evaluateAll((inputs) => inputs.map((input) => ({
		id: input.id, type: input.type, role: input.getAttribute("role"), inJuSwitch: Boolean(input.closest(".ju-switch")),
		controls: (input.getAttribute("aria-controls") || "").split(/\s+/).filter(Boolean),
		missing: (input.getAttribute("aria-controls") || "").split(/\s+/).filter((id) => id && !document.getElementById(id)),
	})));
	assert.deepEqual(switches.map((item) => item.id), ["wizard-http", "wizard-ping", "wizard-tcp", "wizard-udp", "wizard-cert", "wizard-auto-close", "wizard-ignore-cert"]);
	for (const item of switches) {
		assert.equal(item.type, "checkbox", `${item.id} is a real checkbox`);
		assert.equal(item.role, "switch", `${item.id} has role=switch`);
		assert.equal(item.inJuSwitch, true, `${item.id} sits inside .ju-switch`);
		assert.deepEqual(item.missing, [], `${item.id} aria-controls names existing groups`);
	}
	// The help text of the TLS switch is tied to it.
	assert.match(await page.locator("#wizard-ignore-cert").getAttribute("aria-describedby"), /\bwizard-ignore-cert-help\b/);
	// A switch label stays a full-height pointer target (DC-FORM-5).
	const min = await page.evaluate(() => { const probe = document.createElement("div"); probe.style.cssText = "position:absolute;visibility:hidden;width:var(--ui-target-min)"; document.body.append(probe); const width = probe.getBoundingClientRect().width; probe.remove(); return width; });
	const label = await page.locator('label[for="wizard-http"]').boundingBox();
	assert.ok(label.height >= min - 0.5, `label is ${label.height}px high, below ${min}px`);
});
