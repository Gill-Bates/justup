//
// app/static/js/target-detail/pdf-export.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

/**
 * PDF report request and job-status handling.
 * Depends on:
 *   - appState       → appState.range (from target-detail.js)
 *   - apiFetch       → global auth-aware fetch wrapper (from base.html)
 *   - justUpPdfJobs  → global PDF job poller (from base.html)
 * @module target-detail/pdf-export
 */

// Reentrancy guard: prevents double-click from spawning parallel requests
let _pdfRequestInFlight = false;

function _localeDatePattern(locale, options, sample, integerFormat, hourCycle) {
  const unpadded = {
    year: sample.getUTCFullYear(),
    month: sample.getUTCMonth() + 1,
    day: sample.getUTCDate(),
    hour: sample.getUTCHours(),
    minute: sample.getUTCMinutes(),
  };
  return new Intl.DateTimeFormat(locale, { ...options, calendar: "gregory", timeZone: "UTC" })
    .formatToParts(sample)
    .map(({ type, value }) => {
      let numeric = unpadded[type];
      if (type === "hour" && ["h11", "h12"].includes(hourCycle)) {
        numeric = numeric % 12 || (hourCycle === "h11" ? 0 : 12);
      }
      return {
        type,
        sample: value,
        pad: numeric !== undefined && ["year", "month", "day", "hour", "minute"].includes(type)
          ? value !== integerFormat.format(numeric)
          : false,
      };
    });
}

