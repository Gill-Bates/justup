//
// app/static/js/settings.storage.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/**
 * settings.storage.js - Storage, Backup/Restore, and Purge operations
 * 
 * Handles:
 * - Storage statistics display
 * - Backup creation and download
 * - Backup restoration
 * - TSDB purge
 * - Alerts purge
 * - Auth toggle
 * - Settings form submission
 */

import { downloadBlob } from './utils/blob-download.js';
import {
    DOM,
    withSpinner,
    getErrorMessage,
    notify,
    formatBytes,
    formatNumber,
    hideModal,
    showError
} from './settings.core.js';

import { toggleSignalPanel } from './settings.signal.js';

// Use global apiFetch for authenticated API calls
const apiFetch = window.apiFetch;

// ─────────────────────────────────────────────────────────────────────────────
// API Endpoints
// ─────────────────────────────────────────────────────────────────────────────

const SETTINGS_API = {
    storage: '/settings/storage',
    backup: '/settings/backup',
    backupStatus: '/settings/backup/status',
    backupSettings: '/settings/backup/settings',
    backupScheduled: '/settings/backup/scheduled',
    restore: '/settings/restore',
    tsdbPurge: '/settings/tsdb/purge',
    alertsPurge: '/settings/alerts/purge',
    authToggle: '/settings/auth/toggle',
    password: '/me/password',
    settings: '/settings'
};

// ─────────────────────────────────────────────────────────────────────────────
// State
// ─────────────────────────────────────────────────────────────────────────────

let pendingRestoreFile = null;
let pendingScheduledFilename = null;
let pendingDeleteFilename = null;
let lastScheduledStatus = null;
let backupBusy = false;

/**
 * Global busy flag for destructive operations (Restore, Purge)
 * Prevents concurrent destructive operations that could corrupt data
 */
let destructiveOpBusy = false;

/**
 * Check if a destructive operation is in progress
 * @returns {boolean}
 */
function isDestructiveOpBusy() {
    return destructiveOpBusy;
}

/**
 * Set the destructive operation busy state
 * @param {boolean} busy
 */
function setDestructiveOpBusy(busy) {
    destructiveOpBusy = busy;
}

// ─────────────────────────────────────────────────────────────────────────────
// Helper Functions
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Show a Bootstrap modal safely
 * Named explicitly to avoid shadowing any core imports
 * @param {HTMLElement} el - Modal element
 * @returns {Modal|null} Modal instance
 */
function showBootstrapModal(el, relatedTarget = null) {
    if (!el || !window.bootstrap || !bootstrap.Modal) return null;
    const instance = bootstrap.Modal.getOrCreateInstance(el);
    instance.show(relatedTarget);
    return instance;
}

function formatRangeValue(input) {
    const value = Number(input.value);
    if (input.dataset.unitPlural) {
        return value + ' ' + (value === 1 ? input.dataset.unitSingular : input.dataset.unitPlural);
    }
    return value + ' min';
}

function updateRangeActiveTick(input) {
    const wrapper = input?.closest('.range-wrapper');
    if (!wrapper) return;

    const min = Number(input.min);
    const step = Number(input.step) || 1;
    const activeIndex = Math.round((Number(input.value) - min) / step);
    wrapper.dataset.activeIndex = String(Math.max(0, activeIndex));
}

/**
 * Update SMTP status badge based on configuration
 */
// Mirrors the server-rendered #smtp-status-badge in settings/smtp.html.
function updateSmtpStatusBadge(data) {
    const badge = DOM.smtpStatusBadge();
    if (!badge) return;

    const enabled = data.smtp_enabled === true;
    const configured = data.smtp_host && data.smtp_from;

    // The helper escapes its label; the markup is static and holds no user data.
    if (!enabled) badge.innerHTML = JuStatusDot.html('neutral', 'Disabled');
    else if (configured) badge.innerHTML = JuStatusDot.html('success', 'Configured');
    else badge.innerHTML = JuStatusDot.html('warning', 'Not Configured');
}

function setSmtpFieldsetEnabled(enabled) {
    const fieldset = document.getElementById('smtp-fieldset');
    if (!fieldset) return;
    fieldset.disabled = !enabled;
}

/**
 * Show the STARTTLS switch for the current port. The backend always uses implicit TLS on one
 * port (data-implicit-port, sent by the server), so the switch is locked "on" there; elsewhere it shows the choice still being saved
 * (data-wanted-value) or else the stored one (data-stored-value), which only a confirmed save changes.
 */
function syncSmtpTlsControl() {
    const toggle = document.getElementById('smtp_use_tls');
    if (!toggle) return;
    const implicitPort = Number.parseInt(toggle.dataset.implicitPort, 10);
    const implicit = Number.parseInt(document.getElementById('smtp_port')?.value, 10) === implicitPort;
    const shown = (toggle.dataset.wantedValue ?? toggle.dataset.storedValue) !== 'false';
    toggle.disabled = implicit;
    toggle.checked = implicit || shown;

    const label = document.getElementById('smtp_use_tls_label');
    if (label) label.textContent = (implicit ? label.dataset.labelImplicit : label.dataset.labelStarttls) || '';
}

let smtpTlsChoiceSeq = 0;

/**
 * Save the STARTTLS choice. saveSetting() orders saves of one key, so the server ends on the last
 * choice; only the newest save settles the switch, and a failed one returns it to the stored state.
 */
async function saveSmtpTlsChoice(toggle) {
    const wanted = toggle.checked;
    const seq = ++smtpTlsChoiceSeq;
    toggle.dataset.wantedValue = String(wanted);
    const saved = await saveSetting('smtp_use_tls', wanted);
    if (saved) toggle.dataset.storedValue = String(wanted);
    if (seq !== smtpTlsChoiceSeq) return;
    delete toggle.dataset.wantedValue;
    syncSmtpTlsControl();
}

function updateSmtpUiFromDom() {
    const enabled = DOM.smtpEnabled()?.checked === true;
    const host = (DOM.smtpHost()?.value || '').trim();
    const from = (DOM.smtpFrom()?.value || '').trim();
    setSmtpFieldsetEnabled(enabled);
    syncSmtpTlsControl();
    updateSmtpStatusBadge({ smtp_enabled: enabled, smtp_host: host, smtp_from: from });
}

// ─────────────────────────────────────────────────────────────────────────────
// Storage Statistics
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Load and display storage statistics
 */
