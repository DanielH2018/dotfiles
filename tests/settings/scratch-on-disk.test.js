// The Claude hosts keep scratchpads on disk, because /tmp there is a tmpfs. The path carries the
// uid, so it matches the directory the server repo's tmpfiles rule creates for that user.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const { REPO, srcPath } = require('../lib/paths');
const { skipUnless } = require('../lib/probe');

const skip = skipUnless('chezmoi');

function scratchDir(hostname, uid) {
  const out = execFileSync('chezmoi', [
    'execute-template', '--source', REPO, '--file', srcPath('.chezmoitemplates', 'settings.base.json'),
    '--override-data', JSON.stringify({ chezmoi: { hostname, uid, homeDir: '/home/ubuntu' } }),
  ], { encoding: 'utf8' });
  return JSON.parse(out).env.CLAUDE_CODE_TMPDIR;
}

test('each session user on a Claude host gets its own scratch directory on disk', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server']) {
    assert.strictEqual(scratchDir(hostname, '1000'), '/var/tmp/claude-scratch-1000', hostname);
    assert.strictEqual(scratchDir(hostname, '900'), '/var/tmp/claude-scratch-900', hostname);
  }
});

test('other machines keep the default scratch directory', { skip }, () => {
  for (const hostname of ['daniel-pi0', 'work-laptop']) {
    assert.strictEqual(scratchDir(hostname, '1000'), undefined, hostname);
  }
});