function _pdfLocaleProfile() {
  const locale = new Intl.DateTimeFormat().resolvedOptions().locale || navigator.language || "en-US";
  const sample = new Date(Date.UTC(2006, 1, 3, 5, 7));
  const integerFormat = new Intl.NumberFormat(locale, { useGrouping: false, maximumFractionDigits: 0 });
  const numberFormat = new Intl.NumberFormat(locale, {
    style: "decimal",
    maximumFractionDigits: 2,
  });
  const numberParts = numberFormat.formatToParts(1234567890.12);
  const integerGroups = numberParts.filter((part) => part.type === "integer").map((part) => Array.from(part.value).length);
  const primaryGroup = integerGroups.at(-1);
  const minimumGroupingDigits = [1, 2, 3, 4].find((digits) => numberFormat
    .formatToParts(10 ** (primaryGroup + digits - 1)).some((part) => part.type === "group")) || 1;
  const percentParts = new Intl.NumberFormat(locale, {
    style: "percent",
    maximumFractionDigits: 1,
  }).formatToParts(0.1);
  const firstNumber = percentParts.findIndex((part) => part.type === "integer");
  let lastNumber = firstNumber;
  for (let i = firstNumber; i < percentParts.length; i += 1) {
    if (["integer", "group", "decimal", "fraction"].includes(percentParts[i].type)) lastNumber = i;
  }
  const hourCycle = new Intl.DateTimeFormat(locale, { hour: "numeric", calendar: "gregory", timeZone: "UTC" })
    .resolvedOptions().hourCycle;
  const partFor = (hour) => new Intl.DateTimeFormat(locale, {
    hour: "numeric",
    calendar: "gregory",
    timeZone: "UTC",
  }).formatToParts(new Date(Date.UTC(2006, 10, 21, hour))).find((part) => part.type === "dayPeriod")?.value || "";

  return {
    locale,
    hourCycle,
    dayPeriod: { am: partFor(9), pm: partFor(21) },
    number: {
      digits: Array.from({ length: 10 }, (_, digit) => integerFormat.format(digit)),
      decimal: numberParts.find((part) => part.type === "decimal")?.value || ".",
      group: numberParts.find((part) => part.type === "group")?.value || "",
      integerGroups,
      minimumGroupingDigits,
      minus: new Intl.NumberFormat(locale).formatToParts(-1).find((part) => part.type === "minusSign")?.value || "−",
      percentPrefix: percentParts.slice(0, firstNumber).map((part) => part.value).join(""),
      percentSuffix: percentParts.slice(lastNumber + 1).map((part) => part.value).join(""),
    },
    dates: {
      time: _localeDatePattern(locale, { hour: "2-digit", minute: "2-digit" }, sample, integerFormat, hourCycle),
      date: _localeDatePattern(locale, { year: "numeric", month: "2-digit", day: "2-digit" }, sample, integerFormat, hourCycle),
      monthDay: _localeDatePattern(locale, { month: "2-digit", day: "2-digit" }, sample, integerFormat, hourCycle),
      monthDayTime: _localeDatePattern(
        locale, { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }, sample, integerFormat, hourCycle,
      ),
      fullDateTime: _localeDatePattern(
        locale,
        { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" },
        sample,
        integerFormat,
        hourCycle,
      ),
    },
  };
}

/**
 * Get PDF export button elements (centralized DOM lookup).
 * @private
 * @returns {{btn: HTMLElement|null, icon: HTMLElement|null, spinner: HTMLElement|null}}
 */
function _getPdfElements() {
  return {
    btn: document.getElementById("export-pdf-btn"),
    icon: document.getElementById("pdf-icon"),
    spinner: document.getElementById("pdf-spinner"),
  };
}

/**
 * Short inline status next to the button; empty text hides it. Results arrive as notifications.
 * @private
 * @param {string} text
 */
function _setPdfStatus(text) {
  const el = document.getElementById("pdf-export-status");
  if (!el) return;
  el.textContent = text;
  el.dataset.state = text ? "error" : "";
  el.hidden = !text;
}
/**
 * Reset the PDF export button to its idle state.
 */
function resetPdfButton() {
  _pdfRequestInFlight = false;

  const { btn, icon, spinner } = _getPdfElements();

  if (spinner) spinner.classList.add("d-none");
  if (icon) icon.classList.remove("d-none");
  if (btn) btn.disabled = false;
}

/**
 * Set the PDF export button to its loading/busy state.
 * @private
 */
function _setPdfButtonBusy() {
  const { btn, icon, spinner } = _getPdfElements();

  if (icon) icon.classList.add("d-none");
  if (spinner) spinner.classList.remove("d-none");
  if (btn) btn.disabled = true;
}

/**
 * Request async PDF report generation from the backend.
 * Registers the job with the global poller for cross-page tracking.
 *
 * Button remains in busy state until 'pdf-job-completed' event fires
 * or safety timeout (5min) expires.
 *
 * @param {number} targetId
 * @param {string} pdfPageSize - Page size ('a4' or 'letter')
 * @returns {Promise<number|undefined>} Safety timeout handle, or undefined if request fails early
 */
async function downloadPdfReport(targetId, pdfPageSize) {
  if (!targetId || typeof targetId !== "number") {
    console.error("downloadPdfReport: invalid targetId", targetId);
    return;
  }

  const validSizes = ["a4", "letter"];
  const size = validSizes.includes(pdfPageSize) ? pdfPageSize : "a4";

  // Reentrancy guard (prevent double-click)
  if (_pdfRequestInFlight) return;
  _pdfRequestInFlight = true;

  _setPdfStatus("");
  _setPdfButtonBusy();

  // Safety timeout: reset button if job completion event never arrives
  const safetyTimeout = setTimeout(
    () => {
      console.warn(
        "PDF export: safety timeout reached (5min), resetting button",
      );
      resetPdfButton();
    },
    5 * 60 * 1000,
  ); // 5 minutes

  try {
    const since = appState.range.from ? appState.range.from.toISOString() : "";
    const until = appState.range.to ? appState.range.to.toISOString() : "";

    const params = new URLSearchParams({ page_size: size });
    if (since) params.set("since", since);
    if (until) params.set("until", until);

    const response = await apiFetch(
      `/reports/targets/${targetId}/pdf/request?${params}`,
      {
        method: "POST",
        headers: { "X-Justup-Locale-Profile": encodeURIComponent(JSON.stringify(_pdfLocaleProfile())) },
      },
    );

    if (!response.ok) {
      let errorMsg = `Server error: ${response.status}`;
      // A body can be read only once: take the text, then try it as JSON.
      const text = await response.text().catch(() => "");
      try {
        const errData = JSON.parse(text);
        errorMsg = window.JuApiError.message(errData.detail, errorMsg);
      } catch {
        // Fallback: plaintext
        if (text) errorMsg += ` – ${text.substring(0, 200)}`;
      }
      throw new Error(errorMsg);
    }

    const data = await response.json();
    const jobId = data.job_id;

    // Register with global poller (survives navigation)
    window.justUpPdfJobs?.add(jobId, targetId);

    // Warn if poller unavailable (button will reset via safety timeout)
    if (!window.justUpPdfJobs) {
      console.warn(
        "PDF job poller not available, button will reset after timeout",
      );
    }

    return safetyTimeout;
  } catch (err) {
    clearTimeout(safetyTimeout);
    _pdfRequestInFlight = false;
    console.error("PDF request failed:", err);
    _setPdfStatus("PDF failed: " + err.message);
    resetPdfButton();
  }
}

/**
 * Listen for job-completed events from the global PDF poller.
 * Resets the button when the completed job matches the current target.
 *
 * @param {number} targetId - Target ID to watch for
 * @returns {{cleanup: Function, setSafetyTimeout: Function}} Object with cleanup function and timeout setter
 */
function initPdfJobListener(targetId) {
  let safetyTimeout = null;

  function onJobCompleted(e) {
    if (Number(e.detail?.targetId) === Number(targetId)) {
      if (safetyTimeout) clearTimeout(safetyTimeout);
      resetPdfButton();
      if (e.detail?.success === false)
        _setPdfStatus(e.detail.error || "PDF failed");
    }
  }

  function onJobMonitoringExpired(e) {
    if (Number(e.detail?.targetId) === Number(targetId)) {
      if (safetyTimeout) clearTimeout(safetyTimeout);
      resetPdfButton();
      _setPdfStatus("PDF status monitoring expired. The report may still be available.");
    }
  }

  window.addEventListener("pdf-job-completed", onJobCompleted);
  window.addEventListener("pdf-job-monitoring-expired", onJobMonitoringExpired);

  // Return cleanup object with timeout integration
  return {
    cleanup: () => {
      window.removeEventListener("pdf-job-completed", onJobCompleted);
      window.removeEventListener("pdf-job-monitoring-expired", onJobMonitoringExpired);
      if (safetyTimeout) clearTimeout(safetyTimeout);
    },
    setSafetyTimeout: (t) => {
      safetyTimeout = t;
    },
  };
}

/**
 * Check if there is already a pending PDF job for this target
 * (e.g. started before navigation) and show the spinner accordingly.
 *
 * @param {number} targetId
 */
function checkPendingPdfJob(targetId) {
  if (!targetId) return;

  const pendingJobs = window.justUpPdfJobs?.getPending() || [];
  const tid = Number(targetId);
  const hasPending = pendingJobs.some((j) => Number(j.targetId) === tid);

  if (hasPending) {
    _setPdfButtonBusy();
  }
}
