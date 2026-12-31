//
// tests/layout/users-search.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test as base, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { recipientScripts, startStaticAppServer } from './test-support.mjs';
import { contrastRatio } from './fixtures.mjs';
import { collectPageErrors } from './page-errors.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const fragment = (name) => readFileSync(path.join(ROOT, 'app/templates/settings', name), 'utf8').replace(/\{#[\s\S]*?#\}/g, '');
const USERS = fragment('users.html');
const MODALS = fragment('modals.html').replace(/\{\{ password_min_length \}\}/g, '8').replace(/\{\{ password_max_length \}\}/g, '128');
const SETTINGS = readFileSync(path.join(ROOT, 'app/templates/settings.html'), 'utf8');
const orderedScripts = [...SETTINGS.matchAll(/<script(?: type="module")? src="\/static\/js\/([^"]+)"/g)]
	.map((match) => match[1]).filter((src) => ['settings.users.js', 'utils/optional-groups.js', 'utils/list-filter.js', 'settings.recipients.js'].includes(src));
const SCRIPTS = ['htmx.min.js', 'utils/api-error.js', ...recipientScripts().filter((src) => !orderedScripts.includes(src)), ...orderedScripts];
const PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Users search test</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
${['bootstrap.min.css', 'material-icons.css', 'gentelella-layout.css', 'ui.css'].map((src) => `<link rel="stylesheet" href="/static/css/${src}">`).join('')}
</head><body><main class="ui-page"><button type="button" hx-get="/ui/fragments/settings-users" hx-target="#users-pane">Load users pane</button>
<div id="users-pane"></div></main>${MODALS}
${SCRIPTS.map((src) => `<script src="/static/js/${src}"></script>`).join('')}</body></html>`;
const PEOPLE = [
	{ id: 1, username: 'Martin', is_admin: true, is_active: true, recipient: { email: 'martin@example.com' } },
	{ id: 2, username: 'Tobias', is_admin: false, is_active: true, recipient: null },
	{ id: 3, username: 'Ünal Özdemir', is_admin: false, is_active: false, recipient: { email: 'unal@example.org' } },
];
const test = base.extend({
	baseUrl: [async ({}, use) => {
		const server = await startStaticAppServer({ root: ROOT, renderPage: () => PAGE });
		try { await use(server.baseUrl); } finally { await server.close(); }
	}, { scope: 'worker' }],
	runtimeErrors: [async ({ page }, use) => {
		const errors = [];
		collectPageErrors(page, errors);
		page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
		page.on('requestfailed', (request) => errors.push(`${request.method()} ${new URL(request.url()).pathname}: ${request.failure().errorText}`));
		page.on('response', (response) => { if (response.status() >= 400) errors.push(`${response.status()} ${new URL(response.url()).pathname}`); });
		await use(errors);
	}, { auto: true }],
});
test.use({ serviceWorkers: 'block' });

async function openUsers(page, baseUrl, testInfo) {
	await page.route('**/ui/fragments/settings-users', (route) => route.fulfill({ contentType: 'text/html', body: USERS }));
	// The recipient form asks for the Signal account state.
	await page.route('**/signal/status', (route) => route.fulfill({ json: { reachable: true, registered: true, linked: true } }));
	await page.goto(baseUrl);
	await testInfo.attach('initial-dom', { body: await page.locator('main').innerHTML(), contentType: 'text/html' });
	await page.getByRole('button', { name: 'Load users pane' }).click();
	await expect(page.getByRole('searchbox', { name: 'Search users' })).toBeVisible();
}

async function mockUsers(page, people = PEOPLE) {
	const users = structuredClone(people);
	const calls = [];
	await page.route('**/users{,/**}', async (route) => {
		const request = route.request();
		const url = new URL(request.url()).pathname;
		const method = request.method();
		// Record only action metadata; credential-bearing create bodies never enter evidence.
		calls.push(`${method} ${url}`);
		let body = users;
		if (method === 'POST' && url === '/users') {
			const payload = request.postDataJSON();
			const user = { id: 10, username: payload.username, is_admin: payload.is_admin, is_active: true, recipient: payload.recipient };
			users.push(user);
			body = user;
		} else if (method === 'POST' && url.endsWith('/active')) {
			const id = Number(url.split('/')[2]);
			body = users.find((user) => user.id === id);
			body.is_active = request.postDataJSON().is_active;
		} else if (method === 'POST' && url.endsWith('/revoke-sessions')) body = { revoked: 2 };
		else if (method === 'DELETE') {
			users.splice(users.findIndex((user) => user.id === Number(url.split('/')[2])), 1);
			await route.fulfill({ status: 204 });
			return;
		}
		await route.fulfill({ json: body });
	});
	return calls;
}

const names = (page) => page.locator('#users-list tbody tr:not([hidden]) strong');

for (const theme of ['light', 'dark']) {
	test(`Users search focus and required icon contrast in ${theme} @users-search-contrast`, async ({ page, baseUrl, runtimeErrors }, testInfo) => {
		await page.setViewportSize({ width: 390, height: 844 });
		await mockUsers(page);
		await openUsers(page, baseUrl, testInfo);
		await page.evaluate((value) => document.documentElement.setAttribute('data-bs-theme', value), theme);
		const search = page.getByRole('searchbox', { name: 'Search users' });
		await search.fill('Tobias'); await search.focus();
		await page.waitForFunction(() => document.getElementById('users-search').getAnimations().length === 0);
		await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
		const colors = await search.evaluate((input) => {
			const style = getComputedStyle(input);
			const surface = getComputedStyle(input.closest('.card')).backgroundColor;
			return { border: style.borderTopColor, background: style.backgroundColor, surface, text: style.color };
		});
		expect(Math.min(contrastRatio(colors.border, colors.background), contrastRatio(colors.border, colors.surface))).toBeGreaterThanOrEqual(3);
		expect(contrastRatio(colors.text, colors.background)).toBeGreaterThanOrEqual(4.5);
		await search.press('Tab');
		const clear = page.getByRole('button', { name: 'Clear search', exact: true });
		await expect(clear).toBeFocused();
		const icon = await clear.evaluate((button) => {
			const style = getComputedStyle(button);
			return { icon: style.color, ring: style.outlineColor, outline: style.outlineStyle,
				background: getComputedStyle(document.getElementById('users-search')).backgroundColor };
		});
		expect(icon.outline).not.toBe('none');
		expect(contrastRatio(icon.icon, icon.background)).toBeGreaterThanOrEqual(3);
		expect(contrastRatio(icon.ring, icon.background)).toBeGreaterThanOrEqual(3);
		await testInfo.attach('users-search-contrast', { body: JSON.stringify({ theme, colors, icon }), contentType: 'application/json' });
		expect(runtimeErrors).toEqual([]);
	});
}

async function openModal(page, button, id) {
	await page.evaluate((modalId) => {
		window.__usersModalShown = new Promise((resolve) => document.getElementById(modalId).addEventListener('shown.bs.modal', resolve, { once: true }));
	}, id);
	await button.click();
	await page.evaluate(() => window.__usersModalShown);
}

for (const viewport of [{ width: 320, height: 640 }, { width: 390, height: 844 }, { width: 1280, height: 720 }]) {
	for (const theme of ['light', 'dark']) {
		test(`Users mock search, keyboard clear and reload at ${viewport.width}px ${theme} @users-search`, async ({ page, browser, baseUrl, runtimeErrors }, testInfo) => {
			await page.setViewportSize(viewport);
			await page.emulateMedia({ colorScheme: theme });
			await page.addInitScript((value) => {
				const apply = () => document.documentElement.setAttribute('data-bs-theme', value);
				if (document.documentElement) apply();
				else document.addEventListener('DOMContentLoaded', apply, { once: true });
			}, theme);
			const calls = await mockUsers(page);
			await openUsers(page, baseUrl, testInfo);
			await expect(names(page)).toHaveText(['Martin', 'Tobias', 'Ünal Özdemir']);
			const search = page.getByRole('searchbox', { name: 'Search users' });
			const status = page.locator('#users-search-status');
			await expect(page.getByRole('button', { name: 'Clear search', exact: true })).toBeHidden();
			await search.fill('  MARTIN ');
			await expect(names(page)).toHaveText(['Martin']);
			await expect(status).toHaveText('1 user found');
			await expect(page.locator('#users-list tr[data-user-id="1"] .toggle-user-btn')).toBeDisabled();
			await expect(page.locator('#users-list tr[data-user-id="1"] .delete-user-btn')).toBeDisabled();
			await search.fill('unal');
			await expect(names(page)).toHaveText(['Ünal Özdemir']);
			await search.fill('example');
			await expect(status).toHaveText('2 users found');
			await search.fill('admin');
			await expect(names(page)).toHaveText(['Martin']);
			await search.fill('<img src=x onerror=alert(1)>');
			await expect(page.locator('#users-search-empty')).toBeVisible();
			await expect(page.locator('#users-search-term')).toHaveText('"<img src=x onerror=alert(1)>"');
			await expect(page.locator('#users-search-term img')).toHaveCount(0);
			await expect(status).toHaveText('No users found');
			await expect(page.locator('#users-list table')).toBeHidden();
			await expect(page.getByRole('button', { name: 'New User' })).toBeEnabled();
			await page.getByRole('button', { name: 'Show all users' }).click();
			await expect(search).toBeFocused();
			await search.fill('tobias');
			await search.press('Tab');
			await expect(page.getByRole('button', { name: 'Clear search', exact: true })).toBeFocused();
			await page.keyboard.press('Shift+Tab');
			await expect(search).toBeFocused();
			await search.press('Tab');
			await page.keyboard.press('Enter');
			await expect(search).toHaveValue('');
			await expect(search).toBeFocused();
			await search.fill('tobias');
			await search.press('Escape');
			await expect(search).toHaveValue('');
			await expect(status).toHaveText('');
			await search.fill('tobias');
			expect(calls).toEqual(['GET /users']);
			await page.evaluate(() => window.SettingsPage.Users.loadUsers());
			await expect(names(page)).toHaveText(['Tobias']);
			await page.getByRole('button', { name: 'Load users pane' }).click();
			await expect(search).toHaveValue('tobias');
			await expect(names(page)).toHaveText(['Tobias']);
			await expect(status).toHaveText('1 user found');
			await search.focus();
			await expect.poll(() => search.evaluate((input) => {
				const style = getComputedStyle(input);
				const probe = document.createElement('span');
				probe.style.color = 'var(--ju-focus-field-border)';
				input.parentElement.append(probe);
				const expected = getComputedStyle(probe).color;
				probe.remove();
				return style.borderTopColor === expected;
			})).toBe(true);
			await page.evaluate(() => document.fonts.ready);
			const geometry = await page.evaluate(() => {
				const field = document.querySelector('.ui-search').getBoundingClientRect();
				const card = document.querySelector('.settings-editor .card').getBoundingClientRect();
				const clear = document.getElementById('users-search-clear').getBoundingClientRect();
				return { overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth, left: field.left - card.left, right: card.right - field.right, width: field.width, clearWidth: clear.width, clearHeight: clear.height };
			});
			expect(geometry.overflow).toBeLessThanOrEqual(1);
			expect(geometry.left).toBeGreaterThanOrEqual(0);
			expect(geometry.right).toBeGreaterThanOrEqual(0);
			expect(geometry.width).toBeLessThanOrEqual(448);
			expect(geometry.clearWidth).toBeGreaterThanOrEqual(24);
			expect(geometry.clearHeight).toBeGreaterThanOrEqual(24);
			await testInfo.attach('search-geometry', { body: JSON.stringify(geometry), contentType: 'application/json' });
			await testInfo.attach('runtime', { body: JSON.stringify({ engine: testInfo.project.name, version: browser.version(), viewport, theme }), contentType: 'application/json' });
			await testInfo.attach('filtered-users', { body: await page.screenshot(), contentType: 'image/png' });
			const accessibility = await new AxeBuilder({ page }).include('.ui-search').analyze();
			expect(accessibility.violations).toEqual([]);
			await page.setViewportSize({ width: viewport.width === 1280 ? 320 : 1280, height: 720 });
			await expect(search).toHaveValue('tobias');
			await expect(names(page)).toHaveText(['Tobias']);
			await page.setViewportSize(viewport);
			await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
			await page.evaluate((value) => document.documentElement.setAttribute('data-bs-theme', value === 'light' ? 'dark' : 'light'), theme);
			await expect(search).toBeVisible();
			await expect(status).toHaveText('1 user found');
			await page.evaluate((value) => document.documentElement.setAttribute('data-bs-theme', value), theme);
			expect(runtimeErrors).toEqual([]);
		});
	}
}

test('Users mock filtered actions retain editing, create, toggle, revoke and delete @users-search', async ({ page, baseUrl, runtimeErrors }, testInfo) => {
	const calls = await mockUsers(page);
	await openUsers(page, baseUrl, testInfo);
	await expect(names(page)).toHaveCount(3);
	const search = page.getByRole('searchbox', { name: 'Search users' });
	await search.fill('tobias');
	await openModal(page, page.locator('tr[data-user-id="2"] .edit-user-btn'), 'editUserModal');
	await expect(page.locator('#editUserModal')).toBeVisible();
	await expect(page.locator('#edit-user-username')).toHaveValue('Tobias');
	await page.locator('#editUserModal .btn-close').click();
	await expect(page.locator('#editUserModal')).toBeHidden();
	await page.locator('tr[data-user-id="2"] .toggle-user-btn').click();
	await expect(page.locator('tr[data-user-id="2"] .user-status')).toHaveText('Disabled');
	await expect(page.locator('tr[data-user-id="2"] .toggle-user-btn')).toBeEnabled();
	await expect(search).toHaveValue('tobias');
	await openModal(page, page.locator('tr[data-user-id="2"] .revoke-sessions-btn'), 'revokeSessionsModal');
	await expect(page.locator('#revokeSessionsModal')).toBeVisible();
	await page.locator('#confirm-revoke-sessions-btn').click();
	await expect.poll(() => calls.filter((call) => call === 'POST /users/2/revoke-sessions').length).toBe(1);
	await expect(page.locator('#revokeSessionsModal')).toBeHidden();
	await openModal(page, page.locator('tr[data-user-id="2"] .delete-user-btn'), 'deleteUserModal');
	await expect(page.locator('#deleteUserModal')).toBeVisible();
	await page.locator('#confirm-delete-user-btn').click();
	await expect(page.locator('#users-search-empty')).toBeVisible();
	await expect(page.locator('#users-search-status')).toHaveText('No users found');
	await expect(page.locator('#deleteUserModal')).toBeHidden();
	await openModal(page, page.getByRole('button', { name: 'New User' }), 'createUserModal');
	await expect(page.locator('#createUserModal')).toBeVisible();
	await page.locator('#new-user-username').fill('Tobias New');
	await page.locator('#new-user-password').fill('synthetic-test-password');
	await page.locator('#create-user-btn').click();
	await expect(names(page)).toHaveText(['Tobias New']);
	await expect(search).toHaveValue('tobias');
	expect(calls.filter((call) => call === 'POST /users')).toHaveLength(1);
	expect(calls.filter((call) => call === 'POST /users/2/active')).toHaveLength(1);
	expect(calls.filter((call) => call === 'DELETE /users/2')).toHaveLength(1);
	expect(runtimeErrors).toEqual([]);
});

test('Users mock empty data stays distinct from a filtered miss @users-search', async ({ page, baseUrl, runtimeErrors }, testInfo) => {
	await mockUsers(page, []);
	await openUsers(page, baseUrl, testInfo);
	await expect(page.locator('#users-list')).toContainText('No users configured yet.');
	await page.getByRole('searchbox', { name: 'Search users' }).fill('nobody');
	await expect(page.locator('#users-search-status')).toHaveText('No users configured yet.');
	await expect(page.locator('#users-search-empty')).toBeHidden();
	await expect(page.getByRole('button', { name: 'New User' })).toBeEnabled();
	expect(runtimeErrors).toEqual([]);
});

test('Users malformed mock response reports failure instead of zero matches and recovers @users-search', async ({ page, baseUrl, runtimeErrors }, testInfo) => {
	await mockUsers(page);
	await openUsers(page, baseUrl, testInfo);
	await expect(names(page)).toHaveCount(3);
	await page.getByRole('searchbox', { name: 'Search users' }).fill('missing');
	await expect(page.locator('#users-search-empty')).toBeVisible();
	await page.route('**/users', (route) => route.fulfill({ json: { unexpected: true } }));
	await page.evaluate(() => window.SettingsPage.Users.loadUsers());
	await expect(page.locator('#users-search-status')).toHaveText('Failed to load users');
	await expect(page.locator('#users-search-empty')).toBeHidden();
	await expect(page.locator('#users-list')).toHaveText('Failed to load users');
	await page.getByRole('button', { name: 'Clear search', exact: true }).click();
	await expect(page.locator('#users-search-status')).toHaveText('Failed to load users');
	expect(runtimeErrors).toHaveLength(1);
	expect(runtimeErrors[0]).toMatch(/^Load users error: Error(?:$|: Unexpected users response(?:\n|$))/);
	await mockUsers(page);
	await page.evaluate(() => window.SettingsPage.Users.loadUsers());
	await expect(names(page)).toHaveCount(3);
	await expect(page.locator('#users-search-status')).toHaveText('');
	expect(runtimeErrors).toHaveLength(1);
});

for (const olderFirst of [true, false]) {
	test(`Users held mock ${olderFirst ? 'older then newer' : 'newer then older'} response preserves latest query and rows @users-search`, async ({ page, baseUrl, runtimeErrors }, testInfo) => {
		const held = [];
		await page.route('**/users', async (route) => {
			const answer = await new Promise((resolve) => held.push(resolve));
			if (answer) await route.fulfill({ json: answer });
			else await route.abort();
		});
		try {
			await openUsers(page, baseUrl, testInfo);
			await expect.poll(() => held.length).toBe(1);
			const search = page.getByRole('searchbox', { name: 'Search users' });
			await search.fill('tobias');
			await expect(page.locator('#users-search-status')).toHaveText('Loading users…');
			await expect(page.locator('#users-search-empty')).toBeHidden();
			await page.evaluate(() => { window.__latestUserLoad = window.SettingsPage.Users.loadUsers(); });
			await expect.poll(() => held.length).toBe(2);
			if (olderFirst) {
				held[0]([PEOPLE[0]]);
				await expect(page.locator('#users-list tbody tr')).toHaveCount(0);
				held[1]([PEOPLE[1]]);
			} else {
				held[1]([PEOPLE[1]]);
				await expect(names(page)).toHaveText(['Tobias']);
				held[0]([PEOPLE[0]]);
			}
			await page.evaluate(() => window.__latestUserLoad);
			await page.unrouteAll({ behavior: 'wait' });
			await expect(names(page)).toHaveText(['Tobias']);
			await expect(search).toHaveValue('tobias');
			await expect(page.locator('#users-search-status')).toHaveText('1 user found');
			expect(runtimeErrors).toEqual([]);
		} finally {
			for (const resolve of held) resolve(null);
			await page.unrouteAll({ behavior: 'wait' });
		}
	});
}