export async function loadStorageStats() {
    const container = DOM.storageStats();
    if (!container) return;

    container.innerHTML = `
        <div class="col-12 py-3">
            <div class="spinner-border spinner-border-sm text-body-secondary" role="status"></div>
        </div>
    `;

    try {
        const resp = await apiFetch(SETTINGS_API.storage);
        if (resp.ok) {
            const data = await resp.json();
            // Safe: all interpolated values are numeric (formatBytes/formatNumber)
            container.innerHTML = `
                <div class="col-12 col-md-4">
                    <div class="border rounded p-3 h-100 d-flex flex-column justify-content-center">
                        <div class="text-body-secondary small">SQL Database</div>
                        <div class="fs-5 fw-bold text-info-emphasis">${formatBytes(data.sql_size_bytes)}</div>
                    </div>
                </div>
                <div class="col-12 col-md-4">
                    <div class="border rounded p-3 h-100 d-flex flex-column justify-content-center">
                        <div class="text-body-secondary small">TSDB Storage</div>
                        <div class="fs-5 fw-bold text-info-emphasis">${formatBytes(data.tsdb_size_bytes)}</div>
                        ${data.tsdb_saved_bytes > 0 ? `<div class="small text-body-secondary">${formatBytes(data.tsdb_saved_bytes)} saved by compression</div>` : ''}
                    </div>
                </div>
                <div class="col-12 col-md-4">
                    <div class="border rounded p-3 h-100 d-flex flex-column justify-content-center">
                        <div class="text-body-secondary small">Data Points</div>
                        <div class="fs-5 fw-bold text-info-emphasis">${formatNumber(data.total_points)}</div>
                    </div>
                </div>
            `;
        } else {
            container.innerHTML = '<div class="col-12 text-danger">Failed to load storage stats</div>';
        }
    } catch (e) {
        console.warn('Failed to load storage stats:', e);
        container.innerHTML = '<div class="col-12 text-danger">Error loading stats</div>';
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Backup
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Update last backup display
 * @param {string} isoTimestamp 
 */
function updateLastBackupDisplay(isoTimestamp) {
    if (!isoTimestamp) return;

    const date = new Date(isoTimestamp);
    const formatted = date.toLocaleString(undefined, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    });

    const timeEl = DOM.lastBackupTime();
    const infoEl = DOM.lastBackupInfo();

    if (timeEl) timeEl.textContent = formatted;
    if (infoEl) infoEl.classList.remove('d-none');
}

/** Refresh tick, visible value (#<name>_value) and aria-valuetext of a range input. */
function renderRangeValue(input) {
    updateRangeActiveTick(input);
    const text = formatRangeValue(input);
    const display = document.getElementById(input.name + '_value');
    if (display) display.textContent = text;
    input.setAttribute('aria-valuetext', text);
}

/** Update only the last-backup time; loadSettings() would overwrite running saves and edits. */
async function refreshLastBackup() {
    try {
        const resp = await apiFetch(SETTINGS_API.settings);
        if (!resp.ok) return;
        const data = await resp.json();
        updateLastBackupDisplay(data.last_backup_at);
    } catch (e) {
        console.warn('Failed to refresh last backup time:', e);
    }
}

/**
 * Create and download a backup
 */
export async function createBackup() {
    if (backupBusy) return;
    const btn = DOM.backupBtn();
    const passwordInput = document.getElementById('backup-password');
    const confirmation = document.getElementById('backup-password-confirm');
    const form = document.getElementById('backup-create-form');
    const error = document.getElementById('backup-create-error');
    const password = passwordInput?.value || '';
    showError(error, null);
    if (!form?.reportValidity()) return;
    if (password !== confirmation?.value) {
        showError(error, 'Backup passwords do not match.');
        confirmation?.setAttribute('aria-invalid', 'true');
        confirmation?.focus();
        return;
    }
    backupBusy = true;

    try {
        await withSpinner(btn, async () => {
            try {
                const scope = DOM.backupScope()?.value || 'settings';
                const body = new FormData();
                body.append('backup_password', password);
                const resp = await apiFetch(`${SETTINGS_API.backup}?scope=${encodeURIComponent(scope)}`, { method: 'POST', body });

                if (resp.ok) {
                    const disposition = resp.headers.get('Content-Disposition');
                    let filename = 'backup.jupbackup';
                    if (disposition) {
                        const match = disposition.match(/filename="?([^";]+)"?/);
                        if (match) filename = match[1].trim();
                    }

                    const blob = await resp.blob();
                    downloadBlob(blob, filename);
                    if (passwordInput?.value === password) passwordInput.value = '';
                    if (confirmation?.value === password) confirmation.value = '';

                    await refreshLastBackup();
                } else {
                    showError(error, await getErrorMessage(resp));
                }
            } catch (e) {
                console.warn('Create backup error:', e);
                showError(error, 'Backup download failed. Please try again.');
            }
        });
    } finally {
        backupBusy = false;
    }
}

/**
 * Handle file selection for restore
 * @param {HTMLInputElement} input 
 */
export function restoreBackup(input) {
    const file = input.files[0];
    if (!file) return;

    pendingRestoreFile = file;

    const filenameEl = DOM.restoreFilename();
    if (filenameEl) filenameEl.textContent = file.name;

    const restoreModal = DOM.restoreModal();
    showBootstrapModal(restoreModal, document.getElementById('restore-btn'));

    // Clear input so same file can be selected again
    input.value = '';
}

/**
 * Wire the backup tab buttons (no inline handlers: initStorage() re-runs on every HTMX settle).
 */
function initBackupControls() {
    const bind = (id, type, handler) => {
        const el = document.getElementById(id);
        const key = `${type}Bound`;
        if (!el || el.dataset[key] === '1') return;
        el.dataset[key] = '1';
        el.addEventListener(type, handler);
    };
    bind('backup-create-form', 'submit', (event) => {
        event.preventDefault();
        return createBackup();
    });
    const clearPasswordError = () => {
        document.getElementById('backup-password-confirm')?.removeAttribute('aria-invalid');
        showError(document.getElementById('backup-create-error'), null);
    };
    bind('backup-password', 'input', clearPasswordError);
    bind('backup-password-confirm', 'input', clearPasswordError);
    const backupFields = document.getElementById('backup-create-fields');
    if (backupFields) backupFields.disabled = false;
    bind('restore-btn', 'click', () => document.getElementById('restore-file')?.click());
    bind('restore-file', 'change', (e) => restoreBackup(e.currentTarget));
    bind('backup-scheduled-enabled', 'change', (e) => {
        updateScheduledBackupSetting({ scheduled_enabled: e.currentTarget.checked });
    });
    bind('backup-scheduled-scope', 'change', (e) => {
        updateScheduledBackupSetting({ scheduled_scope: e.currentTarget.value });
    });
    bind('backup-retention-days', 'change', (e) => {
        updateScheduledBackupSetting({ retention_days: Number.parseInt(e.currentTarget.value, 10) });
    });
    loadScheduledBackupStatus();
}

