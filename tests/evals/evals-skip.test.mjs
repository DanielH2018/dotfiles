import { test } from 'node:test';
import assert from 'node:assert';
import { spawnSync } from 'node:child_process';
import { mkdirSync, writeFileSync, readFileSync, existsSync, chmodSync } from 'node:fs';
import os from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { scratch } from '../lib/tmp.js';

const RUN_EVALS = join(dirname(fileURLToPath(import.meta.url)), '../../evals/run-evals.mjs');

// Runs run-evals over one fixture agent with two cases, with a stub `claude` on PATH that
// records each call, so a run that reaches the API shows up in `calls`.
function runSkipping(t, args) {
  const dir = scratch(os.tmpdir(), 'eval-skip-', t);
  const agentDir = join(dir, 'cases', 'fixture-agent');
  mkdirSync(agentDir, { recursive: true });
  for (const n of ['001', '002']) {
    writeFileSync(join(agentDir, `${n}.json`),
      JSON.stringify({ id: `fixture-agent/${n}`, agent: 'fixture-agent', input: 'x', threshold: 'all' }));
  }
  const calls = join(dir, 'calls');
  writeFileSync(join(dir, 'claude'), `#!/bin/sh\necho call >> '${calls}'\nexit 1\n`);
  chmodSync(join(dir, 'claude'), 0o755);
  const skipFile = join(dir, 'skip.txt');
  writeFileSync(skipFile, 'fixture-agent/002\n');
  const report = join(dir, 'r.json');
  const env = { ...process.env, PATH: `${dir}:${process.env.PATH}`, EVAL_CASE_DIRS: join(dir, 'cases') };
  delete env.ANTHROPIC_API_KEY;
  const r = spawnSync('node', [RUN_EVALS, '--agent', 'fixture-agent', '--json', report, ...args(skipFile)],
    { env, encoding: 'utf8', timeout: 30000 });
  return {
    status: r.status,
    log: r.stdout + r.stderr,
    cases: existsSync(report) ? JSON.parse(readFileSync(report, 'utf8')) : null,
    called: existsSync(calls),
  };
}

test('run-evals runs none of the skipped cases, reports each as SKIPPED and exits 0', (t) => {
  const { status, log, cases, called } = runSkipping(t, f => ['--skip', 'fixture-agent/001', '--skip-file', f]);
  assert.strictEqual(status, 0, log);
  assert.strictEqual(called, false);
  assert.deepStrictEqual(cases.map(c => [c.id, c.status, c.thresholdMet, c.costUsd]),
    [['fixture-agent/001', 'SKIPPED', null, 0], ['fixture-agent/002', 'SKIPPED', null, 0]]);
});

test('run-evals exits 2 before any call when the skip list names an unknown case', (t) => {
  const { status, log, cases, called } = runSkipping(t, () => ['--skip', 'fixture-agent/003-renamed']);
  assert.strictEqual(status, 2, log);
  assert.match(log, /no known case: fixture-agent\/003-renamed/);
  assert.strictEqual(called, false);
  assert.strictEqual(cases, null);
});
