//
// app/static/js/settings.recipients.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Recipients Management for Settings Page

// Cache for Signal registration status
// Key: phone number as returned by backend (E.164 normalized)
// Value: { registered: true|false|null, cachedAt: timestamp }
let _signalStatusCache = {};
// Frontend TTL is shorter (10min) than backend (24h). The explicit "Re-check" action
// bypasses the backend cache once (force_refresh) and replaces this entry.
const SIGNAL_STATUS_TTL_MS = 10 * 60 * 1000;

// Single mapping from a cached registration state (true|false|null|undefined) to its status view
// (DC-STATE S3: dot and word; S6 while checking: spinner and word, no dot).
function signalView(registered) {
	if (registered === true) return { tone: 'success', word: 'Registered', title: 'Registered with Signal' };
	if (registered === false) return { tone: 'warning', word: 'Not registered', title: 'Not registered with Signal' };
	if (registered === null) return { tone: 'neutral', word: 'No account', title: 'No Signal account linked' };
	return { busy: true, word: 'Checking...', title: 'Checking...' };
}
const SIGNAL_FAILED_VIEW = { tone: 'neutral', word: 'Check failed', title: 'Check failed' };
function signalStateHtml(view) {
	const busyAttr = view.busy ? ' aria-busy="true"' : '';
	const inner = view.busy
		? '<span class="ju-status-item"><span class="spinner-border spinner-border-sm" aria-hidden="true"></span>' + escapeHtml(view.word) + '</span>'
		: JuStatusDot.html(view.tone, view.word);
	return '<span class="signal-state" title="' + escapeHtml(view.title) + '"' + busyAttr + '>' + inner + '</span>';
}
// Normalize phone for cache key lookup (strip whitespace only)
// Note: Backend returns E.164 normalized phones, this just handles minor display variations
function normalizePhoneForCache(phone) {
	if (!phone) return '';
	return String(phone).replace(/\s+/g, '').trim();
}

async function extractApiError(response, fallbackMessage) {
	return window.JuApiError.fromResponse(response, fallbackMessage);
}

// Request body shared by create (POST) and update (PATCH); a disabled channel sends null.
function recipientPayload({ name, isEnabled, enableForAllTargets, signalEnabled, emailEnabled, phone, email }) {
	return {
		name,
		is_enabled: isEnabled,
		enable_for_all_targets: enableForAllTargets,
		phone: signalEnabled ? phone : null,
		email: emailEnabled ? email : null,
	};
}
// Server warnings (e.g. phone not registered with Signal) replace the success toast.
function toastSaveResult(data, successMessage) {
	if (data.warnings && data.warnings.length > 0) {
		for (const warning of data.warnings) window.justUpToast.show(warning, 'warning');
	} else {
		window.justUpToast.show(successMessage, 'success');
	}
}
// Field errors for the add (prefix 'recipient-') and edit (prefix 'edit-recipient-') dialogs.
// An application user's recipient may have no channel, but then it cannot stay enabled.
function validateRecipientInput({ name, signalEnabled, emailEnabled, phone, email, userLinked = false, isEnabled = true }, prefix) {
	const errors = [];
	if (!name) errors.push({ id: `${prefix}name`, message: 'Please enter a name' });
	if (!signalEnabled && !emailEnabled && (!userLinked || isEnabled)) {
		errors.push({
			id: `${prefix}signal-enabled`,
			message: userLinked
				? 'Enable a channel or switch the recipient off'
				: 'Please enable at least one notification channel',
		});
	}
	if (signalEnabled && !phone) errors.push({ id: `${prefix}phone`, message: 'Please enter a Signal phone number' });
	if (emailEnabled && !email) errors.push({ id: `${prefix}email`, message: 'Please enter an email address' });
	return errors;
}

function _getCachedSignalRegistration(phone) {
	const key = normalizePhoneForCache(phone);
	if (!key) return undefined;
	const entry = _signalStatusCache[key];
	if (!entry || typeof entry !== 'object') return undefined;
	// Allow true, false, or null (unavailable)
	if (entry.registered !== true && entry.registered !== false && entry.registered !== null) return undefined;
	if (typeof entry.cachedAt !== 'number') return undefined;
	if ((Date.now() - entry.cachedAt) > SIGNAL_STATUS_TTL_MS) return undefined;
	return entry.registered;
}

function _setCachedSignalRegistration(phone, registered) {
	const key = normalizePhoneForCache(phone);
	if (!key) return;
	// Allow boolean or null (unavailable)
	if (registered !== true && registered !== false && registered !== null) return;
	_signalStatusCache[key] = { registered, cachedAt: Date.now() };
}

/**
 * Purge expired entries from Signal status cache.
 * @private
 */
function _purgeExpiredCache() {
	const now = Date.now();
	for (const key of Object.keys(_signalStatusCache)) {
		const entry = _signalStatusCache[key];
		if (!entry || typeof entry !== 'object') {
			delete _signalStatusCache[key];
			continue;
		}
		if ((now - (entry.cachedAt || 0)) > SIGNAL_STATUS_TTL_MS) {
			delete _signalStatusCache[key];
		}
	}
}

/**
 * Render the Signal status (dot or spinner plus word) of a recipient row.
 * @private
 * @param {number} recipientId
 * @param {object} view - signalView() result
 */
