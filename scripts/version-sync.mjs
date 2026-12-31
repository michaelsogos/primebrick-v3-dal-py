#!/usr/bin/env node
/**
 * version-sync.mjs — the python mirror of the TS version:auto contract.
 * Reads the semver from the release/hotfix branch name and writes it into
 * pyproject.toml — the single sentinel of this repo. Fail-closed: a branch
 * that is not release/X.Y.Z or hotfix/X.Y.Z carries no version truth and
 * the script refuses rather than guessing.
 *
 * Train doctrine: the family pins (primebrick-core/dal/sdk) inside the
 * dependencies are rewritten to the SAME train version — a published artifact
 * that pins a stale sibling makes the train uninstallable end-user (measured
 * incident 2026-12-31: dal 3.0.2 pinned core==3.0.1, pip ResolutionImpossible).
 * Third-party pins are never touched.
 *
 * Operator contract (gitflow finish error message): run this on the release
 * branch, commit the bump, then close governed.
 */
import { execSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

/**
 * Pure train rewrite — exported for the behavioral spec. Returns the
 * transformed pyproject text: own version sentinel + every family pin
 * moved to the train version. Idempotent by construction.
 */
export function applyTrainVersion(text, version) {
  let out = text.replace(/^version\s*=\s*"[^"]+"/m, `version = "${version}"`);
  out = out.replace(
    /"primebrick-(core|dal|sdk)==\d+\.\d+\.\d+"/g,
    `"primebrick-$1==${version}"`,
  );
  return out;
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  main();
}

function sh(cmd) {
  return execSync(cmd, { stdio: ["ignore", "pipe", "pipe"] }).toString("utf8").trim();
}

function main() {
  let branch;
  try {
    branch = sh("git symbolic-ref --short HEAD");  // rev-parse fails on unborn HEAD; symbolic-ref reads the branch truth
  } catch {
    console.error("version-sync: not inside a git repository");
    process.exit(1);
  }

  const m = /^(?:release|hotfix)\/(\d+\.\d+\.\d+)$/.exec(branch);
  if (!m) {
    console.error(`version-sync: branch '${branch}' carries no semver — expected release/X.Y.Z or hotfix/X.Y.Z`);
    process.exit(1);
  }
  const version = m[1];

  const path = join(process.cwd(), "pyproject.toml");
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    console.error("version-sync: pyproject.toml not found in the working directory");
    process.exit(1);
  }

  if (!/^version\s*=\s*"[^"]+"/m.test(text)) {
    console.error("version-sync: pyproject.toml has no version field — refusing to guess its shape");
    process.exit(1);
  }

  const out = applyTrainVersion(text, version);
  if (out === text) {
    console.log(`version-sync: already train-consistent at ${version} — nothing to do`);
    process.exit(0);
  }
  const oldVersion = /^version\s*=\s*"([^"]+)"/m.exec(text)[1];
  writeFileSync(path, out, "utf8");
  console.log(`version-sync: ${oldVersion} → ${version} (family pins aligned to the train) — commit the bump before the governed finish`);
}
