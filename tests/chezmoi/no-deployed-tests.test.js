// Test files run from the repo, so none of them may deploy into $HOME. home/.chezmoiignore
// excludes the usual names; this fails for a file those patterns miss.
//
// `--source <this tree>/home`, not a bare `chezmoi managed`: `.chezmoi.sourceDir` resolves to
// the primary checkout, so from a worktree a bare call would report another tree's files.
const { test } = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('../lib/tmp');
const { skipUnless } = require('../lib/probe');
const { srcPath } = require('../lib/paths');
const { dataConfig } = require('../lib/render');

const PATTERN = /test|fixture/i;
const HYGIENE_SKILL = '.claude/skills/test-scenario-hygiene';

const skip = skipUnless('chezmoi');

// The profile and the hostname are pinned because both gate paths, and only `--override-data`
// can replace a `.chezmoi.*` key. daniel-box is the host that renders the host-gated externals.
// `--exclude remove`: chezmoi lists a .chezmoiremove entry as managed while its target exists.
function deployedTests(source = srcPath()) {
  const r = spawnSync('chezmoi', [
    '--config', dataConfig({ profile: 'workstation' }),
    '--override-data', JSON.stringify({ chezmoi: { hostname: 'daniel-box' } }),
    'managed', '--source', source, '--exclude', 'remove,scripts',
  ], { encoding: 'utf8' });
  assert.strictEqual(r.status, 0, `chezmoi managed failed: ${r.stderr}`);
  return r.stdout.split('\n').filter((l) => PATTERN.test(l) && !l.startsWith(HYGIENE_SKILL));
}

test('no test file or fixture deploys into the home directory', { skip }, () => {
  assert.deepStrictEqual(deployedTests(), [], 'exclude these in home/.chezmoiignore');
});

// The probe goes into a copy: other test files render from this checkout in parallel.
test('a test file the ignore patterns miss is reported', { skip }, () => {
  const copy = path.join(scratch(os.tmpdir(), 'deployed-tests-'), 'home');
  fs.cpSync(srcPath(), copy, { recursive: true });
  fs.writeFileSync(path.join(copy, 'private_dot_claude', 'probe-fixture.json'), '{}\n');
  assert.deepStrictEqual(deployedTests(copy), ['.claude/probe-fixture.json']);
});