function renderScheduledBackupStatus(data) {
    if (!data) return;
    lastScheduledStatus = data;
    const enabledEl = document.getElementById('backup-scheduled-enabled');
    const scopeEl = document.getElementById('backup-scheduled-scope');
    const retentionEl = document.getElementById('backup-retention-days');
    const warningEl = document.getElementById('backup-disk-warning');
    const lastEl = document.getElementById('scheduled-last-backup-time');
    const countEl = document.getElementById('scheduled-backup-count');
    const sizeEl = document.getElementById('scheduled-backup-size');
    const emptyEl = document.getElementById('scheduled-backups-empty');
    const tableWrap = document.getElementById('scheduled-backups-table-wrap');
    const tbody = document.getElementById('scheduled-backups-tbody');

    if (enabledEl) enabledEl.checked = Boolean(data.scheduled_enabled);
    if (scopeEl && data.scheduled_scope) scopeEl.value = data.scheduled_scope;
    if (retentionEl && data.retention_days) retentionEl.value = String(data.retention_days);
    if (warningEl) warningEl.classList.toggle('d-none', !data.disk_warning);
    if (lastEl) {
        const last = data.last_scheduled_backup_at;
        lastEl.textContent = last ? new Date(last).toLocaleString() : 'Never';
    }
    if (countEl) countEl.textContent = String(data.backup_count ?? 0);
    if (sizeEl) sizeEl.textContent = formatBytes(data.backup_size_bytes ?? 0);

    const backups = Array.isArray(data.backups) ? data.backups : [];
    if (emptyEl) emptyEl.classList.toggle('d-none', backups.length > 0);
    if (tableWrap) tableWrap.classList.toggle('d-none', backups.length === 0);
    if (!tbody) return;

    tbody.replaceChildren();
    for (const item of backups) {
        const tr = document.createElement('tr');

        const dateTd = document.createElement('td');
        dateTd.className = 'small';
        dateTd.textContent = item.created_at ? new Date(item.created_at).toLocaleString() : item.filename;
        tr.appendChild(dateTd);

        const contentTd = document.createElement('td');
        contentTd.className = 'small';
        contentTd.textContent = item.content === 'settings_metrics_7d' ? 'Settings + 7 days metrics' : 'Settings only';
        tr.appendChild(contentTd);

        const sizeTd = document.createElement('td');
        sizeTd.className = 'small text-nowrap';
        sizeTd.textContent = formatBytes(item.size_bytes ?? 0);
        tr.appendChild(sizeTd);

        const actionsTd = document.createElement('td');
        actionsTd.className = 'text-end text-nowrap';

        const restoreBtn = document.createElement('button');
        restoreBtn.type = 'button';
        restoreBtn.className = 'btn btn-outline-danger btn-sm me-1';
        restoreBtn.setAttribute('aria-label', `Restore backup ${item.filename}`);
        restoreBtn.innerHTML = '<span class="material-icons" aria-hidden="true">restore</span>';
        restoreBtn.addEventListener('click', () => openScheduledRestoreModal(item.filename, restoreBtn));
        actionsTd.appendChild(restoreBtn);

        const deleteBtn = document.createElement('button');
        deleteBtn.type = 'button';
        deleteBtn.className = 'btn btn-outline-secondary btn-sm';
        deleteBtn.setAttribute('aria-label', `Delete backup ${item.filename}`);
        deleteBtn.innerHTML = '<span class="material-icons" aria-hidden="true">delete</span>';
        deleteBtn.addEventListener('click', () => openScheduledDeleteModal(item.filename, deleteBtn));
        actionsTd.appendChild(deleteBtn);

        tr.appendChild(actionsTd);
        tbody.appendChild(tr);
    }
}

async function loadScheduledBackupStatus() {
    if (!document.getElementById('backup-scheduled-enabled')) return;
    try {
        const resp = await apiFetch(SETTINGS_API.backupStatus);
        if (!resp.ok) return;
        const data = await resp.json();
        renderScheduledBackupStatus(data);
    } catch (e) {
        console.warn('Failed to load scheduled backup status:', e);
    }
}

async function updateScheduledBackupSetting(payload) {
    try {
        const resp = await apiFetch(SETTINGS_API.backupSettings, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            notify('error', err.detail || 'Failed to update backup settings');
            await revertScheduledControls();
            return;
        }
        const data = await resp.json();
        renderScheduledBackupStatus(data);
        if (data.deleted_backups > 0) {
            notify('info', `Removed ${data.deleted_backups} expired backup(s).`);
        }
    } catch (e) {
        console.warn('Failed to update scheduled backup settings:', e);
        notify('error', 'Failed to update backup settings');
        await revertScheduledControls();
    }
}

/** Undo the unsaved control state at once, then ask the server what it really stored. */
async function revertScheduledControls() {
    renderScheduledBackupStatus(lastScheduledStatus);
    await loadScheduledBackupStatus();
}

function openScheduledRestoreModal(filename, triggerEl) {
    pendingScheduledFilename = filename;
    const filenameEl = document.getElementById('restore-scheduled-filename');
    const modal = document.getElementById('restoreScheduledModal');
    if (filenameEl) filenameEl.textContent = filename;
    if (modal) showBootstrapModal(modal, triggerEl);
}

function openScheduledDeleteModal(filename, triggerEl) {
    pendingDeleteFilename = filename;
    const filenameEl = document.getElementById('delete-scheduled-filename');
    const modal = document.getElementById('deleteScheduledBackupModal');
    if (filenameEl) filenameEl.textContent = filename;
    if (modal) showBootstrapModal(modal, triggerEl);
}

