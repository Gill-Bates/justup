//
// app/static/js/settings.main.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/**
 * settings.main.js - Main entry point for settings page
 * 
 * This module initializes all sub-modules and sets up the page.
 */

import { initSignal, toggleSignalPanel, loadSignalStatus } from './settings.signal.js';
import { initStorage } from './settings.storage.js';
import { initTagInputs } from './utils/tag-input.js';
import { initPublicEgress } from './settings.public-egress.js';


function initTooltips() {
    if (!window.bootstrap || !bootstrap.Tooltip) return;
    document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
        bootstrap.Tooltip.getOrCreateInstance(el);
    });
}

document.addEventListener('DOMContentLoaded', () => {
    initTooltips();

    // Re-init modules after HTMX fragments load (tabs are lazy-loaded)
    document.body.addEventListener('htmx:afterSettle', (event) => {
        initTooltips();
        if (event.target?.id === 'signal-pane') initSignal();
        initStorage();
        initTagInputs();
        initPublicEgress();
    });
    
    // Initialize all modules (for non-HTMX loaded content)
    initStorage();
    initTagInputs();
    initPublicEgress();
    
    // Note: Settings and storage stats are loaded via HTMX fragments,
    // not via direct API calls (which would require auth)
    
    // Expose functions needed by inline handlers to global scope
    // (these are also exported by their respective modules)
    window.toggleSignalPanel = toggleSignalPanel;
    window.loadSignalStatus = loadSignalStatus;
});