function _setSignalState(recipientId, view) {
	const stateEl = document.getElementById(`signal-status-${recipientId}`)?.querySelector('.signal-state');
	if (!stateEl) return;
	stateEl.outerHTML = signalStateHtml(view);
}
function applyCachedSignalStatus(recipients) {
	for (const r of recipients) {
		if (!r.phone) continue;
		const cached = _getCachedSignalRegistration(r.phone);
		// Skip if still pending (undefined)
		if (cached === undefined) continue;

		const view = signalView(cached);
		_setSignalState(r.id, view);
	}
}

/* ----- Recipients search (DESIGN.md, "Filter-as-you-type search") -----
   Filtering runs in the browser only; names, addresses and numbers never reach URL, storage or logs. */
const recipientSearchEl = (id) => document.getElementById('recipients-search' + id);

function setRecipientSearchState(noMatch, hits, total) {
	const input = recipientSearchEl('');
	const clear = recipientSearchEl('-clear');
	const searching = Boolean(input && window.JuListFilter.normalizeQuery(input.value) !== '');
	if (clear && input) clear.hidden = input.value === '';
	const empty = recipientSearchEl('-empty');
	if (empty) empty.hidden = !noMatch;
	const term = recipientSearchEl('-term');
	if (term) term.textContent = noMatch ? '"' + input.value.trim() + '"' : '';
	const status = recipientSearchEl('-status');
	if (status) status.textContent = searching && total > 0 ? window.JuListFilter.statusMessage(hits, 'recipient') : '';
	const table = document.querySelector('#recipients-list table');
	if (table) table.hidden = noMatch;
}

// Applies the current query to the rendered rows; also re-run after every list reload.
function applyRecipientSearch() {
	const input = recipientSearchEl('');
	if (!input || !window.JuListFilter) return;
	const needle = window.JuListFilter.normalizeQuery(input.value);
	const rows = document.querySelectorAll('#recipients-list tbody tr[data-search]');
	const hits = window.JuListFilter.filterRows(rows, needle);
	setRecipientSearchState(needle !== '' && rows.length > 0 && hits === 0, hits, rows.length);
}

function clearRecipientSearch(focus) {
	const input = recipientSearchEl('');
	if (!input) return;
	input.value = '';
	applyRecipientSearch();
	if (focus) input.focus();
}

// Delegated: the field lives in a fragment that HTMX loads after this script.
document.addEventListener('input', (event) => {
	if (event.target.id === 'recipients-search') applyRecipientSearch();
});
document.addEventListener('keydown', (event) => {
	if (event.target.id === 'recipients-search' && event.key === 'Escape' && !event.isComposing && event.target.value !== '') {
		event.preventDefault();
		clearRecipientSearch(true);
	}
});
document.addEventListener('click', (event) => {
	if (event.target.closest('#recipients-search-clear, #recipients-search-reset')) clearRecipientSearch(true);
});

// Load Recipients List
let recipientsGeneration = 0;