async function executeScheduledRestore() {
    if (!pendingScheduledFilename || isDestructiveOpBusy()) return;
    const modal = document.getElementById('restoreScheduledModal');
    const passwordInput = document.getElementById('restore-scheduled-password');
    const errorDiv = document.getElementById('restore-scheduled-error');
    const confirmBtn = document.getElementById('confirm-restore-scheduled-btn');
    const password = passwordInput?.value;
    if (!password) {
        showError(errorDiv, 'Please enter your current administrator password.');
        passwordInput?.focus();
        return;
    }
    setDestructiveOpBusy(true);
    try {
        await withSpinner(confirmBtn, async () => {
            showError(errorDiv, null);
            const formData = new FormData();
            formData.append('password', password);
            const resp = await apiFetch(
                `${SETTINGS_API.backupScheduled}/${encodeURIComponent(pendingScheduledFilename)}/restore`,
                { method: 'POST', body: formData },
            );
            if (!resp.ok) {
                const err = await resp.json().catch(() => ({}));
                showError(errorDiv, err.detail || 'Restore failed');
                return;
            }
            const data = await resp.json();
            hideModal(modal);
            if (passwordInput) passwordInput.value = '';
            notify('success', data.message || 'Backup restored successfully! Reloading...');
            setTimeout(() => {
                window.location.href = '/ui/dashboard';
            }, 3000);
        }, 'Restoring...');
    } catch (e) {
        console.warn('Scheduled restore error:', e);
        showError(errorDiv, e.message || 'Restore failed');
    } finally {
        setDestructiveOpBusy(false);
    }
}

async function executeScheduledDelete() {
    if (!pendingDeleteFilename || isDestructiveOpBusy()) return;
    const modal = document.getElementById('deleteScheduledBackupModal');
    const errorDiv = document.getElementById('delete-scheduled-error');
    const confirmBtn = document.getElementById('confirm-delete-scheduled-btn');
    setDestructiveOpBusy(true);
    try {
        await withSpinner(confirmBtn, async () => {
            showError(errorDiv, null);
            const resp = await apiFetch(
                `${SETTINGS_API.backupScheduled}/${encodeURIComponent(pendingDeleteFilename)}`,
                { method: 'DELETE' },
            );
            if (!resp.ok) {
                const err = await resp.json().catch(() => ({}));
                showError(errorDiv, err.detail || 'Delete failed');
                if (resp.status === 404) await loadScheduledBackupStatus();
                return;
            }
            // Re-render first: the focus return then sees that the invoking row is gone.
            await loadScheduledBackupStatus();
            hideModal(modal);
            notify('success', 'Scheduled backup deleted.');
        }, 'Deleting...');
    } catch (e) {
        console.warn('Delete scheduled backup error:', e);
        showError(errorDiv, e.message || 'Delete failed');
    } finally {
        setDestructiveOpBusy(false);
    }
}

/**
 * Execute the restore from pending file
 */
export async function executeRestore() {
    if (!pendingRestoreFile) return;

    // Prevent concurrent destructive operations
    if (isDestructiveOpBusy()) {
        notify('warning', 'Another operation is in progress. Please wait.');
        return;
    }

    const restoreModal = DOM.restoreModal();
    const confirmBtn = DOM.confirmRestoreBtn();
    const passwordInput = document.getElementById('restore-password');
    const backupPasswordInput = document.getElementById('restore-backup-password');
    const errorDiv = document.getElementById('restore-error');

    const password = passwordInput?.value;
    const backupPassword = backupPasswordInput?.value;
    if (!backupPassword) {
        showError(errorDiv, 'Please enter the backup password.');
        backupPasswordInput?.focus();
        return;
    }
    if (!password) {
        if (errorDiv) {
            errorDiv.textContent = 'Please enter your password';
            errorDiv.classList.remove('d-none');
        }
        return;
    }

    if (errorDiv) errorDiv.classList.add('d-none');

    setDestructiveOpBusy(true);
    await withSpinner(confirmBtn, async () => {
        try {
            const formData = new FormData();
            formData.append('file', pendingRestoreFile);
            formData.append('password', password);
            formData.append('backup_password', backupPassword);

            const resp = await apiFetch(SETTINGS_API.restore, {
                method: 'POST',
                body: formData
            });

            if (resp.ok) {
                const data = await resp.json();
                hideModal(restoreModal);
                if (passwordInput) passwordInput.value = '';
                if (backupPasswordInput) backupPasswordInput.value = '';
                notify('success', data.message || 'Backup restored successfully! Reloading...');
                // Reload to reflect restored settings, targets, and state
                setTimeout(() => location.reload(), 1500);
            } else {
                const error = await getErrorMessage(resp);
                if (errorDiv) {
                    errorDiv.textContent = error;
                    errorDiv.classList.remove('d-none');
                } else {
                    hideModal(restoreModal);
                    notify('error', error);
                }
            }
        } catch (e) {
            console.warn('Restore backup error:', e);
            if (errorDiv) {
                errorDiv.textContent = 'Network error: ' + e.message;
                errorDiv.classList.remove('d-none');
            } else {
                hideModal(restoreModal);
                notify('error', 'Network error: ' + e.message);
            }
        } finally {
            setDestructiveOpBusy(false);
        }
    }, 'Restoring...');
}

// ─────────────────────────────────────────────────────────────────────────────
// Purge Operations
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Bind a password-confirmed destructive form (purge dialogs).
 * `boundKey` guards against double binding: initStorage() re-runs on every HTMX settle.
 * @param {{form: string, boundKey: string, button: Element, password: Element, error: Element, modal: Element,
 *   url: string, onSuccess: (resp: Response) => Promise<void>|void}} cfg
 */
function bindPasswordPurge(cfg) {
    const form = document.getElementById(cfg.form);
    const { button, password: passwordInput, error: errorDiv, modal } = cfg;
    if (!form || !button || form.dataset[cfg.boundKey] === '1') return;
    form.dataset[cfg.boundKey] = '1';
    button.disabled = false;

    form.addEventListener('submit', async (e) => {
        e.preventDefault();

        // Prevent concurrent destructive operations
        if (isDestructiveOpBusy()) {
            showError(errorDiv, 'Another operation is in progress. Please wait.');
            return;
        }

        const password = passwordInput?.value;
        if (!password) {
            showError(errorDiv, 'Please enter your password.');
            return;
        }

        showError(errorDiv, null);

        setDestructiveOpBusy(true);
        await withSpinner(button, async () => {
            try {
                const resp = await apiFetch(cfg.url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ password })
                });

                if (resp.ok) {
                    await cfg.onSuccess(resp);
                } else {
                    showError(errorDiv, await getErrorMessage(resp));
                }
            } catch (err) {
                console.warn('Purge error:', err);
                showError(errorDiv, 'Network error.');
            } finally {
                setDestructiveOpBusy(false);
            }
        }, 'Deleting...');
    });

    // Clear modal state when hidden
    if (modal) {
        modal.addEventListener('hidden.bs.modal', () => {
            if (passwordInput) passwordInput.value = '';
            showError(errorDiv, null);
        });
    }
}

