//
// tests/layout/backup-encryption.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import { expect } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { test } from "./fixtures.mjs";

test.use({ trace: "off", video: "off" });

for (const viewport of [{ width: 320, height: 568 }, { width: 768, height: 600 }, { width: 1280, height: 720 }]) {
    test.describe(`${viewport.width}x${viewport.height}`, () => {
        test.use({ viewport });
        test("backup password form encrypts a download and preserves a failed restore @backup-encryption", async ({ page, app, adminState }) => {
            await page.context().addCookies(adminState.cookies);
            const errors = [];
            const writes = [];
            page.on("pageerror", (error) => errors.push(error.message));
            page.on("request", (request) => {
                if (request.method() === "POST" && /\/settings\/(backup|restore)/.test(new URL(request.url()).pathname)) {
                    writes.push(new URL(request.url()).pathname);
                }
            });
            await page.goto(`${app.base}/ui/settings`);
            await page.getByRole("tab", { name: "Backup", exact: true }).click();
            await expect(page.getByRole("button", { name: "Download Backup" })).toBeEnabled();
            const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
            expect(overflow).toBeLessThanOrEqual(1);
            const labels = await page.locator("#backup-create-form label").allTextContents();
            expect(labels.map((label) => label.trim())).toEqual(["Backup content", "Backup password", "Confirm backup password"]);
            const content = page.getByLabel("Backup content", { exact: true });
            await expect(content).toHaveValue("settings");
            expect(await content.locator("option").evaluateAll((options) => options.map((option) => option.value)))
                .toEqual(["settings", "settings_metrics_7d"]);
            const form = page.locator("#backup-create-form");
            const password = form.getByLabel("Backup password", { exact: true });
            const confirmation = form.getByLabel("Confirm backup password", { exact: true });
            await password.fill("Synthetic backup passphrase 2026!");
            await confirmation.fill("Different synthetic passphrase!");
            await confirmation.press("Enter");
            await expect(page.getByRole("alert").filter({ hasText: "Backup passwords do not match." })).toBeVisible();
            expect(writes).toEqual([]);
            await expect(confirmation).toBeFocused();
            await expect(confirmation).toHaveAttribute("aria-invalid", "true");

            await confirmation.fill("Synthetic backup passphrase 2026!");
            await expect(confirmation).not.toHaveAttribute("aria-invalid", "true");
            const downloadEvent = page.waitForEvent("download");
            await confirmation.press("Enter");
            const download = await downloadEvent;
            expect(download.suggestedFilename()).toMatch(/^justup_backup_\d{8}_\d{6}\.jupbackup$/);
            const file = await download.path();
            const encrypted = await readFile(file);
            expect(encrypted.subarray(0, 5).equals(Buffer.from([0x47, 0x42, 0x50, 0x45, 1]))).toBe(true);
            expect(encrypted.subarray(0, 3).toString()).not.toBe("BZh");
            expect(writes).toEqual(["/settings/backup"]);
            await expect(password).toHaveValue("");
            await expect(confirmation).toHaveValue("");

            await page.locator("#restore-file").setInputFiles({ name: "renamed.jupbackup", mimeType: "application/octet-stream", buffer: encrypted });
            const dialog = page.getByRole("dialog", { name: "Confirm Restore" });
            await expect(dialog).toBeVisible();
            await expect(dialog.getByLabel("Backup password", { exact: true })).toBeFocused();
            await dialog.getByLabel("Backup password", { exact: true }).fill("Wrong synthetic backup passphrase!");
            await dialog.getByLabel("Current administrator password").fill("Layout-Check-Pw-2026!");
            const responseEvent = page.waitForResponse((response) => new URL(response.url()).pathname === "/settings/restore");
            await dialog.getByLabel("Current administrator password").press("Enter");
            expect((await responseEvent).status()).toBe(400);
            await expect(dialog.getByRole("alert")).toHaveText("Backup password is incorrect or the encrypted backup is invalid.");
            await expect(dialog.getByLabel("Backup password", { exact: true })).toHaveValue("Wrong synthetic backup passphrase!");
            await expect(dialog.getByLabel("Current administrator password")).toHaveValue("Layout-Check-Pw-2026!");
            await expect(dialog.getByRole("button", { name: "Restore Backup" })).toBeEnabled();
            await dialog.getByLabel("Backup password", { exact: true }).press("Escape");
            await expect(dialog).not.toBeVisible();
            await expect(page.getByRole("button", { name: "Restore Backup" })).toBeFocused();
            expect(errors).toEqual([]);
        });
    });
}

