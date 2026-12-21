// The auto-mode classifier allows `takeover-check` on daniel-box only, the one host
// server#5494 installs its sudoers wrapper on (#860). Rendered under named hostnames, because
// the suite runs on whichever machine pushes.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');
const TOOL = '`takeover-check --label';

function render(hostname) {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' }));
}

const allow = (hostname) => render(hostname).autoMode.allow;

test('daniel-box allows takeover-check and keeps $defaults first', { skip }, () => {
  const entries = allow('daniel-box');
  assert.strictEqual(entries[0], '$defaults');
  assert.strictEqual(entries.filter((e) => e.includes(TOOL)).length, 1);
});

test('no other host allows takeover-check', { skip }, () => {
  for (const hostname of ['daniel-server', 'daniel-pi', 'work-laptop']) {
    assert.ok(!allow(hostname).some((e) => e.includes('homelab-takeover-check')), hostname);
  }
});

test('every host denies sudo and su', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server', 'daniel-pi', 'work-laptop']) {
    const deny = render(hostname).permissions.deny;
    assert.ok(deny.includes('Bash(sudo:*)'), `${hostname} denies sudo`);
    assert.ok(deny.includes('Bash(su:*)'), `${hostname} denies su`);
  }
});