/**
 * Initialize purge metrics handler
 */
function initPurgeMetrics() {
    const modal = DOM.purgeModal();
    bindPasswordPurge({
        form: 'purge-form',
        boundKey: 'purgeBound',
        button: DOM.confirmPurgeBtn(),
        password: DOM.purgePassword(),
        error: DOM.purgeError(),
        modal,
        url: SETTINGS_API.tsdbPurge,
        onSuccess: () => {
            hideModal(modal);
            notify('success', 'TSDB data deleted successfully.');
            loadStorageStats();
        },
    });
}

/**
 * Initialize purge alerts handler
 */
function initPurgeAlerts() {
    const modal = DOM.purgeAlertsModal();
    bindPasswordPurge({
        form: 'purge-alerts-form',
        boundKey: 'purgeAlertsBound',
        button: DOM.confirmPurgeAlertsBtn(),
        password: DOM.purgeAlertsPassword(),
        error: DOM.purgeAlertsError(),
        modal,
        url: SETTINGS_API.alertsPurge,
        onSuccess: async (resp) => {
            const data = await resp.json().catch(() => null);
            hideModal(modal);
            const n = Number.isFinite(data?.deleted) ? data.deleted : null;
            notify('success', n === null ? 'Alerts deleted successfully.' : `${n} alerts deleted successfully.`);
        },
    });
}

// ─────────────────────────────────────────────────────────────────────────────
// Auth Toggle
// ─────────────────────────────────────────────────────────────────────────────

/** Reflect the stored state in the switch and show the warning only while authentication is off. */
function syncAuthRequired(required) {
    const checkbox = DOM.authRequired();
    if (checkbox) checkbox.checked = required;
    const warning = document.querySelector('#auth_required_hint [data-auth-warning]');
    if (warning) warning.hidden = required;
}

/**
 * Initialize auth toggle handler
 */