async function loadRecipients() {
	const generation = ++recipientsGeneration;
	const container = document.getElementById('recipients-list');
	
	// Guard: container might not exist on page (e.g., before HTMX loads fragment)
	if (!container) {
		return;
	}

	// Purge expired cache entries to prevent unbounded growth
	_purgeExpiredCache();
	
	try {
		const response = await window.apiFetch('/recipients');
		if (!response.ok) throw new Error('HTTP ' + response.status);
		
		const recipients = await response.json();
		if (generation !== recipientsGeneration) return;
		
		if (recipients.length === 0) {
			setRecipientSearchState(false, 0, 0);
			container.innerHTML = `
				<div class="text-center text-body-secondary py-4">
					<span class="material-icons ju-icon-48 mb-2">notifications_off</span>
					<p class="mb-0">No recipients configured yet.</p>
				</div>
			`;
			return;
		}
		
		let html = `
			<table class="table table-sm table-hover align-middle rtable ju-data-table mb-0">
				<thead class="table-light">
					<tr>
						<th>Name</th>
						<th>Signal</th>
						<th>Email</th>
						<th class="text-center">Status</th>
						<th class="text-end"><span class="visually-hidden">Actions</span></th>
					</tr>
				</thead>
				<tbody>
		`;
		
			for (const r of recipients) {
				const statusBadge = r.is_enabled 
					? JuStatusDot.html('success', 'Enabled')
					: JuStatusDot.html('neutral', 'Disabled');
				
				// Signal column - with placeholder for verification status
				const cachedSignal = _getCachedSignalRegistration(r.phone);
				const signalCellView = signalView(cachedSignal);
				const signalCell = r.phone
					? `<span class="d-flex flex-wrap align-items-center column-gap-2" id="signal-status-${r.id}">
						${signalStateHtml(signalCellView)}
						<span class="small">${escapeHtml(r.phone)}</span>
					   </span>`
					: '<span class="text-body-secondary">—</span>';
			
			// Email column
			const emailCell = r.email 
				? `<span class="d-flex align-items-center gap-1">
					<span class="material-icons text-body-secondary ju-icon-14" aria-hidden="true">check_circle</span>
					<span class="small">${escapeHtml(r.email)}</span>
				   </span>`
				: '<span class="text-body-secondary">—</span>';
			
				html += `
					<tr data-recipient-id="${r.id}" data-search="${escapeHtml([r.name, r.email, r.phone].filter(Boolean).join(' '))}">
						<td data-label="Name" class="ju-cell-text">
							<span class="d-flex align-items-center gap-2">
								<span class="material-icons ju-icon-20" aria-hidden="true">person</span>
								<strong>${escapeHtml(r.name)}</strong>
								${r.is_user_linked ? '<span class="badge bg-secondary">Application User</span>' : ''}
						</span>
					</td>
					<td data-label="Signal">${signalCell}</td>
					<td data-label="Email" class="ju-cell-text">${emailCell}</td>
					<td data-label="Status" class="text-center">${statusBadge}</td>
					<td data-label="" class="text-end actions-cell">
						<div class="d-flex justify-content-end gap-1 flex-nowrap">
							<button type="button" class="btn btn-sm btn-icon btn-outline-secondary toggle-recipient-btn"
								data-recipient-id="${r.id}"
								data-enabled="${r.is_enabled ? '1' : '0'}"
								title="${r.is_enabled ? 'Pause notifications' : 'Enable notifications'}"
								aria-label="${r.is_enabled ? 'Pause notifications' : 'Enable notifications'} for ${escapeHtml(r.name)}">
								<span class="material-icons" aria-hidden="true">${r.is_enabled ? 'pause_circle' : 'play_circle'}</span>
							</button>
							<button type="button" class="btn btn-sm btn-icon btn-outline-secondary test-recipient-btn"
								data-recipient-id="${r.id}"
								data-recipient-name="${escapeHtml(r.name)}"
								title="Send test message"
								aria-label="Send test message to ${escapeHtml(r.name)}">
								<span class="material-icons" aria-hidden="true">send</span>
							</button>
							${r.phone ? `<button type="button" class="btn btn-sm btn-icon btn-outline-secondary recheck-signal-btn"
								data-recipient-id="${r.id}"
								data-recipient-name="${escapeHtml(r.name)}"
								data-recipient-phone="${escapeHtml(r.phone)}"
								title="Re-check Signal"
								aria-label="Re-check Signal for ${escapeHtml(r.name)}">
								<span class="material-icons" aria-hidden="true">sync</span>
							</button>` : ''}
							<button type="button" class="btn btn-sm btn-icon btn-outline-secondary edit-recipient-btn"
								data-recipient-id="${r.id}"
								title="Edit recipient"
								aria-label="Edit recipient ${escapeHtml(r.name)}">
								<span class="material-icons" aria-hidden="true">edit</span>
							</button>
							<button type="button" class="btn btn-sm btn-icon btn-outline-danger delete-recipient-btn"
								data-recipient-id="${r.id}"
								data-recipient-name="${escapeHtml(r.name)}"
								${r.is_user_linked ? `data-user-linked="1" disabled aria-label="Cannot delete ${escapeHtml(r.name)}: it belongs to an application user" title="Belongs to an application user. Delete the user to remove it."` : `title="Delete recipient" aria-label="Delete recipient ${escapeHtml(r.name)}"`}>
								<span class="material-icons" aria-hidden="true">delete</span>
							</button>
						</div>
					</td>
				</tr>
			`;
		}
		
		html += '</tbody></table>';
			container.innerHTML = html;
		applyRecipientSearch();
		
		// Event delegation - remove old listener and re-bind (handles HTMX swaps)
		container.removeEventListener('click', handleRecipientListClick);
		container.addEventListener('click', handleRecipientListClick);
		
			// Apply cached Signal statuses (if any) and verify in background
			applyCachedSignalStatus(recipients);
			verifySignalNumbersInBackground(recipients, generation);
		
	} catch (error) {
		if (generation !== recipientsGeneration) return;
		console.error('Load recipients error:', error);
		container.innerHTML = `
			<div class="text-center text-danger py-4">
				<span class="material-icons ju-icon-48 mb-2">error</span>
				<p class="mb-0">Failed to load recipients</p>
			</div>
		`;
	}
}

// Handle clicks on recipient list (event delegation)
async function handleRecipientListClick(e) {
	const editBtn = e.target.closest('.edit-recipient-btn');
	const deleteBtn = e.target.closest('.delete-recipient-btn');
	const toggleBtn = e.target.closest('.toggle-recipient-btn');
	
	const testBtn = e.target.closest('.test-recipient-btn');
	const recheckBtn = e.target.closest('.recheck-signal-btn');
	if (testBtn) {
		await sendTestFromList(testBtn);
	} else if (recheckBtn) {
		await recheckSignalFromList(recheckBtn);
	} else if (toggleBtn) {
		toggleBtn.disabled = true;
		try {
			await toggleRecipientEnabled(Number(toggleBtn.dataset.recipientId), toggleBtn.dataset.enabled === '1');
		} finally {
			toggleBtn.disabled = false;
		}
	} else if (editBtn) {
		await editRecipient(Number(editBtn.dataset.recipientId));
	} else if (deleteBtn) {
		if (deleteBtn.disabled || deleteBtn.dataset.userLinked === '1') return;
		await deleteRecipient(Number(deleteBtn.dataset.recipientId), deleteBtn.dataset.recipientName);
	}
}

