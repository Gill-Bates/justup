//
// app/static/js/alerts-panel.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/** Alerts panel on the notifications page: filter auto-submit, acknowledge and acknowledge-all actions. */
(function () {
	'use strict';
	function toastError(message) {
		if (window.justUpToast && window.justUpToast.error) window.justUpToast.error(message);
	}

	async function post(url, failMessage, logLabel, button) {
		if (button) button.disabled = true;
		try {
			const resp = await window.apiFetch(url, { method: 'POST' });
			if (resp.ok) {
				window.location.reload();
				return;
			}
			const message = await window.JuApiError.fromResponse(resp, failMessage);
			console.error(logLabel, resp.status, message);
			toastError(message);
		} catch (e) {
			console.error(logLabel, e);
			toastError('Network error: ' + e.message);
		}
		if (button) button.disabled = false;
	}

	const filters = document.getElementById('alert-filters');
	if (filters) {
		filters.addEventListener('change', function (event) {
			if (event.target.matches('select[name="target_id"], select[name="status"], input[type="date"]')) {
				filters.requestSubmit();
			}
		});
	}

	const table = document.getElementById('alerts-table');
	if (table) {
		table.addEventListener('click', function (event) {
			const button = event.target.closest('button[data-alert-id]');
			if (button && !button.disabled) {
				post('/alerts/' + encodeURIComponent(button.dataset.alertId) + '/acknowledge', 'Failed to acknowledge alert', 'Acknowledge failed:', button);
			}
		});
	}

	const ackAll = document.getElementById('close-all-alerts-btn');
	if (ackAll) {
		ackAll.addEventListener('click', async function () {
			if (ackAll.disabled) return;
			const ok = await window.confirmAction({ title: 'Acknowledge all alerts', message: 'All open alerts are acknowledged, not only the filtered ones. Ongoing ones stay open until recovery; recovered ones are resolved.', confirmLabel: 'Acknowledge all' });
			if (ok) post('/alerts/acknowledge-all', 'Failed to acknowledge alerts', 'Acknowledge all failed:', ackAll);
		});
	}
})();
