//
// tests/layout/hang-diagnostics.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Input events and page liveness of every context a test opens, printed only when the test fails.
const READ_BOUND_MS = 3000;

function record() {
	// Native references, taken before a spec can install a fake clock or replace these.
	const now = performance.now.bind(performance), every = window.setInterval.bind(window), frame = window.requestAnimationFrame.bind(window);
	const events = [];
	const beat = { timers: 0, frames: 0, lastTimer: now(), lastFrame: null, pendingFrame: null, maxTimerGap: 0, maxFrameDelay: 0 };
	const describe = (node) => {
		if (!(node instanceof Element)) return node === window ? "window" : node?.nodeName || String(node);
		const classes = [...node.classList].slice(0, 3).map((name) => `.${name}`).join("");
		const link = node.closest("a[href]");
		return `${node.localName}${node.id ? `#${node.id}` : ""}${classes}${link ? ` [href=${link.getAttribute("href")}]` : ""}`;
	};
	const add = (event) => {
		const entry = { at: now(), type: event.type, target: describe(event.target), x: Math.round(event.clientX), y: Math.round(event.clientY), count: 1 };
		const last = events.at(-1);
		// Runs of moves are collapsed so they cannot push the clicks out of the buffer.
		if (last && entry.type.endsWith("move") && last.type === entry.type && last.target === entry.target) entry.count += last.count, events.pop();
		events.push(entry);
		if (events.length > 60) events.shift();
	};
	for (const type of ["pointerdown", "pointerup", "pointercancel", "pointermove", "mousedown", "mouseup", "mousemove", "mouseover", "mouseout", "click", "dblclick", "contextmenu", "pagehide"]) {
		window.addEventListener(type, add, { capture: true, passive: true });
	}
	// One frame request per second: a permanent rAF loop would itself keep the renderer busy.
	const tick = () => {
		const at = now();
		beat.timers += 1;
		beat.maxTimerGap = Math.max(beat.maxTimerGap, at - beat.lastTimer);
		beat.lastTimer = at;
		if (beat.pendingFrame !== null) return;
		beat.pendingFrame = at;
		frame(() => {
			beat.maxFrameDelay = Math.max(beat.maxFrameDelay, now() - beat.pendingFrame);
			beat.pendingFrame = null;
			beat.lastFrame = now();
			beat.frames += 1;
		});
	};
	every(tick, 1000);
	tick();
	window.__juHangDiagnostics = () => ({ now: now(), events, beat });
}

const seconds = (ms) => `${(ms / 1000).toFixed(1)}s`;

function format({ now, events, beat }) {
	const age = (at) => (at === null ? "never" : `${seconds(now - at)} ago`);
	return [
		`  timer: ${beat.timers} beats, last ${age(beat.lastTimer)}, longest gap ${seconds(beat.maxTimerGap)}`,
		`  rAF: ${beat.frames} frames, last ${age(beat.lastFrame)}, longest delay ${seconds(beat.maxFrameDelay)}, pending ${beat.pendingFrame === null ? "none" : `since ${seconds(now - beat.pendingFrame)}`}`,
		...events.map((e) => `  -${seconds(now - e.at)} ${e.type}${e.count > 1 ? ` x${e.count}` : ""} (${e.x},${e.y}) ${e.target}`),
		...(events.length ? [] : ["  no input events"]),
	];
}

async function readPage(page) {
	let timer;
	const bound = new Promise((resolve) => { timer = setTimeout(resolve, READ_BOUND_MS, null); });
	try {
		const state = await Promise.race([page.evaluate(() => window.__juHangDiagnostics?.() ?? false), bound]);
		if (state === null) return [`page ${page.url()}: no answer within ${seconds(READ_BOUND_MS)}`];
		return [`page ${page.url()}:`, ...(state ? format(state) : ["  no recorder in this document"])];
	} catch (error) {
		return [`page ${page.url()}: unreadable (${error.message.split("\n")[0]})`];
	} finally {
		clearTimeout(timer);
	}
}

export async function recordHangDiagnostics({ browser }, use, testInfo) {
	const newContext = browser.newContext;
	const open = new Set();
	const closed = [];
	const read = async (context) => (await Promise.all(context.pages().map(readPage))).flat();
	browser.newContext = async (...args) => {
		const context = await newContext.apply(browser, args);
		await context.addInitScript(record);
		const close = context.close;
		// A spec's `finally` closes its context before teardown, so the state is read here.
		context.close = async (...closeArgs) => {
			if (open.delete(context)) closed.push({ at: Date.now(), lines: await read(context) });
			return close.apply(context, closeArgs);
		};
		open.add(context);
		return context;
	};
	try {
		await use();
	} finally {
		browser.newContext = newContext;
		if (testInfo.status !== testInfo.expectedStatus) {
			// A context closed long before the end is usually a fixture's own, not the one that failed.
			const lines = closed.flatMap(({ at, lines: state }) => [`context closed ${seconds(Date.now() - at)} before this report`, ...state]);
			lines.push(...(await Promise.all([...open].map(read))).flat());
			const report = [`--- hang diagnostics: ${testInfo.project.name} "${testInfo.title}" (${testInfo.status})`, ...lines, "--- end of hang diagnostics"].join("\n");
			console.log(report);
			await testInfo.attach("hang-diagnostics", { body: report, contentType: "text/plain" });
		}
	}
}
