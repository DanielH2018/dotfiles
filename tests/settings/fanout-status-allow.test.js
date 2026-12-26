// The auto-mode classifier denied a fan-out status poll as "External System Writes" on
// 2026-09-25, so the allow list names the command as read-only.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');

function allow() {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname: 'daniel-box', homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' })).autoMode.allow;
}

test('one auto-mode hint names the fan-out status command as read-only', { skip }, () => {
  const hints = allow().filter((e) => e.includes('scripts/dev/fanout.py place status <run-id>'));
  assert.strictEqual(hints.length, 1);
  assert.ok(hints[0].includes('read-only'), hints[0]);
});
