// home/dot_local/bin/executable_pyright-langserver picks which language server the pyright-lsp
// plugin runs. Each case runs the real script against a scratch git repository and fake
// pyright-langserver and uvx binaries that print what they were started with.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');
const { run } = require('./lib/run');

const TOOL = srcPath('dot_local', 'bin', 'executable_pyright-langserver');
const DIR = scratch(os.tmpdir(), 'pyright-langserver-');

function fake(file, label) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `#!/bin/sh\necho "${label} $* PATH=\${PATH%%:*} VIRTUAL_ENV=\${VIRTUAL_ENV:-}"\n`);
  fs.chmodSync(file, 0o755);
}

function git(cwd, ...args) {
  const r = run('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...args], { cwd });
  assert.strictEqual(r.code, 0, r.stderr);
}

const BIN = path.join(DIR, 'bin');
fake(path.join(BIN, 'uvx'), 'uvx');
const env = { ...process.env, PATH: `${BIN}:${process.env.PATH}` };

test('a worktree runs its main tree venv server with the venv first on PATH', (t) => {
  const repo = scratch(DIR, 'repo-', t);
  git(repo, 'init', '-q');
  git(repo, 'commit', '-q', '--allow-empty', '-m', 'init');
  const venv = path.join(repo, '.venv');
  fake(path.join(venv, 'bin', 'pyright-langserver'), 'venv');
  const tree = path.join(repo, 'wt');
  git(repo, 'worktree', 'add', '-q', tree);

  const r = run('bash', [TOOL, '--stdio'], { cwd: tree, env });

  assert.strictEqual(r.code, 0, r.stderr);
  assert.strictEqual(r.stdout.trim(),
    `venv --stdio PATH=${path.join(venv, 'bin')} VIRTUAL_ENV=${venv}`);
});

test('outside a checkout with a venv it runs the release through uvx', (t) => {
  const plain = scratch(DIR, 'plain-', t);

  const r = run('bash', [TOOL, '--stdio'], { cwd: plain, env });

  assert.strictEqual(r.code, 0, r.stderr);
  assert.match(r.stdout, /^uvx --from pyright\[nodejs\] pyright-langserver --stdio /);
});
