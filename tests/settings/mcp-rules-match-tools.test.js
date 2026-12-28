// On every host, each mcp__ rule in the rendered permissions names a tool its server exposes, and
// every write tool prompts unless bin/lib/mcp-tools.json gives the reason it does not. An ask rule
// prompts even in auto mode.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath, repoPath } = require('../lib/paths');
const { checkMcpRules } = require('../../bin/config-lint');

const skip = skipUnless('chezmoi');
const HOSTS = ['daniel-box', 'daniel-server', 'daniel-pi0', 'work-laptop'];

const permissionsOn = (hostname) => JSON.parse(execFileSync('chezmoi', [
  '--source', SOURCE, 'execute-template',
  '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
], { input: fs.readFileSync(srcPath('.chezmoitemplates', 'settings.base.json'), 'utf8'), encoding: 'utf8' })).permissions;

test('the mcp__ permission rules match bin/lib/mcp-tools.json on every host', { skip }, () => {
  const tools = JSON.parse(fs.readFileSync(repoPath('bin', 'lib', 'mcp-tools.json'), 'utf8'));
  for (const hostname of HOSTS) {
    const permissions = permissionsOn(hostname);
    for (const server of ['gitguardian', 'claude_ai_Gmail', 'terminal']) {
      assert.ok(permissions.ask.some((r) => r.startsWith(`mcp__${server}__`)), `${hostname} rendered ${server}'s ask rules`);
    }
    assert.deepStrictEqual(checkMcpRules(permissions, tools), [], hostname);
  }
});

test('every host asks before work starts in the cloud, and only then', { skip }, () => {
  for (const hostname of HOSTS) {
    const rules = permissionsOn(hostname).ask
      .filter((r) => /^(RemoteTrigger|mcp__ccd_session__|Bash\(claude )/.test(r));
    assert.deepStrictEqual(rules.sort(), [
      'Bash(claude --cloud:*)',
      'Bash(claude --cloud=*)',
      'RemoteTrigger(action:create)',
      'RemoteTrigger(action:create_webhook_trigger)',
      'RemoteTrigger(action:run)',
      'RemoteTrigger(action:update)',
      'mcp__ccd_session__start_session(target:cloud)',
    ], hostname);
  }
});