// Verify Signal numbers in background and update UI
async function verifySignalNumbersInBackground(recipients, generation) {
	const phonesToCheck = recipients
		.filter(r => r.phone)
		.map(r => r.phone)
		// Only check if status is undefined (pending) - skip true/false/null (all final)
		.filter(phone => _getCachedSignalRegistration(phone) === undefined);
	
	if (phonesToCheck.length === 0) return;
	
	try {
		const response = await window.apiFetch('/recipients/verify-signal', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(phonesToCheck),
		});
		
		if (!response.ok) {
			// Endpoint might not exist - fall back to showing neutral icons
			console.warn('Signal verification endpoint not available');
			if (generation === recipientsGeneration) showAllSignalStatusAsUnavailable(recipients);
			return;
		}
		
		const data = await response.json();
		// API returns { results: { phone: bool|null }, invalid: [phone] }
		const results = data.results;
		for (const [phone, isRegistered] of Object.entries(results || {})) {
			// Accept true, false, or null (unavailable)
			if (isRegistered === true || isRegistered === false || isRegistered === null) {
				_setCachedSignalRegistration(phone, isRegistered);
			}
		}

		// Update UI via the shared renderer (single source of truth)
		if (generation === recipientsGeneration) applyCachedSignalStatus(recipients);
	} catch (error) {
		console.warn('Failed to verify Signal numbers:', error);
		if (generation === recipientsGeneration) showAllSignalStatusAsUnavailable(recipients);
	}
}

// Fallback: show all Signal statuses as "unknown" when verification API fails
function showAllSignalStatusAsUnavailable(recipients) {
	for (const r of recipients) {
		if (!r.phone) continue;
		if (_getCachedSignalRegistration(r.phone) !== undefined) continue;
		// Use 'unknown' icon for API failure (different from 'unavailable' = no Signal account)
		_setSignalState(r.id, { tone: 'neutral', word: 'Check failed', title: 'Verification failed' });
	}
}

// Explicit "Re-check": asks the backend to bypass its 24h cache for this one recipient.
// The number is never sent: the server reads it from the stored recipient.
// aria-disabled (not disabled) keeps keyboard focus on the button while it works.
async function recheckSignalFromList(btn) {
	if (btn.getAttribute('aria-disabled') === 'true') return;
	const recipientId = Number(btn.dataset.recipientId);
	const phone = btn.dataset.recipientPhone;
	const name = btn.dataset.recipientName || 'recipient';
	const icon = btn.querySelector('.material-icons');
	btn.setAttribute('aria-disabled', 'true');
	btn.setAttribute('aria-busy', 'true');
	btn.classList.add('disabled');
	_setSignalState(recipientId, signalView(undefined));
	try {
		const response = await window.apiFetch(`/recipients/${recipientId}/recheck-signal`, { method: 'POST' });
		if (!response.ok) {
			const message = await extractApiError(response, 'Signal check failed');
			_setSignalState(recipientId, SIGNAL_FAILED_VIEW);
			window.justUpToast.show(`${name} · Signal: ${message}`, 'warning');
			return;
		}
		const data = await response.json();
		const registered = data?.registered;
		if (registered !== true && registered !== false && registered !== null) throw new Error('Unexpected response');
		_setCachedSignalRegistration(phone, registered);
		const view = signalView(registered);
		const label = view.title;
		_setSignalState(recipientId, view);
		window.justUpToast.show(`${name} · Signal: ${label}`, registered === true ? 'success' : 'warning');
	} catch (error) {
		console.warn('Signal re-check failed:', error?.name);
		_setSignalState(recipientId, SIGNAL_FAILED_VIEW);
		window.justUpToast.show(`${name} · Signal: Check failed`, 'warning');
	} finally {
		if (icon) icon.textContent = 'sync';
		btn.removeAttribute('aria-busy');
		btn.removeAttribute('aria-disabled');
		btn.classList.remove('disabled');
	}
}

// Add Recipient
async function addRecipient() {
	const btn = document.getElementById('add-recipient-btn');
	const errorDiv = document.getElementById('add-recipient-error');
	const form = document.getElementById('add-recipient-form');
	
	if (!btn || !errorDiv || !form) return;
	if (btn.disabled) return;
	
	const originalBtnText = btn.innerHTML;
	const name = document.getElementById('recipient-name').value.trim();
	const signalEnabled = document.getElementById('recipient-signal-enabled').checked;
	const emailEnabled = document.getElementById('recipient-email-enabled').checked;
	const phone = document.getElementById('recipient-phone').value.trim();
	const email = document.getElementById('recipient-email').value.trim();
	const isEnabled = document.getElementById('recipient-enabled').checked;
	const enableForAllTargets = document.getElementById('recipient-all-targets')?.checked ?? false;
	
	// Validation
	errorDiv.classList.add('d-none');
	if (window.JuFieldErrors.show(form, validateRecipientInput({ name, signalEnabled, emailEnabled, phone, email }, 'recipient-'))) {
		return;
	}
	
	btn.disabled = true;
	errorDiv.classList.add('d-none');
	
	try {
		const payload = recipientPayload({ name, isEnabled, enableForAllTargets, signalEnabled, emailEnabled, phone, email });
		
		const response = await window.apiFetch('/recipients', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		});
		
		if (response.ok) {
			const data = await response.json();
			bootstrap.Modal.getInstance(document.getElementById('addRecipientModal'))?.hide();
			form.reset();
			// A new entry must not stay hidden behind an active filter.
			clearRecipientSearch(false);
			loadRecipients();
			
			toastSaveResult(data, 'Recipient added successfully');
		} else {
			const errorMsg = await extractApiError(response, 'Failed to add recipient');
			errorDiv.textContent = errorMsg;
			errorDiv.classList.remove('d-none');
		}
	} catch (error) {
		console.error('Add recipient error:', error);
		errorDiv.textContent = 'Network error. Please check your connection.';
		errorDiv.classList.remove('d-none');
	} finally {
		btn.disabled = false;
		btn.innerHTML = originalBtnText;
	}
}

