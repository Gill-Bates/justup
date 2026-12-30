//
// tests/js/workflow-contracts.test.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import yaml from "js-yaml";

const workflow = yaml.load(readFileSync(new URL("../../.github/workflows/docker-build.yml", import.meta.url), "utf8"));
const ciWorkflow = yaml.load(readFileSync(new URL("../../.github/workflows/ci.yml", import.meta.url), "utf8"));

function stepIndex(steps, predicate, label) {
  const index = steps.findIndex(predicate);
  assert.notEqual(index, -1, `${label} step is missing`);
  return index;
}

function assertReleaseGates(document) {
  const buildSteps = document.jobs.build.steps;
  const purityIndex = stepIndex(
    buildSteps,
    (step) => step.name?.startsWith("Verify runtime image purity") && step.run?.includes("tools/verify-runtime-image.py layers"),
    "runtime image purity",
  );
  const purity = buildSteps[purityIndex];
  assert.equal(purity["continue-on-error"], undefined, "purity failure must fail the build");
  assert.equal(purity.if, undefined, "purity verification must not be conditional");
  assert.match(purity.run, /^\s*set -euo pipefail/m);
  assert.match(
    purity.run,
    /^\s*python3 tools\/verify-runtime-image\.py layers "\$archive"\s*$/m,
    "purity verifier must run without masking its exit code",
  );
  assert.ok(!buildSteps.some((step) => step.uses?.startsWith("docker/login-action@")), "image execution must have no registry login");
  assert.equal(document.jobs.build.environment, undefined, "image execution must not receive publication environment secrets");
  const publish = document.jobs.publish;
  assert.deepEqual([...publish.needs].sort(), ["build", "meta"], "publication must depend on all checked builds");
  const identityIndex = stepIndex(publish.steps, (step) => step.run?.includes("pipeline-release-image.py verify"), "checked image identity");
  const pushIndex = stepIndex(publish.steps, (step) => step.name === "Log in to Docker Hub (push)", "registry push login");
  assert.ok(identityIndex < pushIndex, "checked image identity must pass before registry push credentials are used");

  const manifest = document.jobs["create-manifest"];
  assert.deepEqual([...manifest.needs].sort(), ["meta", "publish"], "manifest job must depend on metadata and all publications");
  assert.match(manifest.if, /needs\.publish\.result\s*==\s*'success'/);
  const steps = manifest.steps;
  const candidateIndex = stepIndex(steps, (step) => step.name === "Create candidate index", "candidate index creation");
  const verifyIndex = stepIndex(
    steps,
    (step) => step.name === "Verify candidate index" && step.run?.includes('tools/verify-manifest.py verify "$RUNNER_TEMP/manifest-candidate.json" digests'),
    "candidate manifest verification",
  );
  const publishIndex = stepIndex(steps, (step) => step.name === "Publish version tag", "version publication");
  const verify = steps[verifyIndex];
  assert.equal(verify["continue-on-error"], undefined, "candidate verification failure must fail the manifest job");
  assert.match(verify.run, /^\s*set -euo pipefail/m);
  assert.ok(candidateIndex < verifyIndex && verifyIndex < publishIndex);
  assert.match(steps[publishIndex].run, /imagetools create --tag "\$\{IMAGE_NAME\}:\$\{VERSION\}" "\$\{IMAGE_NAME\}@\$\{INDEX_DIGEST\}"/);
  assert.match(steps[publishIndex].run, /verify "\$RUNNER_TEMP\/manifest-version\.json" digests/);
}

test("CI runs on every branch and supports manual dispatch", () => {
  assert.deepEqual(ciWorkflow.on.push.branches, ["**"]);
  assert.ok(Object.hasOwn(ciWorkflow.on, "workflow_dispatch"));
  const lint = ciWorkflow.jobs.workflows.steps.find((step) => step.name === "actionlint");
  const [, exception] = lint.run.match(/-ignore\s+'([^']+)'/);
  const exact = 'reusable workflow call "$/.github/workflows/ci.yml" at "uses" is not following the format "owner/repo/path/to/workflow.yml@ref" nor "./path/to/workflow.yml". see https://docs.github.com/en/actions/learn-github-actions/reusing-workflows for more details';
  const allowed = new RegExp(exception);
  assert.ok(allowed.test(exact), "only the approved unsupported same-commit call is exempted");
  assert.ok(!allowed.test(exact.replace("$/.github/workflows/ci.yml", "$/.github/workflows/other.yml")));
  assert.ok(!allowed.test(exact.replace("$/.github", "$/xgithub")));
  assert.ok(!allowed.test(exact + " additional diagnostic"));
  assert.ok(!allowed.test("shellcheck reported issue in this script: SC2043"));
});

