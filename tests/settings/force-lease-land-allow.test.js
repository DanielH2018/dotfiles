// The 2026-11-01 auto-mode audit found the classifier refusing two force-with-lease pushes to
// fan-out branches and one `land.sh --arm-merge`. Neither the push nor the land.sh entry is
// host-gated: sessions on every host push branches and land PRs.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');
const HOSTS = ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop'];

function autoMode(hostname) {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' })).autoMode;
}

test('every host allows force-with-lease to a feature branch, never to master or main', { skip }, () => {
  for (const hostname of HOSTS) {
    const hits = autoMode(hostname).allow.filter((e) => e.startsWith('`git push --force-with-lease`'));
    assert.strictEqual(hits.length, 1, hostname);
    for (const excluded of ['`master`', '`main`', '`--force`', '`-f`']) {
      assert.ok(hits[0].includes(excluded), `${hostname}: ${excluded}`);
    }
  }
});

test('every host allows land.sh on the session\'s own PR, excluding another session\'s', { skip }, () => {
  for (const hostname of HOSTS) {
    const hits = autoMode(hostname).allow.filter((e) => e.startsWith('`./scripts/deploy_tools/land.sh --pr <n>`'));
    assert.strictEqual(hits.length, 1, hostname);
    assert.ok(hits[0].includes('does not cover another session\'s PR'), hostname);
  }
});

test('no auto-mode entry clears owed_run.py or a playbook listing, both deleted from the server repo', { skip }, () => {
  const { allow, soft_deny } = autoMode('daniel-box');
  assert.ok(!allow.some((e) => e.includes('owed_run.py') || e.includes('`--list-tasks`')));
  assert.ok(!soft_deny.some((e) => e.includes('owed_run.py')));
});
