#!/usr/bin/env node
/**
 * version-sync.spec.mjs — behavioral contract of the train version rewrite.
 * The end-user truth this protects: `pip install primebrick-core==X primebrick-dal==X
 * primebrick-sdk==X` must resolve — the published pyproject of each family member
 * must pin its siblings at the SAME train version, never a stale one (measured
 * incident: dal 3.0.2 pinned core==3.0.1, the train was uninstallable).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { applyTrainVersion } from "./version-sync.mjs";

const FIXTURE = `[project]
name = "primebrick-dal"
version = "3.0.1"
dependencies = [
    "primebrick-core==3.0.1",
    "psycopg[binary]==3.3.9",
]
`;

test("own version is rewritten to the train version", () => {
  const out = applyTrainVersion(FIXTURE, "3.0.2");
  assert.match(out, /^version = "3\.0\.2"$/m);
});

test("inter-family pins are rewritten to the train version", () => {
  const out = applyTrainVersion(FIXTURE, "3.0.2");
  assert.match(out, /"primebrick-core==3\.0\.2"/);
  assert.doesNotMatch(out, /primebrick-core==3\.0\.1/);
});

test("third-party pins are never touched", () => {
  const out = applyTrainVersion(FIXTURE, "3.0.2");
  assert.match(out, /"psycopg\[binary\]==3\.3\.9"/);
});

test("sdk-style double family pin: both rewritten", () => {
  const sdk = `version = "3.0.1"\ndependencies = [\n    "primebrick-core==3.0.1",\n    "primebrick-dal==3.0.1",\n    "nats-py==2.17.0",\n]\n`;
  const out = applyTrainVersion(sdk, "3.0.2");
  assert.match(out, /"primebrick-core==3\.0\.2"/);
  assert.match(out, /"primebrick-dal==3\.0\.2"/);
  assert.match(out, /"nats-py==2\.17\.0"/);
});

test("idempotent: already-train-consistent text is byte-identical", () => {
  const done = applyTrainVersion(FIXTURE, "3.0.2");
  assert.equal(applyTrainVersion(done, "3.0.2"), done);
});

test("core-style no-family-pins: only own version changes", () => {
  const core = `version = "3.0.1"\ndependencies = [\n    "cryptography==51.0.1",\n]\n`;
  const out = applyTrainVersion(core, "3.0.2");
  assert.match(out, /^version = "3\.0\.2"$/m);
  assert.match(out, /"cryptography==51\.0\.1"/);
  assert.equal(out.includes("primebrick-"), false);
});
