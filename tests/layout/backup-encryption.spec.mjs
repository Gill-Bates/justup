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
