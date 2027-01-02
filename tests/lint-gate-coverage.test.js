// The lint gates only gate files they can SEE, and twice now they have silently
// stopped seeing one.
//
// The hooks classify by `types`/`types_or`, which identifies a file by extension
// or — failing that — by shebang, and only when the file is executable. So an
// extensionless script drops out of its gate the moment it loses the +x bit in
// git. Nothing announces it: chezmoi's executable_ prefix sets the DEPLOYED mode,
// so a 100644 source still lands as 0755 in ~/.local/bin and the script runs fine.
//
// executable_jsonq sat at 100644 and was never ruff-checked. Fifteen shell scripts
// were invisible to shellcheck the same way — which is how
// a malformed `shellcheck` directive reached main in #179 with a green gate.
//
// This file asserts that every extensionless script has the bit.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const { repoPath } = require('./lib/paths');

const SHEBANG = /^#!.*\b(bash|zsh|ksh|dash|sh|python[0-9.]*|node)\b/;

function firstLine(file) {
  try {
    return fs.readFileSync(repoPath(file), 'utf8').split('\n', 1)[0];
  } catch {
    return '';
  }
}

test('every extensionless script is executable in git, or its linter cannot see it', () => {
  const scripts = execFileSync('git', ['ls-files', '-s'], { cwd: repoPath(), encoding: 'utf8' })
    .split('\n')
    .filter(Boolean)
    .map((line) => ({ mode: line.split(' ')[0], file: line.split('\t')[1] }))
    .filter(({ file }) => !path.basename(file).includes('.') && SHEBANG.test(firstLine(file)));
  assert.ok(scripts.length > 10, `expected to find the repo's scripts, saw ${scripts.length}`);
  assert.deepStrictEqual(scripts.filter((s) => s.mode !== '100755').map((s) => s.file), [],
    'these carry a shebang but are not executable in git, so shellcheck/ruff/oxlint skip '
    + 'them entirely. Fix with: git update-index --chmod=+x <file>');
});