test("notification, wizard and SMTP browser suites are listed and run once with JUnit output", () => {
  const steps = ciWorkflow.jobs["browser-shards"].steps;
  const selected = steps.filter((step) => step.run?.includes("--grep '@notifications|@wizard|@smtp-ui'"));
  const listStep = selected.find((step) => step.run.includes("--list"));
  const runSteps = selected.filter((step) => !step.run.includes("--list"));

  assert.ok(listStep, "the expected browser test set must be listed in CI");
  assert.match(listStep.run, /--list --reporter=json/);
  for (const spec of ["notifications.spec.mjs", "wizard.spec.mjs", "smtp.spec.mjs"]) {
    assert.ok(listStep.run.includes(spec), `discovery must require ${spec}`);
  }
  assert.equal(runSteps.length, 1, "the three browser suites must execute in one Chromium run");
  assert.equal(runSteps[0].env.JUSTUP_LAYOUT_JUNIT, "${{ runner.temp }}/notification-wizard-smtp.xml");
});

test("source scan verifies its pinned Trivy release and retains scanner coverage evidence", () => {
  const job = ciWorkflow.jobs["source-scan"];
  const installIndex = stepIndex(job.steps, (step) => step.name === "Install Trivy", "Trivy install");
  const scanIndex = stepIndex(job.steps, (step) => step.name === "Trivy source scan", "Trivy source scan");
  const install = job.steps[installIndex];
  const scan = job.steps[scanIndex];
  assert.ok(installIndex < scanIndex, "Trivy must be installed before scanning");
  assert.equal(install.uses, undefined, "the scanner is installed from a verified release asset");
  assert.equal(install.run, "python3 tools/pipeline-install.py trivy", "all gates use the shared verified installer");
  const installer = readFileSync(new URL("../../tools/pipeline-install.py", import.meta.url), "utf8");
  assert.match(installer, /"trivy": \("aquasecurity\/trivy", "\d+\.\d+\.\d+"\)/);
  assert.ok(installer.indexOf("Downloaded tool checksum mismatch") < installer.indexOf("tarfile.open"), "verify the archive before opening it");
  assert.match(installer, /members\[0\]\.isfile\(\)/, "only the exact regular binary is installed");
  assert.match(scan.run, /trivy fs \\\n\s+--scanners secret,misconfig/);
  assert.match(scan.run, /Falling back to embedded checks/);
  assert.match(scan.run, /tools\/trivy-report\.py status .*--expect-class config/);
  assert.match(scan.run, /--output "\$SOURCE_SCAN_COMPLETE"/);
  assert.match(scan.run, /--ignorefile "\$RUNNER_TEMP\/source-empty-ignore"/);
  assert.notEqual(scan.env.SOURCE_SCAN_COMPLETE, scan.env.SOURCE_SCAN_REPORT, "unfiltered evidence must not be overwritten by the gate");
  const retention = job.steps.find((step) => step.name === "Retain source scan evidence");
  assert.ok(retention, "source scan evidence has a failure-safe upload");
  assert.equal(retention.if, "always()");
  for (const name of ["source-trivy.json", "source-trivy-gate.json", "source-trivy.log"]) {
    assert.ok(retention.with.path.includes(name), `${name} must survive a failing gate`);
  }
  assert.equal(scan.with, undefined, "the installed binary is invoked directly");
});

test("release publication is gated by image purity and verified candidate manifests", () => {
  assert.doesNotThrow(() => assertReleaseGates(workflow));

  const withoutPurityGate = JSON.parse(JSON.stringify(workflow));
  withoutPurityGate.jobs.build.steps = withoutPurityGate.jobs.build.steps.filter(
    (step) => !step.name?.startsWith("Verify runtime image purity"),
  );
  assert.throws(() => assertReleaseGates(withoutPurityGate), /purity step is missing/);

  const maskedPurityFailure = JSON.parse(JSON.stringify(workflow));
  const purityStep = maskedPurityFailure.jobs.build.steps.find((step) => step.name?.startsWith("Verify runtime image purity"));
  purityStep.run = purityStep.run.replace(
    'python3 tools/verify-runtime-image.py layers "$archive"',
    'python3 tools/verify-runtime-image.py layers "$archive" || true',
  );
  assert.throws(() => assertReleaseGates(maskedPurityFailure), /purity verifier must run/);

  const manifestWithoutBuildDependency = JSON.parse(JSON.stringify(workflow));
  manifestWithoutBuildDependency.jobs["create-manifest"].needs = ["meta"];
  assert.throws(() => assertReleaseGates(manifestWithoutBuildDependency), /manifest job must depend/);
});

