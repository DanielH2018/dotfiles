// Every Loki selector for Claude Code's events matches the desktop service name too.
//
// Claude Code 2.1.332 exports a desktop Code-tab session as `claude-code-desktop`. An exact
// `service_name="claude-code"` drops those events silently: otel-sweep reported the sessions as
// exporting nowhere, and claude-transcript-scan's Loki arm never scanned them.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const { execFileSync } = require('node:child_process');
const { repoPath } = require('./lib/paths');

const EXACT = /service_name=\\?"claude-code\\?"/;

function exactMatches(text) {
  return text.split('\n').filter((line) => EXACT.test(line));
}

test('no tracked file selects Claude Code events by the exact service name', () => {
  const tracked = execFileSync('git', ['ls-files', '-z'], { cwd: repoPath(), encoding: 'utf8' })
    .split('\0')
    .filter((file) => file && file !== 'tests/otel-service-name.test.js');
  const offenders = tracked.flatMap((file) => {
    const full = repoPath(file);
    if (!fs.statSync(full).isFile()) return [];
    return exactMatches(fs.readFileSync(full, 'utf8')).map((line) => `${file}: ${line.trim()}`);
  });
  assert.deepStrictEqual(offenders, []);
});

test('the check flags an exact selector and passes the regex one', () => {
  assert.strictEqual(exactMatches('{service_name="claude-code"} | event_name="x"').length, 1);
  assert.strictEqual(exactMatches('"expr": "{service_name=\\"claude-code\\"}"').length, 1);
  assert.strictEqual(exactMatches('{service_name=~"claude-code.*"} | event_name="x"').length, 0);
});
