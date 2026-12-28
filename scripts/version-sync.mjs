#!/usr/bin/env node
/**
 * version-sync.mjs — the python mirror of the TS version:auto contract.
 * Reads the semver from the release/hotfix branch name and writes it into
 * pyproject.toml — the single sentinel of this repo. Fail-closed: a branch
 * that is not release/X.Y.Z or hotfix/X.Y.Z carries no version truth and
 * the script refuses rather than guessing.
 *
 * Operator contract (gitflow finish error message): run this on the release
 * branch, commit the bump, then close governed.
 */
import { execSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

function sh(cmd) {
  return execSync(cmd, { stdio: ["ignore", "pipe", "pipe"] }).toString("utf8").trim();
}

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

const match = /^version\s*=\s*"([^"]+)"/m.exec(text);
if (!match) {
  console.error("version-sync: pyproject.toml has no version field — refusing to guess its shape");
  process.exit(1);
}
if (match[1] === version) {
  console.log(`version-sync: already at ${version} — nothing to do`);
  process.exit(0);
}
text = text.replace(/^version\s*=\s*"[^"]+"/m, `version = "${version}"`);
writeFileSync(path, text, "utf8");
console.log(`version-sync: ${match[1]} → ${version} — commit the bump before the governed finish`);