// A channel's fields exist only while its switch is on (DESIGN.md "Optional field groups"): the group is hidden,
// its input disabled and its field error removed. Entered values stay in the DOM while the dialog is open.
function syncChannelFields(scope) {
	if (!scope) return;
	window.JuOptionalGroups.syncSwitches(scope);
	const toggles = [...scope.querySelectorAll('.ju-channel input[role="switch"]')];
	const anyOn = toggles.some((toggle) => toggle.checked);
	for (const row of scope.querySelectorAll('.ju-channel')) {
		const on = Boolean(row.querySelector('input[role="switch"]')?.checked);
		for (const field of row.querySelectorAll('.ju-channel-body input')) {
			field.disabled = !on;
			if (!on) window.JuFieldErrors.clear(field);
		}
	}
	// The "at least one channel" error is moot once any channel is on; the saved-values hint and test result need a test button.
	if (anyOn) toggles.forEach((toggle) => window.JuFieldErrors.clear(toggle));
	const hint = scope.querySelector('[data-channel-hint]');
	if (hint) hint.hidden = !anyOn;
}
// Signal switch gate: without a registered Signal account (same payload as /settings/signal/status)
// Signal cannot be switched on; an already active switch may only be switched off.
let _signalAccountOk = null; // null = unknown, never blocks
async function refreshSignalAccountStatus() {
	try {
		const response = await window.apiFetch('/signal/status');
		if (!response.ok) return;
		const data = await response.json();
		if (data && typeof data.registered === 'boolean') {
			_signalAccountOk = data.registered === true && data.reachable !== false;
		}
	} catch (error) {
		console.warn('Signal status unavailable:', error);
	}
}
function applySignalGate(scope) {
	const toggle = scope?.querySelector('input[id$="signal-enabled"]');
	const hint = scope?.querySelector('[data-signal-gate]');
	if (!toggle || !hint) return;
	const blocked = _signalAccountOk === false;
	hint.hidden = !blocked;
	// A hidden element would still be read as the description, so the link exists only while the hint shows.
	if (blocked) toggle.setAttribute('aria-describedby', hint.id);
	else toggle.removeAttribute('aria-describedby');
	const lock = blocked && !toggle.checked;
	toggle.disabled = lock;
	if (lock) toggle.setAttribute('aria-disabled', 'true');
	else toggle.removeAttribute('aria-disabled');
}
async function openSignalGate(dialog) {
	applySignalGate(dialog);
	await refreshSignalAccountStatus();
	applySignalGate(dialog);
	syncChannelFields(dialog);
}
// Edit Recipient - open modal
async function editRecipient(recipientId) {
	try {
		const response = await window.apiFetch(`/recipients/${recipientId}`);
		if (!response.ok) throw new Error('HTTP ' + response.status);
		
		const r = await response.json();
		
		const idInput = document.getElementById('edit-recipient-id');
		const nameInput = document.getElementById('edit-recipient-name');
		const phoneInput = document.getElementById('edit-recipient-phone');
		const emailInput = document.getElementById('edit-recipient-email');
		const signalCheckbox = document.getElementById('edit-recipient-signal-enabled');
		const emailCheckbox = document.getElementById('edit-recipient-email-enabled');
		const enabledInput = document.getElementById('edit-recipient-enabled');
		const errorDiv = document.getElementById('edit-recipient-error');
		
		if (idInput) idInput.value = r.id;
		if (nameInput) nameInput.value = r.name;
		if (enabledInput) enabledInput.checked = r.is_enabled;
		const allTargetsInput = document.getElementById('edit-recipient-all-targets');
		if (allTargetsInput) allTargetsInput.checked = Boolean(r.enable_for_all_targets);
		const userNote = document.getElementById('edit-recipient-user-note');
		if (userNote) userNote.hidden = !r.is_user_linked;
		if (errorDiv) errorDiv.classList.add('d-none');
		
		if (phoneInput) phoneInput.value = r.phone || '';
		if (emailInput) emailInput.value = r.email || '';
		if (signalCheckbox) signalCheckbox.checked = !!r.phone;
		if (emailCheckbox) emailCheckbox.checked = !!r.email;
		// Saved state gates test messages and confirms bulk assignment removal.
		_editSaved = {
			phone: r.phone || '',
			email: r.email || '',
			allTargets: Boolean(r.enable_for_all_targets),
			targetCount: r.targets?.length ?? 0,
			userLinked: Boolean(r.is_user_linked),
		};
		_clearTestResult();
		updateEditTestButtons();
		
		const modal = document.getElementById('editRecipientModal');
		if (modal) {
			// Use existing instance or create new one (avoids aria-hidden focus issues)
			const bsModal = bootstrap.Modal.getInstance(modal) || new bootstrap.Modal(modal);
			bsModal.show();
		}
	} catch (error) {
		console.error('Edit recipient error:', error);
		window.justUpToast.show('Failed to load recipient', 'danger');
	}
}

