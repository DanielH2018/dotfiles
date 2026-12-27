// classifyAllShell suspends the Bash(rootq:*) allow rule in auto mode, so the classifier needs
// an autoMode.allow entry to read rootq as routine (#1050). The shim is installed on daniel-box
// and daniel-server, and a session reaches either over ssh, so the entry is not host-gated.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');

function render(hostname) {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' }));
}

test('every host allows rootq in auto mode and keeps its sudo test seam out', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop']) {
    const entries = render(hostname).autoMode.allow.filter((e) => e.startsWith('`rootq …`'));
    assert.strictEqual(entries.length, 1, hostname);
    assert.ok(entries[0].includes('HOMELAB_ROOTQ_SUDO'), hostname);
    assert.ok(entries[0].includes('homelab-rootq'), hostname);
  }
});

test('every host denies sudo and su', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop']) {
    const deny = render(hostname).permissions.deny;
    assert.ok(deny.includes('Bash(sudo:*)'), `${hostname} denies sudo`);
    assert.ok(deny.includes('Bash(su:*)'), `${hostname} denies su`);
  }
});
