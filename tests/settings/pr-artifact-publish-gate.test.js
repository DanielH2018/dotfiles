// `gh pr-artifact publish` uploads a report to a pull request's Artifacts tab, a store with no
// documented retention, visibility or sandboxing. Outside auto mode the ask rule gates it;
// classifyAllShell suspends Bash() rules in auto mode, so a soft_deny entry gates it there.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');
const HOSTS = ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop'];

function render(hostname) {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' }));
}

test('every host asks before gh pr-artifact publish', { skip }, () => {
  for (const hostname of HOSTS) {
    assert.ok(render(hostname).permissions.ask.includes('Bash(gh pr-artifact publish:*)'), hostname);
  }
});

test('every host soft-denies artifact publishing outside DanielH2018 in auto mode', { skip }, () => {
  for (const hostname of HOSTS) {
    const entries = render(hostname).autoMode.soft_deny
      .filter((e) => e.startsWith('Publishing a pull request artifact'));
    assert.strictEqual(entries.length, 1, hostname);
    for (const route of ['gh pr-artifact publish', '/pulls/{n}/artifacts/', 'DanielH2018']) {
      assert.ok(entries[0].includes(route), `${hostname}: ${route}`);
    }
  }
});
