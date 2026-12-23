'use strict';

const test = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('../lib/tmp');
const { REPO } = require('../lib/paths');

const REPORTER = path.join(REPO, 'bin', 'lib', 'failures-reporter.js');
const DIR = scratch(os.tmpdir(), 'failures-reporter-');

function run(name, source) {
  fs.writeFileSync(path.join(DIR, name), `const test = require('node:test');\n${source}\n`);
  const env = { ...process.env };
  delete env.NODE_TEST_CONTEXT; // node skips a nested `--test` run while it is set
  const r = spawnSync(process.execPath, ['--test', `--test-reporter=${REPORTER}`, name], {
    cwd: DIR, encoding: 'utf8', env,
  });
  return { status: r.status, out: r.stdout };
}

test('a green run prints its counts and nothing else', () => {
  const { status, out } = run('ok.test.js',
    "test('quiet', () => { console.log('chatter'); });\ntest.skip('later');\ntest.todo('soon', () => { throw new Error('unfinished'); });");
  assert.strictEqual(status, 0);
  assert.match(out.trim(), /^1 passed, 1 skipped, 1 todo in \d+\.\ds$/);
});

test('a failing test is shown once, with its place, its assertion and its file\'s output', () => {
  const { status, out } = run('bad.test.js',
    "console.error('setup note');\ntest('sums', async (t) => {\n  await t.test('adds', () => { require('node:assert').strictEqual(1, 2); });\n});");
  assert.strictEqual(status, 1);
  assert.strictEqual(out.match(/✖/g).length, 1);
  assert.match(out, /✖ adds {2}bad\.test\.js:4/);
  assert.match(out, /1 !== 2/);
  assert.match(out, /output of bad\.test\.js:\n[^]*setup note/);
});

test('a file that cannot load says why', () => {
  const { status, out } = run('crash.test.js', "require('./no-such-module');");
  assert.strictEqual(status, 1);
  assert.match(out, /Cannot find module '\.\/no-such-module'/);
});