function initAuthToggle() {
    const checkbox = DOM.authRequired();
    const modal = DOM.authToggleModal();
    const passwordInput = DOM.authTogglePassword();
    const errorDiv = DOM.authToggleError();
    const messageEl = DOM.authToggleMessage();
    const confirmBtn = DOM.confirmAuthToggleBtn();

    if (!checkbox || !modal || checkbox.dataset.authToggleBound === '1') return;
    checkbox.dataset.authToggleBound = '1';

    checkbox.addEventListener('change', (e) => {
        e.preventDefault();
        // Unchecking the switch turns authentication off
        const pendingAuthDisabled = !checkbox.checked;
        modal.dataset.pendingDisabled = pendingAuthDisabled ? '1' : '0';

        if (pendingAuthDisabled) {
            messageEl.textContent = 'Are you sure you want to turn OFF Require Authentication? All pages will be publicly accessible!';
        } else {
            messageEl.textContent = 'Are you sure you want to turn ON Require Authentication?';
        }

        // Revert checkbox until user confirms in modal (prevents premature state change)
        checkbox.checked = pendingAuthDisabled;

        showBootstrapModal(modal, checkbox);
    });

    const form = document.getElementById('auth-toggle-form');
    if (form && form.dataset.authToggleBound !== '1') {
        form.dataset.authToggleBound = '1';
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const password = passwordInput?.value;
            if (!password) {
                showError(errorDiv, 'Please enter your password.');
                return;
            }

            showError(errorDiv, null);

            await withSpinner(confirmBtn, async () => {
                try {
                    const pendingAuthDisabled = modal.dataset.pendingDisabled === '1';
                    const resp = await apiFetch(SETTINGS_API.authToggle, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ password, disable: pendingAuthDisabled })
                    });

                    if (resp.ok) {
                        hideModal(modal);
                        syncAuthRequired(!pendingAuthDisabled);
                        notify('success', `Require Authentication turned ${pendingAuthDisabled ? 'off' : 'on'}.`);
                    } else {
                        const error = await getErrorMessage(resp);
                        showError(errorDiv, error);
                    }
                } catch (e) {
                    console.warn('Auth toggle error:', e);
                    showError(errorDiv, 'Network error.');
                }
            }, 'Saving...');
        });
        if (confirmBtn) confirmBtn.disabled = false;
    }

    // Clear modal state when hidden
    if (modal.dataset.authToggleHiddenBound !== '1') {
        modal.dataset.authToggleHiddenBound = '1';
        modal.addEventListener('hidden.bs.modal', () => {
            if (passwordInput) passwordInput.value = '';
            showError(errorDiv, null);
            delete modal.dataset.pendingDisabled;
        });
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Settings Loading
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Load settings from API
 */
export async function loadSettings() {
    try {
        const resp = await apiFetch(SETTINGS_API.settings);
        if (!resp.ok) {
            console.warn('Failed to load settings');
            return;
        }

        const data = await resp.json();

        const setChecked = (el, value) => { if (el) el.checked = value; };
        const setValue = (el, value) => { if (el) el.value = value; };

        // Signal
        setChecked(DOM.signalEnabled(), data.signal_enabled === true);

        // SMTP: a field missing from the response is left alone, never read as "off" or empty
        if (typeof data.smtp_enabled === 'boolean') setChecked(DOM.smtpEnabled(), data.smtp_enabled);
        if (typeof data.smtp_host === 'string') setValue(DOM.smtpHost(), data.smtp_host);
        if ('smtp_port' in data) setValue(DOM.smtpPort(), data.smtp_port || '');
        if (typeof data.smtp_from === 'string') setValue(DOM.smtpFrom(), data.smtp_from);
        if (typeof data.smtp_user === 'string') setValue(DOM.smtpUser(), data.smtp_user);
        // Never load the password; the server only reports whether one is stored
        const tlsToggle = document.getElementById('smtp_use_tls');
        if (tlsToggle && typeof data.smtp_use_tls === 'boolean') {
            tlsToggle.dataset.storedValue = String(data.smtp_use_tls);
        }
        if (typeof data.smtp_enabled === 'boolean') updateSmtpUiFromDom();

        // General
        setChecked(DOM.useUtcDashboard(), data.use_utc_dashboard === true);
        setChecked(DOM.useUtcEmail(), data.use_utc_email === true);
        setChecked(DOM.useUtcSignal(), data.use_utc_signal === true);
        setChecked(DOM.useUtcPdf(), data.use_utc_pdf === true);
        setChecked(DOM.geoipAutoUpdate(), Boolean(data.geoip_auto_update ?? true));
        setChecked(DOM.pdfExportEnabled(), data.pdf_export_enabled !== false);
        setValue(DOM.pdfPageSize(), data.pdf_page_size || 'a4');
        if (typeof data.public_hostname === 'string') showPublicHostname(data.public_hostname);
        if (typeof data.auth_disabled === 'boolean') syncAuthRequired(!data.auth_disabled);


        // Session lifetime slider
        const sessionEl = document.getElementById('session_max_days');
        if (sessionEl) {
            setValue(sessionEl, data.session_max_days || 1);
            renderRangeValue(sessionEl);
        }

        // Toggle Signal panel based on enabled state
        toggleSignalPanel();

        if (data.last_backup_at) {
            updateLastBackupDisplay(data.last_backup_at);
        }
    } catch (e) {
        console.warn('Failed to load settings:', e);
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Settings Auto-Save
// ─────────────────────────────────────────────────────────────────────────────


/**
 * Switch a write-only secret field (macro `secret_field`) between "stored" and "empty".
 * The mask is a fixed placeholder, so it never reflects the secret or its length.
 * @param {HTMLElement|null} wrapper - The `[data-secret-field]` container
 * @param {boolean} isSet - Whether a secret is stored on the server
 */
function setSecretState(wrapper, isSet) {
    if (!wrapper) return;
    const input = wrapper.querySelector('input');
    if (input) {
        input.value = '';
        input.placeholder = isSet ? '\u2022'.repeat(8) : '';
    }
    const help = wrapper.querySelector('[data-secret-help]');
    if (help) help.textContent = isSet ? wrapper.dataset.helpSet : wrapper.dataset.helpUnset;
    const clearButton = wrapper.querySelector('[data-secret-clear]');
    if (clearButton) clearButton.hidden = !isSet;
}

// Saves of one key run strictly in call order, so out-of-order responses cannot leave an older
// value stored. All unsettled saves are published for callers that must not read stale server state.
const saveChains = new Map();
const unsettledSaves = new Set();

/**
 * Save a single setting to the API
 * @param {string} key - Setting key
 * @param {any} value - Setting value
 * @returns {Promise<boolean>} Whether the server accepted the value (never rejects)
 */
function saveSetting(key, value) {
    const pending = (saveChains.get(key) ?? Promise.resolve()).then(() => sendSetting(key, value));
    saveChains.set(key, pending);
    unsettledSaves.add(pending);
    window.justUpSettingsSavePending = Promise.all(unsettledSaves);
    pending.then(() => {
        if (saveChains.get(key) === pending) saveChains.delete(key);
        unsettledSaves.delete(pending);
        window.justUpSettingsSavePending = unsettledSaves.size ? Promise.all(unsettledSaves) : null;
    });
    return pending;
}

async function sendSetting(key, value) {
    try {
        const resp = await apiFetch(SETTINGS_API.settings, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ [key]: value })
        });

        if (resp.ok) {
            if (key === 'public_hostname') {
                const saved = await resp.json().catch(() => null);
                if (saved && typeof saved.public_hostname === 'string') showPublicHostname(saved.public_hostname, value);
                notify('success', 'Public hostname updated');
                return true;
            }
            notify('success', 'Settings saved');

            // Keep SMTP UI in sync without a full reload
            if (key === 'smtp_enabled' || key === 'smtp_host' || key === 'smtp_from') {
                updateSmtpUiFromDom();
            }
            return true;
        } else {
            const error = new Error('Failed to save setting');
            // A 422 carries a user-facing validation message (e.g. an invalid public hostname)
            if (resp.status === 422) {
                const payload = await resp.json().catch(() => null);
                if (typeof payload?.detail === 'string') error.userMessage = payload.detail;
            }
            throw error;
        }
    } catch (e) {
        console.error('Setting save error:', e);
        notify('error', e.userMessage || 'Failed to save setting');
        // DC-FORM-12: the toast announces, the field error persists until the field is edited.
        if (e.userMessage) showFieldError(document.querySelector(`#settings-form [name="${CSS.escape(key)}"]`), e.userMessage);
        return false;
    }
}

/**
 * Show the stored public hostname (as normalised by the server).
 * `sent` is the value the confirmed request carried: a slower reply must not overwrite what the admin
 * typed since, so the field is only rewritten while it still shows that value.
 */
function showPublicHostname(value, sent) {
    const input = DOM.publicHostname();
    if (input) {
        if (sent === undefined || input.value.trim() === String(sent).trim()) input.value = value;
        input.defaultValue = value;  // blur auto-save compares against it
    }
}

/** Best guess at the public hostname: the address this page is loaded from, IPv6 brackets stripped. */
function detectPublicHostname() {
    return String(window.location.hostname || '').replace(/^\[|\]$/g, '');
}

async function applyDetectedPublicHostname() {
    const input = DOM.publicHostname();
    if (!input) return;
    const detected = detectPublicHostname();
    if (!detected) {
        notify('warning', 'Could not detect a hostname from the current address');
        return;
    }
    if (input.value.trim() === detected) return;
    input.value = detected;
    const saved = await saveSetting('public_hostname', detected);
    // Links are always https://<hostname> on the default port, whatever address this page was opened on.
    if (saved && (window.location.protocol !== 'https:' || window.location.port !== '')) {
        notify('warning', 'Notification links use https://' + detected + ' without a port. This page is opened via '
            + window.location.origin + ', so check that the link works.');
    }
}