// ─── Test messages ───────────────────────────────────────────────────────────
// The server always tests the SAVED recipient configuration (what alerts will use), so the dialog
// only enables a test button while the field still matches the saved value.
const TEST_POLL_INTERVAL_MS = 2000;
const TEST_POLL_MAX_ATTEMPTS = 25;
const TEST_CHANNEL_LABELS = { signal: 'Signal', email: 'Email', all: 'Test message' };
const _testInFlight = new Set();
let _editSaved = { phone: '', email: '' };

function _sleep(ms) {
	return new Promise((resolve) => setTimeout(resolve, ms));
}

async function _pollTestStatus(recipientId, queueId) {
	for (let attempt = 0; attempt < TEST_POLL_MAX_ATTEMPTS; attempt++) {
		await _sleep(TEST_POLL_INTERVAL_MS);
		const response = await window.apiFetch(`/recipients/${recipientId}/test/${queueId}`);
		if (!response.ok) {
			return { state: 'failed', message: await extractApiError(response, 'Could not read the delivery status') };
		}
		const data = await response.json();
		if (data.state !== 'pending') return data;
	}
	return { state: 'pending', message: 'Still waiting for delivery. Check the Spooler log for the result.' };
}

/**
 * Queue a test message for a saved recipient and wait for the delivery result.
 * @param {number} recipientId
 * @param {'signal'|'email'|'all'} channel
 * @param {{setBusy?: function(boolean), report?: function(Array)}} ui - callbacks for progress/result
 * @returns {Promise<Array|null>} lines [{channel, state: sending|sent|failed|pending, message}], null if already running
 */
async function sendRecipientTest(recipientId, channel, ui = {}) {
	const key = String(recipientId);
	if (_testInFlight.has(key)) return null;  // double-click guard
	_testInFlight.add(key);
	ui.setBusy?.(true);
	const report = (lines) => ui.report?.(lines);
	report([{ channel, state: 'sending', message: 'Sending test message…' }]);
	let lines;
	try {
		const response = await window.apiFetch(`/recipients/${recipientId}/test`, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ channel }),
		});
		if (!response.ok) {
			lines = [{ channel, state: 'failed', message: await extractApiError(response, 'Failed to send test message') }];
		} else {
			const { results } = await response.json();
			lines = results.map((r) => ({ channel: r.channel, state: r.state === 'queued' ? 'sending' : 'failed', message: r.message }));
			report(lines);
			lines = await Promise.all(results.map(async (r, i) => {
				if (r.state !== 'queued') return lines[i];
				try {
					const final = await _pollTestStatus(recipientId, r.queue_id);
					return { channel: r.channel, state: final.state, message: final.message };
				} catch (pollError) {
					console.warn('Test delivery status failed:', pollError);
					return { channel: r.channel, state: 'pending', message: 'Delivery status unavailable. Check the Spooler log for the result.' };
				}
			}));
		}
	} catch (error) {
		console.error('Send test message error:', error);
		lines = [{ channel, state: 'failed', message: 'Network error. Please check your connection.' }];
	} finally {
		_testInFlight.delete(key);
		ui.setBusy?.(false);
	}
	report(lines);
	return lines;
}

const TEST_STATE_VIEW = {
	sending: { icon: null, cls: 'text-body-secondary' },
	pending: { icon: null, cls: 'text-warning' },
	sent: { icon: 'check_circle', cls: 'text-success' },
	failed: { icon: 'error', cls: 'text-danger' },
};

function _clearTestResult() {
	document.getElementById('edit-recipient-test-result')?.replaceChildren();
}

// Result lines inside the aria-live region of the dialog (textContent only, no HTML injection)
function renderTestResult(lines) {
	const box = document.getElementById('edit-recipient-test-result');
	if (!box) return;
	box.replaceChildren();
	for (const line of lines) {
		const view = TEST_STATE_VIEW[line.state] || TEST_STATE_VIEW.failed;
		const row = document.createElement('div');
		row.className = `ju-test-result-line ${view.cls}`;
		const icon = document.createElement('span');
		icon.setAttribute('aria-hidden', 'true');
		if (line.state === 'sending') {
			// A running test is S6 (DC-STATE): spinner and word, aria-busy, no icon glyph.
			icon.className = 'spinner-border spinner-border-sm';
			row.setAttribute('aria-busy', 'true');
		} else {
			icon.className = 'material-icons ju-icon-inline';
			icon.textContent = view.icon;
		}
		const message = `${TEST_CHANNEL_LABELS[line.channel] || line.channel}: ${line.message}`;
		if (line.state === 'pending') row.append(window.JuWarning.create(message));
		else {
			const text = document.createElement('span');
			text.textContent = message;
			row.append(icon, text);
		}
		box.appendChild(row);
	}
}

