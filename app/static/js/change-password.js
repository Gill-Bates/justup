//
// app/static/js/change-password.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/**
 * Mandatory password change form (bootstrap admin or admin-reset login).
 * Authenticates through the session cookie and the CSRF double-submit header.
 */
(function () {
	'use strict';

	function showError(box, message) {
		box.textContent = message;
		box.classList.remove('d-none');
	}

	function init() {
		const form = document.getElementById('change-password-form');
		const errBox = document.getElementById('error-msg');
		const newInput = document.getElementById('new-password');
		const confirmInput = document.getElementById('confirm-password');
		if (!form || !errBox || !newInput || !confirmInput) {
			console.error('Change password form: required DOM elements missing');
			return;
		}
		const submitBtn = form.querySelector('button[type="submit"]');
		const originalBtnHtml = submitBtn.innerHTML;

		form.addEventListener('submit', async function (e) {
			e.preventDefault();
			errBox.classList.add('d-none');
			window.JuFieldErrors.clearAll(form);
			if (submitBtn.disabled) return;

			// The input's minlength attribute (rendered from the server limit) is the single source.
			const minLength = newInput.minLength > 0 ? newInput.minLength : 8;
			if (newInput.value.length < minLength) {
				window.JuFieldErrors.show(form, [{ id: 'new-password', message: 'The password must be at least ' + minLength + ' characters long.' }]);
				return;
			}
			if (newInput.value !== confirmInput.value) {
				window.JuFieldErrors.show(form, [{ id: 'confirm-password', message: 'The passwords do not match.' }]);
				return;
			}

			submitBtn.disabled = true;
			submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1" role="status" aria-hidden="true"></span> Saving…';

			try {
				const resp = await fetch('/me/complete-required-change', withCsrf({
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ new_password: newInput.value })
				}));
				if (!resp.ok) {
					let detail = 'Password change failed';
					try {
						detail = JuApiError.fromBody(await resp.json(), detail);
					} catch (parseErr) {
						// Keep the generic message
					}
					throw new Error(detail);
				}
				// The server revoked all sessions; sign in again with the new password.
				// The login page validates `next` before it follows it.
				const next = new URLSearchParams(window.location.search).get('next');
				window.location.href = '/ui/login' + (next ? '?next=' + encodeURIComponent(next) : '');
			} catch (err) {
				showError(errBox, err.message);
				submitBtn.disabled = false;
				submitBtn.innerHTML = originalBtnHtml;
			}
		});
		submitBtn.disabled = false;
	}

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', init);
	} else {
		init();
	}
})();