function formatDurationSeconds(value) {
    const seconds = Number.parseInt(value, 10);
    if (!Number.isFinite(seconds) || seconds < 0) return '';
    const units = [
        [86400, 'day'],
        [3600, 'hour'],
        [60, 'minute']
    ];
    for (const [unitSeconds, unitName] of units) {
        if (seconds >= unitSeconds && seconds % unitSeconds === 0) {
            const count = seconds / unitSeconds;
            return `${count} ${unitName}${count === 1 ? '' : 's'}`;
        }
    }
    return `${seconds} second${seconds === 1 ? '' : 's'}`;
}

function updateHumanizedDurations(form) {
    form.querySelectorAll('[data-humanized-output]').forEach((input) => {
        const output = document.getElementById(input.dataset.humanizedOutput);
        if (output) output.textContent = formatDurationSeconds(input.value);
    });
}

/**
 * Auto-save for the "Advanced" card (own form, same PATCH endpoint).
 */
function initAdvancedAutoSave() {
    document.querySelectorAll('form[data-settings-autosave]').forEach(bindAutoSaveForm);
}

function bindAutoSaveForm(form) {
    if (form.dataset.autoSaveBound === '1') return;
    form.dataset.autoSaveBound = '1';
    updateHumanizedDurations(form);
    form.addEventListener('submit', (e) => e.preventDefault());
    let apiKeySaveQueue = Promise.resolve(true);
    const queueApiKeySave = (value) => {
        const pendingSave = apiKeySaveQueue.then(() => saveSetting('ip_api_key', value));
        apiKeySaveQueue = pendingSave.catch(() => false);
        return pendingSave;
    };
    let clearingApiKey = false;
    form.addEventListener('input', (e) => {
        if (e.target.matches('[data-humanized-output]')) updateHumanizedDurations(form);
    });
    form.addEventListener('change', async (e) => {
        const t = e.target;
        if (!t.name) return;
        // auth_required is confirmed via modal (initAuthToggle) and saved there
        if (t.name === 'auth_required') return;
        if (t.type === 'hidden' && t.hasAttribute('data-tag-input-value')) {
            saveSetting(t.name, t.value);
        } else if (t.type === 'checkbox') {
            saveSetting(t.name, t.checked);
        } else if (t.type === 'range') {
            saveSetting(t.name, parseInt(t.value, 10));
        } else if (t.type === 'number') {
            if (t.value === '' || !t.checkValidity()) {
                reportInvalidField(t);
                return;
            }
            saveSetting(t.name, parseInt(t.value, 10));
        } else if (t.name === 'ip_api_key') {
            const keyInput = t;
            const submittedKey = keyInput.value.trim();
            keyInput.disabled = true;
            const saved = await queueApiKeySave(submittedKey);
            // Reset the field only after the server accepted the secret
            if (saved) setSecretState(keyInput.closest('[data-secret-field]'), submittedKey !== '');
            if (!clearingApiKey) keyInput.disabled = false;
        } else if (t.type === 'text') {
            if (!t.checkValidity()) {
                reportInvalidField(t);
                return;
            }
            saveSetting(t.name, t.value.trim());
        }
    });

    const clearKeyButton = form.querySelector('#clear-ip-api-key');
    if (clearKeyButton) {
        clearKeyButton.addEventListener('click', async () => {
            const keyInput = form.querySelector('#ip_api_key');
            clearingApiKey = true;
            clearKeyButton.disabled = true;
            if (keyInput) keyInput.disabled = true;
            const saved = await queueApiKeySave('');
            if (saved) {
                setSecretState(clearKeyButton.closest('[data-secret-field]'), false);
            } else {
                clearKeyButton.disabled = false;
            }
            clearingApiKey = false;
            if (keyInput) keyInput.disabled = false;
        });
    }
}

/** True for fields inside a form or flow that saves itself, so the delegated settings handlers must skip them. */
function isHandledElsewhere(target) {
    return Boolean(target.closest('form[data-settings-autosave], #backup-create-form, #backup-scheduled-card, #restore-form, #signal-setup-collapse, #signal-flow-link, #signal-flow-register'));
}

/** Surface the browser's validation message for an invalid field. */
function reportInvalidField(field) {
    showFieldError(field, field.validationMessage);
    field.reportValidity();
}
/** Keep a validation message below the field (JuFieldErrors) until the user edits it. */
function showFieldError(field, message) {
    if (field && field.id && message && window.JuFieldErrors) window.JuFieldErrors.set(field, message);
}

/**
 * Initialize auto-save for settings form fields using event delegation.
 * This handles dynamically loaded HTMX content without needing re-initialization.
 */
