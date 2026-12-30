//
// app/static/js/settings.spooler.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/**
 * Notification Spooler UI module for Settings → Spooler tab.
 * Loads stats tiles, log table with filtering/pagination, and flush action.
 *
 * Depends on:
 *   - apiFetch    → global auth-aware fetch wrapper (from base.html / app.js)
 *   - justUpToast → global toast utility (from base.html / app.js)
 */

(function () {
	'use strict';

	const API = {
		stats: '/settings/notification-queue/stats',
		log: '/settings/notification-queue/log',
		flush: '/settings/notification-queue/flush',
		clearLog: '/settings/notification-queue/clear-log',
	};

	let _currentPage = 0;
	const PAGE_SIZE = 50;
	// DOM instance the listeners are bound to (HTMX may replace the fragment)
	let _boundRoot = null;
	// Latest loadLog() request: older responses must not overwrite newer ones
	let _logGeneration = 0;
	let _logAbort = null;
	let _statsGeneration = 0;
	let _flushable = false;
	let _flushBusy = false;
	let _unsubLive = null;
	let _unsubState = null;
	let _lastStats = null;
	let _liveState = 'unknown';

	function syncFlushButton() {
		const button = document.getElementById('spooler-flush-btn');
		if (button) button.disabled = _flushBusy || !_flushable;
	}

	function _isLiveDisconnected() {
		return _liveState === 'reconnecting' || _liveState === 'fallback'
			|| _liveState === 'offline' || _liveState === 'authentication-lost';
	}

	function _liveSuffix() {
		if (_liveState === 'reconnecting') return ' — live updates interrupted, reconnecting (may be stale)';
		if (_liveState === 'fallback') return ' — live updates unavailable (may be stale)';
		if (_liveState === 'offline') return ' — server unreachable (status stale)';
		if (_liveState === 'authentication-lost') return ' — session expired';
		return '';
	}

	function _cleanupSubscriptions() {
		if (typeof _unsubLive === 'function') { _unsubLive(); _unsubLive = null; }
		if (typeof _unsubState === 'function') { _unsubState(); _unsubState = null; }
	}

	function _ensureActiveRoot() {
		if (!_boundRoot || !_boundRoot.isConnected) {
			_cleanupSubscriptions();
			_boundRoot = null;
			return false;
		}
		return true;
	}

	function unavailableStats(generation, root) {
		if (generation !== _statsGeneration || root !== _boundRoot) return;
		_lastStats = null;
		_setText('spooler-health-text', 'Queue status unavailable');
	}

	function _validCounts(data) {
		return Boolean(data && Number.isSafeInteger(data.pending) && data.pending >= 0
			&& Number.isSafeInteger(data.failed) && data.failed >= 0);
	}

	function _applyStats(data) {
		if (!_validCounts(data)) return false;
		_lastStats = data;
		_flushable = data.pending > 0 || data.failed > 0;
		syncFlushButton();

		_setText('spooler-stat-queue', data.pending || 0);
		_setText('spooler-stat-failed', data.failed || 0);
		_setText('spooler-stat-sent', data.sent || 0);
		_setText('spooler-stat-processing', data.processing || 0);
		_renderChannels(data.channels || {});
		_renderHealth(data);
		return true;
	}

	function _applySnapshot(snapshot) {
		if (!_ensureActiveRoot()) return;
		if (!_validCounts(snapshot)) return;
		// Advance generation so an older in-flight initial HTTP fetch cannot overwrite newer SSE data.
		++_statsGeneration;
		_applyStats(snapshot);
		const log = snapshot.log;
		if (!log || !Array.isArray(log.entries)) return;
		const statusEl = document.getElementById('spooler-filter-status');
		const channelEl = document.getElementById('spooler-filter-channel');
		if (!statusEl || !channelEl) return;

		const statusVal = statusEl.value;
		const channelVal = channelEl.value;
		const filtered = Boolean(statusVal || channelVal);
		const complete = log.complete === true || log.total <= log.entries.length;
		const matching = log.entries.filter(function (entry) {
			if (statusVal && entry.status !== statusVal) return false;
			if (channelVal && entry.channel_type !== channelVal) return false;
			return true;
		});
		const total = complete ? matching.length : Number.isSafeInteger(log.total) ? log.total : matching.length;
		const maxPage = Math.max(0, Math.ceil(matching.length / PAGE_SIZE) - 1);
		if (complete && _currentPage > maxPage) _currentPage = maxPage;
		const offset = _currentPage * PAGE_SIZE;
		if (!complete && offset >= matching.length) {
			// Newer pushed window does not cover this deeper page; keep visible rows and mark partial state.
			_setText('spooler-log-info', `(${total} entries; newest ${log.entries.length} live)`);
			return;
		}
		++_logGeneration;
		if (_logAbort) { _logAbort.abort(); _logAbort = null; }
		_renderLogTable(matching.slice(offset, offset + PAGE_SIZE), filtered);
		_renderPagination(complete ? matching.length : total);
		_setText(
			'spooler-log-info',
			total > 0 ? (complete ? `(${total} entries)` : `(${total} entries; newest ${log.entries.length} live)`) : '',
		);
	}

	function _onLiveState(next) {
		if (!_ensureActiveRoot()) return;
		_liveState = next;
		if (_isLiveDisconnected()) {
			if (_lastStats) _renderHealth(_lastStats);
			else _setText('spooler-health-text', 'Queue status unavailable' + _liveSuffix());
		} else if (_lastStats) {
			_renderHealth(_lastStats);
		}
	}

	// ── Stats Tiles ───────────────────────────────────────────────────────

	async function loadStats() {
		const generation = ++_statsGeneration;
		const root = _boundRoot;
		_flushable = false;
		syncFlushButton();
		_setText('spooler-health-text', 'Loading status…');
		try {
			const res = await apiFetch(API.stats);
			if (generation !== _statsGeneration || root !== _boundRoot) return;
			if (!res.ok) { unavailableStats(generation, root); return; }
			const data = await res.json();
			if (generation !== _statsGeneration || root !== _boundRoot) return;
			if (!_applyStats(data)) {
				unavailableStats(generation, root);
			}
		} catch (err) {
			unavailableStats(generation, root);
			console.error('Spooler stats error:', err);
		}
	}

	// Failed handoffs of the last 24 h (server window) keep the queue from looking healthy.
	function _healthState(data) {
		const failed = Number.isInteger(data.failed_recent) && data.failed_recent >= 0 ? data.failed_recent : (data.failed || 0);
		if (failed > 0) {
			return { tone: 'danger', text: failed + ' handoff failure(s) in the last 24 h' };
		}
		if ((data.cooldowns || []).length > 0 || (data.max_retry_count || 0) > 0) {
			return { tone: 'warning', text: 'SMTP/Signal handoff is being retried' };
		}
		return { tone: 'neutral', text: 'No failed handoffs in the last 24 h' };
	}

	function _renderHealth(data) {
		const state = _healthState(data);
		const disconnected = _isLiveDisconnected();
		const dot = document.getElementById('spooler-health-dot');
		if (dot) dot.className = window.JuStatusDot.classes(disconnected ? 'warning' : state.tone);
		_setText('spooler-health-text', state.text + _liveSuffix());
	}

	function _renderChannels(channels) {
		document.querySelectorAll('#spooler-channel-status [data-channel]').forEach(function (row) {
			const info = channels[row.getAttribute('data-channel')] || {};
			['pending', 'failed'].forEach(function (field) {
				const value = row.querySelector('[data-field="' + field + '"]');
				if (value) value.textContent = String(info[field] || 0);
			});
			let hasTimes = false;
			['next_attempt_at', 'oldest_at', 'cooldown_until'].forEach(function (field) {
				const wrapper = row.querySelector('[data-time-field="' + field + '"]');
				if (!wrapper) return;
				const raw = info[field];
				const value = wrapper.querySelector('[data-field="' + field + '"]');
				wrapper.hidden = !raw;
				hasTimes = hasTimes || !!raw;
				if (value) {
					value.textContent = raw ? _formatTime(raw) : '';
					value.dateTime = raw || '';
				}
			});
			const times = row.querySelector('.spooler-channels__times');
			if (times) times.hidden = !hasTimes;
		});
	}

	// ── Log Table ─────────────────────────────────────────────────────────

	async function loadLog() {
		const statusEl = document.getElementById('spooler-filter-status');
		const channelEl = document.getElementById('spooler-filter-channel');
		if (!statusEl || !channelEl) return;

		const params = new URLSearchParams();
		params.set('limit', String(PAGE_SIZE));
		params.set('offset', String(_currentPage * PAGE_SIZE));

		const statusVal = statusEl.value;
		const channelVal = channelEl.value;
		if (statusVal) params.set('status', statusVal);
		if (channelVal) params.set('channel', channelVal);

		const generation = ++_logGeneration;
		if (_logAbort) _logAbort.abort();
		const abort = new AbortController();
		_logAbort = abort;
		try {
			const res = await apiFetch(API.log + '?' + params.toString(), { signal: abort.signal });
			if (generation !== _logGeneration || !res.ok) return;
			const data = await res.json();
			if (generation !== _logGeneration) return;

			// The data shrank below the requested page; jump to the last valid page (strictly lower, so this runs once).
			if (data.total > 0 && (!data.entries || data.entries.length === 0) && _currentPage > 0) {
				_currentPage = Math.max(0, Math.ceil(data.total / PAGE_SIZE) - 1);
				return loadLog();
			}

			_renderLogTable(data.entries, Boolean(statusVal || channelVal));
			_renderPagination(data.total);
			_setText('spooler-log-info', data.total > 0 ? `(${data.total} entries)` : '');
		} catch (err) {
			if (generation !== _logGeneration || (err && err.name === 'AbortError')) return;
			console.error('Spooler log error:', err);
		}
	}

	function _renderLogTable(entries, filtered) {
		const tbody = document.getElementById('spooler-log-body');
		if (!tbody) return;

		if (!entries || entries.length === 0) {
			tbody.innerHTML = '<tr><td colspan="8" class="spooler-log__state text-body-secondary">'
				+ (filtered ? 'No matching entries' : 'No entries') + '</td></tr>';
			return;
		}

		const rows = entries.map(function (e) {
			const channelIcon = _channelIcon(e.channel_type);

			const statusBadge = _statusBadge(e.status, e.retry_count, e.channel_type);
			const errorCell = e.last_error
				? '<span class="text-danger" title="' + escapeHtml(e.last_error) + '">' + escapeHtml(e.last_error.substring(0, 160)) + (e.last_error.length > 160 ? '…' : '') + '</span>'
				: '<span class="text-body-secondary">–</span>';

			const timeStr = _formatTime(e.updated_at);
			const recipientDisplay = escapeHtml(e.recipient_name || e.recipient_address);
			const targetPath = '/ui/targets/' + encodeURIComponent(e.target_id);
			const eventUrl = typeof e.event_url === 'string' && e.event_url.startsWith(targetPath + '?from=')
				? e.event_url : null;
			const unavailable = e.notification_type === 'alert' && !eventUrl
				? '<span class="d-block text-body-secondary">Event unavailable</span>' : '';
			const targetDisplay = e.target_name
				? '<a href="' + escapeHtml(eventUrl || targetPath) + '" class="text-decoration-none">' + escapeHtml(e.target_name) + '</a>' + unavailable
				: '<span class="text-body-secondary">' + (e.target_id ? 'Target unavailable' : '–') + '</span>';

			return '<tr>'
				+ '<td data-label="Time" class="small text-nowrap">' + timeStr + '</td>'
				+ '<td data-label="Channel" class="small text-center ju-cell-icon">' + channelIcon + '</td>'
				+ '<td data-label="Target" class="small ju-cell-text">' + targetDisplay + '</td>'
				+ '<td data-label="Recipient" class="small ju-cell-text">' + recipientDisplay + '</td>'
				+ '<td data-label="Type" class="small">' + _typeBadge(e.notification_type) + '</td>'
				+ '<td data-label="Status">' + statusBadge + '</td>'
				+ '<td data-label="Retries" class="text-center small">' + (e.retry_count || 0) + '</td>'
				+ '<td data-label="Error" class="small ju-cell-text">' + errorCell + '</td>'
				+ '</tr>';
		});

		tbody.innerHTML = rows.join('');
	}

	function _renderPagination(total) {
		const container = document.getElementById('spooler-pagination');
		if (!container) return;

		const totalPages = Math.ceil(total / PAGE_SIZE);
		if (totalPages <= 1) {
			container.innerHTML = '';
			return;
		}

		let html = '<nav aria-label="Spooler log pages"><ul class="pagination pagination-sm mb-0">';
		html += '<li class="page-item' + (_currentPage === 0 ? ' disabled' : '') + '">'
			+ '<a class="page-link" href="#" data-page="' + (_currentPage - 1) + '" aria-label="Previous page"' + (_currentPage === 0 ? ' aria-disabled="true"' : '') + '>&laquo;</a></li>';

		// Page numbers (show max 7)
		const start = Math.max(0, _currentPage - 3);
		const end = Math.min(totalPages, start + 7);
		for (let i = start; i < end; i++) {
			html += '<li class="page-item' + (i === _currentPage ? ' active' : '') + '">'
				+ '<a class="page-link" href="#" data-page="' + i + '"' + (i === _currentPage ? ' aria-current="page"' : '') + '>' + (i + 1) + '</a></li>';
		}

		html += '<li class="page-item' + (_currentPage >= totalPages - 1 ? ' disabled' : '') + '">'
			+ '<a class="page-link" href="#" data-page="' + (_currentPage + 1) + '" aria-label="Next page"' + (_currentPage >= totalPages - 1 ? ' aria-disabled="true"' : '') + '>&raquo;</a></li>';
		html += '</ul></nav>';

		container.innerHTML = html;

		container.querySelectorAll('[data-page]').forEach(function (link) {
			link.addEventListener('click', function (ev) {
				ev.preventDefault();
				const page = parseInt(this.getAttribute('data-page'), 10);
				if (page >= 0 && page < totalPages) {
					_currentPage = page;
					loadLog();
				}
			});
		});
	}

	// ── Flush ─────────────────────────────────────────────────────────────

	async function flushQueue() {
		if (_flushBusy || !_flushable) return;
		const root = _boundRoot;
		_flushBusy = true;
		syncFlushButton();
		try {
			if (!(await window.confirmAction({ title: 'Delete queued notifications', message: 'All pending and failed notifications are deleted from the queue. This cannot be undone.', confirmLabel: 'Delete all' }))) return;
			if (!_flushable || root !== _boundRoot || !root?.isConnected) return;
			const res = await apiFetch(API.flush, { method: 'DELETE' });
			if (!res.ok) {
				const err = await res.json().catch(function () { return {}; });
				throw new Error(window.JuApiError.message(err.detail, 'Flush failed'));
			}
			const data = await res.json();
			window.justUpToast?.success?.('Flushed ' + (data.deleted || 0) + ' notifications');
			_currentPage = 0;
			loadLog();
		} catch (err) {
			console.error('Flush error:', err);
			window.justUpToast?.error?.('Flush failed: ' + err.message);
		} finally {
			await loadStats();
			_flushBusy = false;
			syncFlushButton();
		}
	}

	// ── Clear Log ──────────────────────────────────────────────────────────

	async function clearLog() {
		const btn = document.getElementById('confirm-spooler-clear-log-btn');
		if (btn) btn.disabled = true;

		try {
			const res = await apiFetch(API.clearLog, { method: 'DELETE' });
			if (!res.ok) {
				const err = await res.json().catch(function () { return {}; });
				throw new Error(window.JuApiError.message(err.detail, 'Clear log failed'));
			}
			const data = await res.json();
			window.justUpToast?.success?.('Cleared ' + (data.deleted || 0) + ' log entries');
			bootstrap.Modal.getInstance(document.getElementById('spoolerClearLogModal'))?.hide();
			_currentPage = 0;
			loadStats();
			loadLog();
		} catch (err) {
			console.error('Clear log error:', err);
			window.justUpToast?.error?.('Clear log failed: ' + err.message);
		} finally {
			if (btn) btn.disabled = false;
		}
	}

	// ── Helpers ───────────────────────────────────────────────────────────

	function _setText(id, text) {
		const el = document.getElementById(id);
		if (el) el.textContent = String(text);
	}

	// Channel is shown as an icon only; the name stays available as tooltip and screen-reader text.
	function _channelIcon(channelType) {
		const channel = channelType === 'signal' ? ['chat', 'Signal'] : ['email', 'Email'];
		return '<span title="' + channel[1] + '">'
			+ '<span class="material-icons" style="font-size:16px;vertical-align:middle;" aria-hidden="true">' + channel[0] + '</span>'
			+ '<span class="visually-hidden">' + channel[1] + '</span></span>';
	}

	// "sent" only means the server accepted the message; the caveat is documented, not shown as tooltip.
	function _statusBadge(status, retries, channelType) {
		const handoff = channelType === 'signal' ? 'Signal handoff' : 'SMTP handoff';
		const map = {
			pending: ['warning', 'Waiting for handoff', 'Waiting for ' + handoff],
			processing: ['info', 'Handing over', 'Being handed to the server'],
			sent: ['success', 'Sent', ''],
			failed: ['danger', 'Handoff failed', 'Handoff to the server failed'],
		};
		const entry = map[status];
		if (!entry) return JuStatusDot.html('neutral', status);
		const retrying = status === 'pending' && retries > 0;
		const label = retrying ? 'Retrying handoff' : entry[1];
		const title = retrying ? handoff + ' is being retried' : entry[2];
		return JuStatusDot.html(entry[0], label, { title });
	}

	function _typeBadge(type) {
		const map = {
			alert: '🔔',
			test: '🧪',
			welcome: '👋',
		};
		return (map[type] || '') + ' ' + escapeHtml(type);
	}

	function _formatTime(isoStr) {
		if (!isoStr) return '–';
		try {
			const d = new Date(parseUtcTimestamp(isoStr));
			if (isNaN(d.getTime())) return isoStr.substring(0, 19);
			return d.toLocaleString(undefined, {
				month: 'short', day: 'numeric',
				hour: '2-digit', minute: '2-digit', second: '2-digit',
			});
		} catch (_e) {
			return isoStr.substring(0, 19);
		}
	}

	// ── Init ──────────────────────────────────────────────────────────────

	function init() {
		const root = document.getElementById('spooler-stat-queue');
		// Same DOM instance: listeners are already bound, only refresh the data
		if (root && root === _boundRoot) {
			loadStats();
			loadLog();
			return;
		}
		_boundRoot = root;
		_cleanupSubscriptions();
		_lastStats = null;
		_liveState = 'unknown';
		loadStats();
		loadLog();

		const flushBtn = document.getElementById('spooler-flush-btn');
		if (flushBtn) {
			flushBtn.addEventListener('click', flushQueue);
		}

		const clearLogBtn = document.getElementById('confirm-spooler-clear-log-btn');
		if (clearLogBtn) {
			clearLogBtn.addEventListener('click', clearLog);
		}

		const statusFilter = document.getElementById('spooler-filter-status');
		const channelFilter = document.getElementById('spooler-filter-channel');
		if (statusFilter) statusFilter.addEventListener('change', function () { _currentPage = 0; loadLog(); });
		if (channelFilter) channelFilter.addEventListener('change', function () { _currentPage = 0; loadLog(); });

		const live = window.JustUpLive && window.JustUpLive.client;
		if (live && typeof live.subscribe === 'function') {
			_liveState = typeof live.state === 'function' ? live.state() : 'unknown';
			_unsubLive = live.subscribe(['queue.snapshot'], function (events) {
				if (!_ensureActiveRoot() || !Array.isArray(events) || events.length === 0) return;
				const latest = events[events.length - 1];
				if (latest && latest.data) _applySnapshot(latest.data);
			}, {
				coalesceMs: 100,
				resync: function () {
					if (!_ensureActiveRoot()) return;
					loadStats();
					loadLog();
				},
			});
			if (typeof live.onState === 'function') {
				_unsubState = live.onState(_onLiveState);
			}
		}
	}

	// Entry point: run init when spooler pane is revealed via HTMX
	// The HTMX after-settle event calls window._initSpoolerTab()
	window._initSpoolerTab = init;
	// Test hook: pure state helpers
	window._spoolerInternals = {
		healthState: _healthState,
		statusBadge: _statusBadge,
		channelIcon: _channelIcon,
		applySnapshot: _applySnapshot,
		setLiveState: _onLiveState,
	};

	// Also try immediate init if already in DOM (e.g. direct page load)
	if (document.getElementById('spooler-stat-queue')) {
		init();
	}
})();