// Enable a channel test only while its toggle is on and the field equals the saved value
function updateEditTestButtons() {
	const busy = _testInFlight.has(String(document.getElementById('edit-recipient-id')?.value));
	const testable = {};
	let dirty = false;
	for (const [channel, field] of [['signal', 'phone'], ['email', 'email']]) {
		const checked = document.getElementById(`edit-recipient-${channel}-enabled`)?.checked ?? false;
		const value = document.getElementById(`edit-recipient-${field}`)?.value?.trim() ?? '';
		testable[channel] = checked && !!_editSaved[field] && value === _editSaved[field];
		if ((_editSaved[field] || value) && !testable[channel]) dirty = true;
		const btn = document.getElementById(`edit-recipient-test-${channel}`);
		if (btn) btn.disabled = busy || !testable[channel];
	}
	const allBtn = document.getElementById('edit-recipient-test-all');
	if (allBtn) allBtn.disabled = busy || !(testable.signal || testable.email);
	const hint = document.getElementById('edit-recipient-test-hint');
	if (hint) {
		hint.textContent = dirty
			? 'A channel is unsaved or switched off: tests use the saved values. Save changes first.'
			: 'Tests use the saved channels. Save changes first to test new values.';
	}
}

async function sendTestFromDialog(channel) {
	const recipientId = Number(document.getElementById('edit-recipient-id')?.value);
	if (!recipientId) return;
	await sendRecipientTest(recipientId, channel, {
		setBusy: () => updateEditTestButtons(),
		report: renderTestResult,
	});
}

async function sendTestFromList(btn) {
	const recipientId = Number(btn.dataset.recipientId);
	const name = btn.dataset.recipientName || 'recipient';
	await sendRecipientTest(recipientId, 'all', {
		setBusy: (busy) => { btn.disabled = busy; },
		report: (lines) => {
			for (const line of lines) {
				if (line.state === 'sending') continue;
				const label = TEST_CHANNEL_LABELS[line.channel] || line.channel;
				window.justUpToast.show(`${name} · ${label}: ${line.message}`, line.state === 'sent' ? 'success' : 'warning');
			}
		},
	});
}

// Save Recipient edits
let _saveInFlight = false;
async function saveRecipient() {
	const btn = document.getElementById('edit-recipient-btn');
	const errorDiv = document.getElementById('edit-recipient-error');

	// Guard: required DOM elements
	if (!btn || !errorDiv) {
		console.error('saveRecipient: required DOM elements not found');
		return;
	}
	if (btn.disabled) return;

	const recipientId = document.getElementById('edit-recipient-id')?.value;
	const name = document.getElementById('edit-recipient-name')?.value?.trim();
	const signalEnabled = document.getElementById('edit-recipient-signal-enabled')?.checked ?? false;
	const emailEnabled = document.getElementById('edit-recipient-email-enabled')?.checked ?? false;
	const phone = document.getElementById('edit-recipient-phone')?.value?.trim() ?? '';
	const email = document.getElementById('edit-recipient-email')?.value?.trim() ?? '';
	const isEnabled = document.getElementById('edit-recipient-enabled')?.checked ?? true;
	const enableForAllTargets = document.getElementById('edit-recipient-all-targets')?.checked ?? false;

	errorDiv.classList.add('d-none');
	if (!recipientId) {
		errorDiv.textContent = 'Missing recipient. Close the dialog and try again.';
		errorDiv.classList.remove('d-none');
		return;
	}
	
	// Validation
	const editModal = document.getElementById('editRecipientModal');
	if (window.JuFieldErrors.show(editModal, validateRecipientInput({ name, signalEnabled, emailEnabled, phone, email, userLinked: _editSaved.userLinked, isEnabled }, 'edit-recipient-'))) {
		return;
	}
	
	if (_saveInFlight) return;
	_saveInFlight = true; // also covers the confirmation phase, where Save must stay enabled for the focus return
	errorDiv.classList.add('d-none');
	
	try {
		if (_editSaved.allTargets && !enableForAllTargets && _editSaved.targetCount > 0) {
			const count = _editSaved.targetCount;
			const confirmed = await window.confirmAction({
				title: 'Remove recipient from all targets?',
				message: `Saving with "Enable for all Targets" off removes this recipient from ${count} ${count === 1 ? 'target' : 'targets'}, including manually assigned targets.`,
				confirmLabel: 'Remove from all targets',
			});
			if (!confirmed) {
				_saveInFlight = false;
				return;
			}
		}
		// Optimistic close: the request continues in the background and reports through a toast.
		// The form keeps its values, so a failure reopens the dialog without data loss.
		const payload = recipientPayload({ name, isEnabled, enableForAllTargets, signalEnabled, emailEnabled, phone, email });
		const hidden = new Promise((resolve) => editModal.addEventListener('hidden.bs.modal', resolve, { once: true }));
		bootstrap.Modal.getInstance(editModal)?.hide();
		_saveInFlight = false;
		void submitRecipientUpdate(recipientId, payload, name, errorDiv, editModal, hidden);
	} catch (error) {
		console.error('Save recipient error:', error);
		_saveInFlight = false;
	}
}

