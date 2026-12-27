// An ask rule prompts even in auto mode. On daniel-box and daniel-server the classifier decides
// `rm`, `rmdir` and `node -e`, so those two hosts carry no ask rule for them; every other host asks.
// The literal root and home deletes stay denied everywhere.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');
const RULES = ['Bash(rm:*)', 'Bash(rmdir:*)', 'Bash(node -e:*)'];

function permissions(hostname) {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' })).permissions;
}

test('the classifier decides rm and node -e on daniel-box and daniel-server, and other hosts ask', { skip }, () => {
  const asks = (hostname) => RULES.filter((r) => permissions(hostname).ask.includes(r));
  for (const hostname of ['daniel-box', 'daniel-server']) assert.deepStrictEqual(asks(hostname), [], hostname);
  for (const hostname of ['daniel-pi0', 'work-laptop']) assert.deepStrictEqual(asks(hostname), RULES, hostname);
});

test('no host allows rm outright, and every host denies deleting root or home', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop']) {
    const { allow, deny } = permissions(hostname);
    assert.deepStrictEqual(allow.filter((r) => /^Bash\(rm(dir)?\b/.test(r)), [], hostname);
    for (const rule of ['Bash(rm -rf /)', 'Bash(rm -rf ~)']) assert.ok(deny.includes(rule), `${hostname}: ${rule}`);
  }
});