test("scheduled backup card saves, lists, restores and deletes with focus return @backup-encryption", async ({ page, app, adminState }) => {
    await page.context().addCookies(adminState.cookies);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    // The stub app never reaches 03:00, so the stored list is a controlled server answer.
    const state = {
        scheduled_enabled: false, scheduled_scope: "settings", retention_days: 30, disk_warning: false,
        last_scheduled_backup_at: "2026-01-02T03:00:00+00:00", backup_count: 2, backup_size_bytes: 2048,
        backups: ["settings_metrics_7d", "settings"].map((content, index) => ({
            filename: `justup_backup_2026010${2 - index}_030000_deadbeef_${index ? "settings" : "metrics"}.jupbackup`,
            content, size_bytes: 1024, created_at: `2026-01-0${2 - index}T03:00:00+00:00`,
        })),
    };
    const saves = [];
    let failSave = false;
    await page.route("**/settings/backup/status", (route) => route.fulfill({ json: state }));
    await page.route("**/settings/backup/settings", (route) => {
        if (failSave) return route.fulfill({ status: 500, json: { detail: "Save refused" } });
        const change = route.request().postDataJSON();
        saves.push(change);
        Object.assign(state, change);
        return route.fulfill({ json: state });
    });
    await page.route("**/settings/backup/scheduled/**", (route) => {
        if (route.request().method() === "POST") return route.fulfill({ status: 401, json: { detail: "Invalid password" } });
        state.backups.shift();
        return route.fulfill({ json: { ok: true } });
    });
    await page.goto(`${app.base}/ui/settings`);
    await page.getByRole("tab", { name: "Backup", exact: true }).click();

    const enabled = page.getByRole("switch", { name: "Daily Backups (03:00 UTC)" });
    const content = page.getByLabel("Scheduled backup content");
    const retention = page.getByLabel("Retention period");
    const rows = page.locator("#scheduled-backups-tbody tr");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText("Settings + 7 days metrics");
    await expect(rows.nth(1)).toContainText("Settings only");
    await expect(page.locator("#scheduled-last-backup-time")).not.toHaveText("Never");

    await enabled.check();
    await content.selectOption("settings_metrics_7d");
    await retention.selectOption("7");
    await expect.poll(() => saves).toEqual([
        { scheduled_enabled: true }, { scheduled_scope: "settings_metrics_7d" }, { retention_days: 7 },
    ]);
    failSave = true;
    await retention.selectOption("14");
    await expect(retention).toHaveValue("7");
    await enabled.click();
    await expect(enabled).toBeChecked();

    const restore = page.getByRole("button", { name: /^Restore backup justup_backup_20260102/ });
    await restore.focus();
    await restore.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Confirm Scheduled Restore" });
    const password = dialog.getByLabel("Current administrator password");
    await expect(password).toBeFocused();
    await password.fill("wrong password");
    await password.press("Enter");
    await expect(dialog.getByRole("alert")).toHaveText("Invalid password");
    await expect(dialog.getByRole("button", { name: "Restore Backup" })).toBeEnabled();
    await password.press("Escape");
    await expect(dialog).not.toBeVisible();
    await expect(restore).toBeFocused();

    const remove = page.getByRole("button", { name: /^Delete backup justup_backup_20260102/ });
    await remove.focus();
    await remove.press("Enter");
    const confirm = page.getByRole("dialog", { name: "Delete Scheduled Backup" });
    await expect(confirm.getByRole("button", { name: "Cancel" })).toBeFocused();
    await confirm.getByRole("button", { name: "Cancel" }).press("Enter");
    await expect(remove).toBeFocused();
    await remove.press("Enter");
    await confirm.getByRole("button", { name: "Delete Backup" }).click();
    await expect(confirm).not.toBeVisible();
    await expect(rows).toHaveCount(1);
    // The invoking row is gone, so focus goes to the main landmark (DC-MODAL-13).
    await expect(page.locator("main")).toBeFocused();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(1);
    expect(errors).toEqual([]);
});