// Background PATCH of an edited recipient; a failure reopens the dialog with the error.
async function submitRecipientUpdate(recipientId, payload, name, errorDiv, editModal, hidden) {
	const reopen = async (message) => {
		await hidden; // Bootstrap ignores show() while the hide transition runs
		errorDiv.textContent = message;
		errorDiv.classList.remove('d-none');
		(bootstrap.Modal.getInstance(editModal) || new bootstrap.Modal(editModal)).show();
		window.justUpToast.show(`Saving "${name}" failed: ${message}`, 'danger');
	};
	try {
		const response = await window.apiFetch(`/recipients/${recipientId}`, {
			method: 'PATCH',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		});
		if (response.ok) {
			const data = await response.json();
			loadRecipients();
			toastSaveResult(data, 'Recipient updated successfully');
		} else {
			await reopen(await extractApiError(response, 'Failed to update recipient'));
		}
	} catch (error) {
		console.error('Save recipient error:', error);
		await reopen('Network error. Please check your connection.');
	}
}

// Ask for confirmation in a Bootstrap modal; resolves true only on explicit confirm.
function confirmDeleteRecipient(recipientName) {
	return window.confirmViaModal({ modalId: 'deleteRecipientModal', confirmId: 'confirm-delete-recipient-btn', nameId: 'delete-recipient-name', name: recipientName });
}

// Delete Recipient
async function deleteRecipient(recipientId, recipientName) {
	const row = document.querySelector(`.delete-recipient-btn[data-recipient-id="${recipientId}"]`);
	if (row?.dataset.userLinked === '1') return; // the server refuses it as well (409)
	if (!(await confirmDeleteRecipient(recipientName))) {
		return;
	}

	try {
		// Use apiFetch for proper auth/CSRF handling
		const response = await window.apiFetch(`/recipients/${recipientId}`, { method: 'DELETE' });
		
		if (response.ok) {
			loadRecipients();
			window.justUpToast.show('Recipient deleted', 'success');
		} else {
			window.justUpToast.show(await extractApiError(response, 'Failed to delete recipient'), 'danger');
		}
	} catch (error) {
		console.error('Delete recipient error:', error);
		window.justUpToast.show('Network error. Please check your connection.', 'danger');
	}
}

// Toggle Recipient Enabled/Disabled
async function toggleRecipientEnabled(recipientId, currentlyEnabled) {
	try {
		const response = await window.apiFetch(`/recipients/${recipientId}`, {
			method: 'PATCH',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ is_enabled: !currentlyEnabled }),
		});
		
		if (response.ok) {
			loadRecipients();
			window.justUpToast.show(currentlyEnabled ? 'Recipient paused' : 'Recipient enabled', 'success');
		} else {
			window.justUpToast.show(await extractApiError(response, 'Failed to update recipient'), 'danger');
		}
	} catch (error) {
		console.error('Toggle recipient error:', error);
		window.justUpToast.show('Network error. Please check your connection.', 'danger');
	}
}

// Event Listeners
document.addEventListener('DOMContentLoaded', () => {
	// Load recipients when HTMX settles the recipients fragment
	document.body.addEventListener('htmx:afterSettle', (event) => {
		if (event.target.id === 'recipients-pane' || event.target.closest('#recipients-pane')) {
			loadRecipients();
		}
	});
	
	for (const id of ['addRecipientModal', 'editRecipientModal']) {
		const dialog = document.getElementById(id);
		if (!dialog) continue;
		dialog.addEventListener('show.bs.modal', () => { syncChannelFields(dialog); openSignalGate(dialog); });
		dialog.addEventListener('change', (e) => {
			if (e.target.matches('.ju-channel input[role="switch"]')) {
				syncChannelFields(dialog);
				applySignalGate(dialog);
			}
		});
		dialog.querySelector('[data-open-signal-tab]')?.addEventListener('click', (e) => {
			e.preventDefault();
			bootstrap.Modal.getInstance(dialog)?.hide();
			document.getElementById('signal-tab')?.click();
		});
	}
	// Test message buttons and unsaved-change detection in the edit dialog
	for (const btn of document.querySelectorAll('[data-test-channel]')) {
		btn.addEventListener('click', () => sendTestFromDialog(btn.dataset.testChannel));
	}
	for (const id of ['phone', 'email', 'signal-enabled', 'email-enabled']) {
		const input = document.getElementById(`edit-recipient-${id}`);
		if (input) {
			input.addEventListener('input', updateEditTestButtons);
			input.addEventListener('change', updateEditTestButtons);
		}
	}
	// The submit buttons are type="submit" form=..., so the form submit is the only entry point
	const addRecipientForm = document.getElementById('add-recipient-form');
	if (addRecipientForm) {
		addRecipientForm.addEventListener('submit', (e) => {
			e.preventDefault();
			addRecipient();
		});
	}
	
	const editRecipientForm = document.getElementById('edit-recipient-form');
	if (editRecipientForm) {
		editRecipientForm.addEventListener('submit', (e) => {
			e.preventDefault();
			saveRecipient();
		});
	}
});

// Export for global access (namespaced)
window.SettingsPage = window.SettingsPage || {};
window.SettingsPage.Recipients = {
	loadRecipients,
	syncChannelFields,
	openSignalGate,
	recipientPayload,
	validateRecipientInput,
	addRecipient,
	editRecipient,
	saveRecipient,
	deleteRecipient,
	sendRecipientTest,
	updateEditTestButtons,
	recheckSignalFromList,
};
