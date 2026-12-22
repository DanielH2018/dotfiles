// A claude.ai connector can email someone or share a file in the operator's name. An ask rule
// prompts even in auto mode, so each tool that does either has one on every host.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');
const HOSTS = ['daniel-box', 'daniel-server', 'daniel-pi', 'work-laptop'];
const SENDS = {
  Gmail: ['forward', 'reply', 'send_message'],
  Google_Calendar: ['create_event', 'delete_event', 'respond_to_event', 'update_event'],
  Google_Drive: ['request_access', 'share_file'],
  Microsoft_365: ['outlook_create_event', 'outlook_delete_event', 'outlook_forward_mail',
    'outlook_respond_to_event', 'outlook_send_draft', 'outlook_send_mail', 'outlook_update_event'],
};

test('every host asks before a connector sends mail or shares a file', { skip }, () => {
  const rules = Object.entries(SENDS)
    .flatMap(([server, tools]) => tools.map((tool) => `mcp__claude_ai_${server}__${tool}`));
  for (const hostname of HOSTS) {
    const { ask } = JSON.parse(execFileSync('chezmoi', [
      '--source', SOURCE, 'execute-template',
      '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
    ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' })).permissions;
    assert.deepStrictEqual(rules.filter((rule) => !ask.includes(rule)), [], hostname);
  }
});
