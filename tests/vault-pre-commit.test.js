// The vault's pre-commit secret scan, run against content staged in a scratch repo.
//
// AWS key IDs match case-sensitively and every other pattern matches without case. The
// case-insensitive match once flagged four lines of the vault's minified Obsidian plugin
// bundles, where `asia` and 16 more letters occur as ordinary text.
//
// The fake secrets are assembled at runtime so that the repo's own gitleaks hook does not
// flag this file.
const { test } = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { skipUnless } = require('./lib/probe');
const { srcPath } = require('./lib/paths');

const HOOK = srcPath('private_dot_claude', 'vault-tooling', 'githooks', 'executable_pre-commit');
const skip = skipUnless('bash', 'git');

const PASSWORD = `password = ${'x'.repeat(24)}`;

// A scratch repo with an empty first commit, and the two calls every case makes on it.
function vault(t) {
  const repo = scratch(os.tmpdir(), 'vault-pre-commit-', t);
  const git = (...args) => spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t',
    '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', ...args],
  { cwd: repo, encoding: 'utf8' });
  git('init', '-q');
  const hook = (extra = {}) => {
    const env = { ...process.env, ...extra };
    if (!('VAULT_ALLOW_SECRET' in extra)) delete env.VAULT_ALLOW_SECRET;
    return spawnSync('bash', [HOOK], { cwd: repo, encoding: 'utf8', env });
  };
  const write = (name, content) => {
    fs.mkdirSync(path.dirname(path.join(repo, name)), { recursive: true });
    fs.writeFileSync(path.join(repo, name), content);
  };
  return { repo, git, hook, write };
}

function runHook(t, content) {
  const { git, hook, write } = vault(t);
  write('note.md', content);
  git('add', 'note.md');
  return hook();
}

// The hook with one external pattern, which only secrets-check.js reads.
function withPattern(t, patterns = JSON.stringify([{ name: 'ticket', re: 'TID_[0-9]{6}' }])) {
  const v = vault(t);
  v.write('.claude/scan-patterns.json', patterns);
  return v;
}

test('an uppercase AWS key ID is blocked', { skip }, (t) => {
  const r = runHook(t, `aws = ${'AKIA'}${'ABCDEFGHIJKLMNOP'}\n`);
  assert.strictEqual(r.status, 1, r.stderr);
  assert.match(r.stderr, /looks like it contains a secret/);
});

test('lowercase text shaped like a key ID is not blocked', { skip }, (t) => {
  const r = runHook(t, `var x="fant${'asia'}bcdefghijklmnopq";\n`);
  assert.strictEqual(r.status, 0, r.stderr);
});

test('the other patterns still match without case', { skip }, (t) => {
  const r = runHook(t, `PassWord = ${'x'.repeat(24)}\n`);
  assert.strictEqual(r.status, 1, r.stderr);
});

test('a note renamed and edited in one commit is scanned by both layers', { skip }, (t) => {
  const body = Array.from({ length: 400 }, (_, i) => `line ${i}\n`).join('');
  for (const added of [PASSWORD, 'TID_123456']) {
    const { git, hook, write } = withPattern(t);
    write('a.md', body);
    git('add', 'a.md');
    git('commit', '-qm', 'x');
    git('mv', 'a.md', 'b.md');
    write('b.md', `${body}${added}\n`);
    git('add', 'b.md');
    assert.match(git('diff', '--cached', '--name-status').stdout, /^R/);
    assert.strictEqual(hook().status, 1, added);
  }
});

test('a line with a character that is not UTF-8 is scanned', { skip }, (t) => {
  const r = runHook(t, Buffer.from(`${PASSWORD} # caf\xe9\n`, 'latin1'));
  assert.strictEqual(r.status, 1, r.stderr);
  assert.strictEqual(runHook(t, Buffer.from('caf\xe9\n', 'latin1')).status, 0);
});

test('the external patterns read a staged diff past 1 MiB', { skip }, (t) => {
  const { git, hook, write } = withPattern(t);
  write('plugin.js', `${'x'.repeat(99)}\n`.repeat(15000));
  git('add', 'plugin.js');
  assert.strictEqual(hook().status, 0);
  write('note.md', 'TID_123456\n');
  git('add', 'note.md');
  const r = hook();
  assert.strictEqual(r.status, 1, r.stderr);
  assert.match(r.stderr, /ticket/);
});

test('a scan that cannot run blocks the commit, unless overridden', { skip }, (t) => {
  // An index git cannot read fails the first layer.
  const broken = vault(t);
  fs.writeFileSync(path.join(broken.repo, '.git', 'index'), 'not an index');
  const r = broken.hook();
  assert.strictEqual(r.status, 1, r.stderr);
  assert.match(r.stderr, /could not run \(git diff\)/);
  assert.strictEqual(broken.hook({ VAULT_ALLOW_SECRET: '1' }).status, 0);
  // A pattern file that is not a JSON array fails the second.
  const { git, hook, write } = withPattern(t, '{bad json');
  write('note.md', 'text\n');
  git('add', 'note.md');
  assert.match(hook().stderr, /scan-patterns.json: invalid JSON/);
  assert.strictEqual(hook().status, 1);
  assert.strictEqual(hook({ VAULT_ALLOW_SECRET: '1' }).status, 0);
});