test("runtime image purity step fails closed when the layer verifier rejects the archive", () => {
  const step = workflow.jobs.build.steps.find((item) => item.name?.startsWith("Verify runtime image purity"));
  const temp = mkdtempSync(path.join(tmpdir(), "justup-review-fixes-"));
  const bin = path.join(temp, "bin");
  const calls = path.join(temp, "python-calls.txt");
  try {
    mkdirSync(bin);
    const docker = path.join(bin, "docker");
    const python = path.join(bin, "python3");
    writeFileSync(docker, [
      "#!/bin/sh",
      'if [ "$1" = "save" ]; then',
      '  [ "$3" = "-o" ] || exit 90',
      '  : > "$4"',
      "fi",
      "exit 0",
      "",
    ].join("\n"));
    writeFileSync(python, [
      "#!/bin/sh",
      'printf "%s\\n" "$*" >> "$PYTHON_CALLS"',
      'if [ "$1" = "tools/verify-runtime-image.py" ] && [ "$2" = "layers" ]; then exit 42; fi',
      "exit 0",
      "",
    ].join("\n"));
    chmodSync(docker, 0o755);
    chmodSync(python, 0o755);

    const result = spawnSync("bash", ["--noprofile", "--norc", "-euo", "pipefail", "-c", step.run], {
      cwd: path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../.."),
      encoding: "utf8",
      env: {
        ...process.env,
        PATH: `${bin}${path.delimiter}${process.env.PATH}`,
        ARCH: "amd64",
        TEST_IMAGE: "justup:test-amd64",
        PLATFORM: "linux/amd64",
        RUNNER_TEMP: temp,
        PYTHON_CALLS: calls,
      },
    });

    assert.equal(result.status, 42, `the verifier's exit status should propagate: ${result.stdout}\n${result.stderr}`);
    assert.match(readFileSync(calls, "utf8"), /tools\/verify-runtime-image\.py layers/);
  } finally {
    rmSync(temp, { recursive: true, force: true });
  }
});
test("every layout spec tag is selected by a CI grep or tests/layout/run.mjs", () => {
  const layoutDir = new URL("../layout/", import.meta.url);
  const selectors = readFileSync(new URL("../../.github/workflows/ci.yml", import.meta.url), "utf8")
    + readFileSync(new URL("run.mjs", layoutDir), "utf8");
  const tags = new Set();
  for (const file of readdirSync(layoutDir).filter((name) => name.endsWith(".spec.mjs"))) {
    for (const match of readFileSync(new URL(file, layoutDir), "utf8").matchAll(/(?:test|staticTest|describe)\(\s*[`"'][^\n]*?(@[a-z][a-z0-9-]+)[`"']/g)) tags.add(`${file} ${match[1]}`);
  }
  assert.ok(tags.size > 20, "the tag scan found the specs");
  const unselected = [...tags].filter((entry) => !selectors.includes(entry.split(" ")[1]));
  assert.deepEqual(unselected, [], "a spec whose tag no CI step selects never runs in CI");
});
test("browser test groups run independently after a successful setup and still fail the shard", () => {
  const job = ciWorkflow.jobs["browser-shards"];
  assert.equal(job["continue-on-error"], undefined, "a failing group must fail the shard");
  assert.equal(job.strategy["fail-fast"], false, "every shard must report");
  const steps = job.steps;
  const setupIndex = stepIndex(steps, (step) => step.id === "browsers", "browser installation");
  const uploadIndex = stepIndex(steps, (step) => step.uses?.startsWith("actions/upload-artifact@"), "report upload");
  assert.ok(setupIndex < uploadIndex);
  assert.equal(steps[uploadIndex].if, "always()");
  assert.match(steps[uploadIndex].with.name, /\$\{\{ matrix\.artifact \}\}/, "artifact names are unique per shard");
  const groups = steps.slice(setupIndex + 1, uploadIndex);
  assert.ok(groups.length >= 9, "the browser test groups are present");
  for (const step of groups) {
    assert.equal(step["continue-on-error"], undefined, `${step.name} must not mask a failure`);
    assert.match(step.if, /^\$\{\{ !cancelled\(\) && steps\.browsers\.outcome == 'success' && matrix\.group == '[a-z]+' \}\}$/, `${step.name} must run after an earlier failed group, but not after failed setup or cancellation, and only in its shard`);
  }
  const artifacts = job.strategy.matrix.include.map((entry) => entry.artifact);
  assert.equal(new Set(artifacts).size, artifacts.length, "matrix artifact names are unique");
  const usedGroups = new Set(groups.map((step) => /matrix\.group == '([a-z]+)'/.exec(step.if)[1]));
  const matrixGroups = new Set(job.strategy.matrix.include.map((entry) => entry.group));
  assert.deepEqual([...usedGroups].sort(), [...matrixGroups].sort(), "every matrix group has steps and every step group is in the matrix");
});

test("the browser gate keeps the required check name and fails unless every shard succeeded", () => {
  const gate = ciWorkflow.jobs.browser;
  assert.equal(gate.name, "Chromium + WebKit UI regressions");
  assert.equal(gate.needs, "browser-shards");
  assert.match(gate.if, /^\$\{\{\s*always\(\)\s*&&\s*\(.*\)\s*\}\}$/, "the gate must report on full runs even when a shard failed or was cancelled");
  assert.equal(gate["continue-on-error"], undefined);
  const run = gate.steps.map((step) => step.run ?? "").join("\n");
  assert.match(run, /\[ "\$SHARDS_RESULT" = "success" \]/);
});

test("development runs skip native wheel builds and report the coverage gap", () => {
  const wheels = ciWorkflow.jobs.wheels;
  assert.doesNotMatch(wheels.if, /github\.event_name == 'workflow_call'/, "the called workflow sees the caller's event name");
  assert.equal(ciWorkflow.on.workflow_call.inputs["run-full"].type, "boolean");
  assert.equal(workflow.jobs.ci.with["run-full"], true);
  assert.match(wheels.if, /github\.ref_type == 'tag'/);
  assert.match(wheels.if, /inputs\.run-full/);
  const dev = ciWorkflow.jobs["dev-checks"];
  assert.ok(dev, "lightweight dev-checks job is present");
  assert.ok(dev.steps.some((step) => step.name === "Report development coverage gap"));
});
test("CI pins one explicit Node.js major in every setup-node step", () => {
  const versions = Object.values(ciWorkflow.jobs).flatMap((job) => job.steps ?? [])
    .filter((step) => step.uses?.startsWith("actions/setup-node@")).map((step) => String(step.with["node-version"]));
  assert.ok(versions.length >= 3, "the frontend, browser shard and browser-matrix jobs set up Node.js");
  assert.equal(new Set(versions).size, 1, "all jobs use the same Node.js version");
  assert.match(versions[0], /^\d+$/, "a Node.js major, not a moving alias such as lts/*");
});
test("CI manifest check and release workflow accept exactly the same versions", () => {
  const pattern = (document, jobName) => {
    const found = document.jobs[jobName].steps.flatMap((step) => [...(step.run ?? "").matchAll(/grep -qE '([^']+)'/g)].map((match) => match[1]))
      .filter((regex) => regex.includes("(-"));
    assert.equal(found.length, 1, `${jobName} has exactly one version regex`);
    return found[0];
  };
  const ciRegex = pattern(ciWorkflow, "manifest");
  const releaseRegex = pattern(workflow, "preflight");
  assert.equal(ciRegex, releaseRegex, "both gates keep the same release version contract");
  const valid = ["0.0.0", "1.0.3", "10.20.30", "1.0.3-rc.1", "1.0.3-rc1", "1.0.3-0", "1.0.3-a-b.c"];
  const invalid = ["", "1", "1.0", "v1.0.3", "1.0.3.4", "1.0.3-", "1.0.3-rc..1", "1.0.3-rc.", "1.0.3+build", "1.0.3 ", "01.x.3"];
  for (const regex of [new RegExp(ciRegex), new RegExp(releaseRegex)]) {
    for (const version of valid) assert.ok(regex.test(version), `${version} is accepted`);
    for (const version of invalid) assert.ok(!regex.test(version), `${JSON.stringify(version)} is rejected`);
  }
});