function initSettingsAutoSave() {
    const form = DOM.settingsForm();
    if (!form) return;
    initAdvancedAutoSave();

    // Prevent duplicate initialization (htmx:afterSettle fires on every tab switch)
    if (form.dataset.autoSaveBound === '1') return;
    form.dataset.autoSaveBound = '1';

    form.addEventListener('submit', (e) => e.preventDefault());

    // Track last values for blur-based inputs (to detect actual changes)
    const lastValues = new WeakMap();
    // A revert while a save is pending must be compared with the value in flight, not the confirmed one.
    const pendingValues = new WeakMap();
    const comparisonValue = (input) => pendingValues.get(input) ?? lastValues.get(input) ?? input.defaultValue;
    const saveInput = async (input, sent, value) => {
        pendingValues.set(input, sent);
        // Remember the value only after a confirmed save so a failure is retried on the next blur
        if (await saveSetting(input.name, value)) lastValues.set(input, sent);
        if (pendingValues.get(input) === sent) pendingValues.delete(input);
    };

    // Event delegation for 'change' events (checkboxes, selects, range inputs)
    form.addEventListener('change', (e) => {
        const target = e.target;
        if (!target.name) return;

        // Non-setting fields
        if (target.name === 'smtp_test_recipient') return;

        // Skip elements handled elsewhere
        if (isHandledElsewhere(target)) return;
        if (target.name === 'auth_required') return;  // Handled by initAuthToggle with modal
        if (target.name === 'signal_enabled') return;  // Handled by initEnableToggle's signalSaveQueue

        // Tag input: the component only fires 'change' for a valid, changed value
        if (target.type === 'hidden' && target.hasAttribute('data-tag-input-value')) {
            saveSetting(target.name, target.value);
            return;
        }

        // Checkboxes
        if (target.type === 'checkbox') {
            if (target.name === 'smtp_use_tls') {
                saveSmtpTlsChoice(target);
                return;
            }
            if (target.name === 'smtp_enabled') {
                setSmtpFieldsetEnabled(target.checked);
            }
            saveSetting(target.name, target.checked);
            return;
        }

        // Select elements
        if (target.tagName === 'SELECT') {
            saveSetting(target.name, target.value);
            return;
        }

        // Range inputs
        if (target.type === 'range') {
            const value = parseInt(target.value, 10);
            saveSetting(target.name, value);
            return;
        }
    });

    form.addEventListener('click', (e) => {
        if (e.target.closest?.('#public_hostname_detect')) applyDetectedPublicHostname();
    });
    // Explicit removal of a stored SMTP secret (ip-api key has its own queued handler)
    form.addEventListener('click', async (e) => {
        const button = e.target.closest?.('[data-secret-clear="smtp_password"]');
        if (!button) return;
        button.disabled = true;
        const saved = await saveSetting('smtp_password', '');
        button.disabled = false;
        if (saved) setSecretState(button.closest('[data-secret-field]'), false);
    });

    // Event delegation for 'input' events (range slider real-time feedback)
    form.addEventListener('input', (e) => {
        const target = e.target;
        if (target.name === 'smtp_port') syncSmtpTlsControl();
        if (target.type === 'range' && target.name) {
            renderRangeValue(target);
        }
    });

    // Event delegation for 'blur' events (number inputs, text inputs)
    form.addEventListener('blur', async (e) => {
        const target = e.target;
        if (!target.name) return;

        // Non-setting fields
        if (target.name === 'smtp_test_recipient') return;

        // Skip elements handled elsewhere
        if (isHandledElsewhere(target)) return;
        // SMTP password: allow setting when user provides a value
        if (target.type === 'password' || target.autocomplete?.includes('password')) {
            if (target.name === 'smtp_password') {
                // Whitespace is part of the secret; only an all-blank value is skipped
                const next = target.value || '';
                if (next.trim()) {
                    const saved = await saveSetting('smtp_password', next);
                    // Clear only after a successful save and if the user did not type meanwhile
                    if (saved && (target.value || '') === next) {
                        setSecretState(target.closest('[data-secret-field]'), true);
                    }
                }
            }
            return;
        }

        // Number inputs
        if (target.type === 'number') {
            if (target.value !== comparisonValue(target)) {
                // An empty or invalid entry must not be saved as the clamped minimum
                if (target.value === '' || !target.checkValidity()) {
                    reportInvalidField(target);
                    return;
                }
                // Clamp to valid range
                const parsedMin = parseInt(target.min, 10);
                const parsedMax = parseInt(target.max, 10);
                const min = Number.isNaN(parsedMin) ? 1 : parsedMin;
                const max = Number.isNaN(parsedMax) ? 60 : parsedMax;
                const parsedValue = parseInt(target.value, 10);
                let value = Number.isNaN(parsedValue) ? min : parsedValue;
                value = Math.max(min, Math.min(max, value));
                target.value = value;
                await saveInput(target, String(value), value);
            }
            return;
        }

        // Text inputs
        if (target.type === 'text' || target.type === 'tel' || target.type === 'email') {
            if (target.value !== comparisonValue(target)) {
                // Patterned fields (Login Rate Limit) must not send an invalid value
                if (target.pattern && !target.checkValidity()) {
                    reportInvalidField(target);
                    return;
                }
                await saveInput(target, target.value, target.value.trim());
            }
        }
    }, true);  // Use capture phase for blur events
}

// ─────────────────────────────────────────────────────────────────────────────
// Restore Modal Handler
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Initialize restore modal handlers
 */
function initRestoreModal() {
    const modal = DOM.restoreModal();
    const form = document.getElementById('restore-form');

    if (form && form.dataset.restoreBound !== '1') {
        form.dataset.restoreBound = '1';
        form.addEventListener('submit', (e) => {
            e.preventDefault();
            executeRestore();
        });
        const fields = document.getElementById('restore-fields');
        if (fields) fields.disabled = false;
    }

    if (modal && modal.dataset.restoreBound !== '1') {
        modal.dataset.restoreBound = '1';
        modal.addEventListener('hidden.bs.modal', () => {
            pendingRestoreFile = null;
            const passwordInput = document.getElementById('restore-password');
            const backupPasswordInput = document.getElementById('restore-backup-password');
            const errorDiv = document.getElementById('restore-error');
            if (passwordInput) passwordInput.value = '';
            if (backupPasswordInput) backupPasswordInput.value = '';
            if (errorDiv) errorDiv.classList.add('d-none');
            document.getElementById('restore-btn')?.focus();
        });
    }

    const schedModal = document.getElementById('restoreScheduledModal');
    const schedForm = document.getElementById('restore-scheduled-form');
    if (schedForm && schedForm.dataset.restoreBound !== '1') {
        schedForm.dataset.restoreBound = '1';
        schedForm.addEventListener('submit', (e) => {
            e.preventDefault();
            executeScheduledRestore();
        });
    }
    if (schedModal && schedModal.dataset.restoreBound !== '1') {
        schedModal.dataset.restoreBound = '1';
        schedModal.addEventListener('hidden.bs.modal', () => {
            pendingScheduledFilename = null;
            const passwordInput = document.getElementById('restore-scheduled-password');
            const errorDiv = document.getElementById('restore-scheduled-error');
            if (passwordInput) passwordInput.value = '';
            if (errorDiv) errorDiv.classList.add('d-none');
        });
    }

    const delModal = document.getElementById('deleteScheduledBackupModal');
    const delBtn = document.getElementById('confirm-delete-scheduled-btn');
    if (delBtn && delBtn.dataset.deleteBound !== '1') {
        delBtn.dataset.deleteBound = '1';
        delBtn.addEventListener('click', () => executeScheduledDelete());
    }
    if (delModal && delModal.dataset.deleteBound !== '1') {
        delModal.dataset.deleteBound = '1';
        delModal.addEventListener('hidden.bs.modal', () => {
            pendingDeleteFilename = null;
            const errorDiv = document.getElementById('delete-scheduled-error');
            if (errorDiv) errorDiv.classList.add('d-none');
        });
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Initialize Module
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Initialize all storage-related functionality
 */
export function initStorage() {
    initSettingsAutoSave();
    initPurgeMetrics();
    initPurgeAlerts();
    initRestoreModal();
    initBackupControls();
    initAuthToggle();

    // Ensure SMTP UI is consistent on initial load / swaps
    updateSmtpUiFromDom();
}
