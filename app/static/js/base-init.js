//
// app/static/js/base-init.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Page-wide behaviour that used to be inline in base.html: the onboarding pulse on the
// Targets nav item.

'use strict';

// Onboarding: pulse the Targets nav item while no targets exist.
(function () {
	const navTargets = document.getElementById('nav-targets');
	if (!navTargets || navTargets.classList.contains('active')) return;

	// Use apiFetch for centralized auth/error handling
	if (typeof window.apiFetch === 'function') {
		window.apiFetch('/targets')
			.then(r => r.ok ? r.json() : null)
			.then(data => {
				if (data && Array.isArray(data) && data.length === 0) {
					navTargets.classList.add('nav-link-pulse');
				}
			})
			.catch(() => { });
	}
})();
