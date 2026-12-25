// Where claude-guard's core decides, it does not read what `sed`, `uv run` or `cp` does. An
// allow rule for one would then run a call that nobody reviews, outside auto mode.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const PERMISSIONS = srcPath('.chezmoitemplates', 'settings.permissions.json');
const RUNS_OR_WRITES_ANYTHING = new RegExp('^Bash\\((?:'
  + '(?:sed|awk|yq|tee|cp|mv|ln|man|less|more|just|pytest|ruff|mypy|eslint)\\b'
  + '|uv run|poetry run|gh run download|(?:npm|pnpm|yarn) (?:run|test)|python3? -'
  + '|(?:cargo|go) (?:build|check|test|fmt|clippy|vet|mod)|\\S*(?:gradle|mvn))');

function broadRules(hostname) {
  const out = execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(PERMISSIONS, 'utf8'), encoding: 'utf8' });
  return JSON.parse(out).allow.filter((rule) => RUNS_OR_WRITES_ANYTHING.test(rule));
}

test('no allow rule runs or writes anything where the core decides', { skip }, () => {
  for (const hostname of ['daniel-box', 'daniel-server']) {
    assert.deepStrictEqual(broadRules(hostname), [], hostname);
  }
});

test('the broad allow rules stay where deny.py decides', { skip }, () => {
  const found = broadRules('work-laptop');
  for (const rule of ['Bash(uv run:*)', 'Bash(sed:*)', 'Bash(cp:*)']) {
    assert.ok(found.includes(rule), rule);
  }
});
