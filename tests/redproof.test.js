// Regression guard for home/dot_local/bin/executable_redproof.
// redproof's promise is a red proof that never touches the checkout: the copy carries the
// checkout's uncommitted and untracked changes, puts the named paths back at REF, and is gone
// afterwards. Each test builds a real repo where `mod.py` changed after the first commit and
// an untracked `check.py` asserts the new behaviour.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { skipUnless } = require('./lib/probe');
const { srcPath } = require('./lib/paths');

const TOOL = srcPath('dot_local', 'bin', 'executable_redproof');
const skip = skipUnless('git', 'python3');

const git = (cwd, ...args) => execFileSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });

function repo(t) {
  const dir = scratch(os.tmpdir(), 'redproof-', t);
  git(dir, 'init', '-q', '-b', 'main');
  git(dir, 'config', 'user.email', 'a@b.c');
  git(dir, 'config', 'user.name', 'a');
  fs.mkdirSync(path.join(dir, 'sub'));
  fs.writeFileSync(path.join(dir, 'mod.py'), 'def f():\n    return 1\n');
  fs.writeFileSync(path.join(dir, 'README'), 'readme\n');
  git(dir, 'add', '.');
  git(dir, 'commit', '-q', '-m', 'one');
  const base = git(dir, 'rev-parse', 'HEAD').trim();
  fs.writeFileSync(path.join(dir, 'mod.py'), 'def f():\n    return 2\n');
  fs.writeFileSync(path.join(dir, 'check.py'), 'import sys\nsys.path.insert(0, ".")\nfrom mod import f\nassert f() == 2\n');
  return { dir, base };
}

const run = (cwd, args) => spawnSync('python3', ['-I', TOOL, ...args], { cwd, encoding: 'utf8' });
const state = (dir) => [git(dir, 'status', '--porcelain'), fs.readFileSync(path.join(dir, 'mod.py'), 'utf8')];

test('a check that fails at the base is RED, and the checkout is left exactly as it was', { skip }, (t) => {
  const { dir, base } = repo(t);
  const before = state(dir);
  const r = run(dir, [base, 'mod.py', '--', 'python3', 'check.py']);
  assert.strictEqual(r.status, 0, r.stdout + r.stderr);
  const [reminder, verdict] = r.stdout.trim().split('\n').slice(-2);
  assert.match(reminder, /^redproof: check .*package install/);
  assert.match(verdict, /^redproof: RED: the command exited 1 with mod\.py at /);
  assert.deepStrictEqual(state(dir), before);
  assert.strictEqual(git(dir, 'worktree', 'list').trim().split('\n').length, 1);
});

test('an uncommitted change to a file git shows through a textconv driver is copied', { skip }, (t) => {
  const { dir, base } = repo(t);
  git(dir, 'config', 'diff.upper.textconv', 'tr a-z A-Z <');
  fs.writeFileSync(path.join(dir, '.gitattributes'), 'mod.py diff=upper\n');
  const r = run(dir, [base, 'README', '--', 'python3', 'check.py']);
  assert.match(r.stdout, /redproof: NOT RED/, r.stdout + r.stderr);
});

test('a runner that exits with a no-verdict code is NOT RUN, never RED', { skip }, (t) => {
  const { dir, base } = repo(t);
  for (const [command, code] of [
    [['sh', '-c', 'no-such-runner'], 127],
    [['python3', '-c', 'raise SystemExit(2)'], 2],
    [['sh', '-c', 'exit 124'], 124],
    [['sh', '-c', 'exit 137'], 137],
    [['sh', '-c', 'exit 143'], 143],
    [['sh', '-c', 'kill -KILL $$'], -9],
    [['sh', '-c', 'kill -TERM $$'], -15],
  ]) {
    const r = run(dir, [base, 'mod.py', '--', ...command]);
    assert.strictEqual(r.status, 4, r.stdout + r.stderr);
    assert.doesNotMatch(r.stdout, /redproof: RED/);
    assert.match(r.stdout, new RegExp(`redproof: NOT RUN: the command exited ${code}, `));
  }
  // A test that crashes has failed.
  assert.match(run(dir, [base, 'mod.py', '--', 'sh', '-c', 'kill -SEGV $$']).stdout, /redproof: RED: the command exited -11 /);
});

test('a check that still passes at the base is NOT RED', { skip }, (t) => {
  const { dir, base } = repo(t);
  const r = run(dir, [base, 'README', '--', 'python3', 'check.py']);
  assert.strictEqual(r.status, 1, r.stdout + r.stderr);
  assert.match(r.stdout, /redproof: NOT RED: the command passed with README at /);
});

test('a path the base lacks is deleted in the copy, and a subdirectory cwd is kept', { skip }, (t) => {
  const { dir, base } = repo(t);
  fs.writeFileSync(path.join(dir, 'sub', 'new.py'), 'X = 1\n');
  const probe = 'import os; print(os.path.basename(os.getcwd())); assert not os.path.exists("new.py")';
  const r = run(path.join(dir, 'sub'), [base, 'new.py', '--', 'python3', '-c', probe]);
  assert.strictEqual(r.status, 1, r.stdout + r.stderr);
  assert.match(r.stdout, /^sub$/m);
  assert.ok(fs.existsSync(path.join(dir, 'sub', 'new.py')));
});

test('a directory goes back to exactly the files it held at the base', { skip }, (t) => {
  const { dir } = repo(t);
  const pkg = path.join(dir, 'pkg');
  fs.mkdirSync(pkg);
  fs.writeFileSync(path.join(pkg, 'old.py'), 'X = 1\n');
  git(dir, 'add', 'pkg');
  git(dir, 'commit', '-q', '-m', 'the base');
  const ref = git(dir, 'rev-parse', 'HEAD').trim();
  fs.writeFileSync(path.join(pkg, 'committed.py'), 'X = 2\n');
  git(dir, 'add', 'pkg');
  git(dir, 'commit', '-q', '-m', 'an addition');
  fs.writeFileSync(path.join(pkg, 'untracked.py'), 'X = 3\n');
  const r = run(dir, [ref, 'pkg', '--', 'sh', '-c', 'echo "disk=$(ls pkg | tr "\\n" ,)"; echo "index=$(git ls-files pkg | tr "\\n" ,)"']);
  assert.match(r.stdout, /^disk=old\.py,$/m, r.stdout + r.stderr);
  assert.match(r.stdout, /^index=pkg\/old\.py,$/m);
  assert.ok(fs.existsSync(path.join(pkg, 'untracked.py')));
});

test('the command runs with uv pointed at a scratch venv, away from the caller\'s', { skip }, (t) => {
  const { dir, base } = repo(t);
  const probe = 'import os, sys; print("UVENV=" + os.environ["UV_PROJECT_ENVIRONMENT"]); sys.exit(1)';
  const r = run(dir, [base, 'README', '--', 'python3', '-c', probe]);
  const venv = /^UVENV=(.+)$/m.exec(r.stdout)[1];
  assert.match(path.basename(path.dirname(venv)), /^redproof-/);
  assert.ok(!venv.startsWith(dir));
  assert.ok(!fs.existsSync(venv));
});

test('the copy and its venv live under /var/tmp, on disk rather than the /tmp tmpfs', { skip }, (t) => {
  const { dir, base } = repo(t);
  const probe = 'import os, sys; print("UVENV=" + os.environ["UV_PROJECT_ENVIRONMENT"]); sys.exit(1)';
  const r = run(dir, [base, 'README', '--', 'python3', '-c', probe]);
  const venv = /^UVENV=(.+)$/m.exec(r.stdout)[1];
  assert.strictEqual(path.dirname(path.dirname(venv)), '/var/tmp');
});

test('an unwritable /var/tmp falls back to the default temp root instead of crashing', { skip }, (t) => {
  const { dir, base } = repo(t);
  const shim = path.join(scratch(os.tmpdir(), 'redproof-shim-', t), 'shim.py');
  fs.writeFileSync(shim, [
    'import runpy, sys, tempfile',
    'real = tempfile.mkdtemp',
    'def deny(*a, **kw):',
    '    if kw.get("dir") == "/var/tmp":',
    '        raise PermissionError(13, "denied")',
    '    return real(*a, **kw)',
    'tempfile.mkdtemp = deny',
    'sys.argv = [sys.argv[1]] + sys.argv[2:]',
    'runpy.run_path(sys.argv[0], run_name="__main__")',
    '',
  ].join('\n'));
  const probe = 'import os, sys; print("UVENV=" + os.environ["UV_PROJECT_ENVIRONMENT"]); sys.exit(1)';
  const r = spawnSync('python3', ['-I', shim, TOOL, base, 'README', '--', 'python3', '-c', probe], { cwd: dir, encoding: 'utf8' });
  assert.match(r.stdout, /redproof: RED: /, r.stdout + r.stderr);
  const venv = /^UVENV=(.+)$/m.exec(r.stdout)[1];
  assert.notStrictEqual(path.dirname(path.dirname(venv)), '/var/tmp');
});

test('a usage error or a ref that is no commit runs nothing', { skip }, (t) => {
  const { dir, base } = repo(t);
  for (const args of [[base, 'mod.py', 'python3'], [base, '--', 'true'], [base, 'mod.py', '--'],
    [base, '-x', 'mod.py', '--', 'true'], [base, 'mod.py', '--', 'redproof', base, 'x', '--', 'true']]) {
    assert.strictEqual(run(dir, args).status, 2, JSON.stringify(args));
  }
  assert.strictEqual(run(dir, ['no-such-ref', 'mod.py', '--', 'true']).status, 3);
  assert.strictEqual(git(dir, 'worktree', 'list').trim().split('\n').length, 1);
});

test('the repository root as a PATH is refused by name, from the root or a subdirectory', { skip }, (t) => {
  const { dir, base } = repo(t);
  for (const [cwd, root] of [[dir, '.'], [path.join(dir, 'sub'), '..'], [dir, dir]]) {
    const r = run(cwd, [base, root, '--', 'true']);
    assert.strictEqual(r.status, 2, r.stdout + r.stderr);
    assert.match(r.stderr, /repository root/);
  }
});

test('a PATH that is .git or inside it is refused, so the copy stays a git checkout', { skip }, (t) => {
  const { dir, base } = repo(t);
  for (const [cwd, inside] of [[dir, '.git'], [dir, '.git/HEAD'], [path.join(dir, 'sub'), '../.git']]) {
    const r = run(cwd, [base, inside, '--', 'git', 'rev-parse']);
    assert.strictEqual(r.status, 2, r.stdout + r.stderr);
    assert.match(r.stderr, /inside \.git/);
  }
});

test('a caller directory the base lacks is named as the problem, not the command', { skip }, (t) => {
  const { dir, base } = repo(t);
  const fresh = path.join(dir, 'fresh', 'deep');
  fs.mkdirSync(fresh, { recursive: true });
  fs.writeFileSync(path.join(fresh, 'new.py'), 'X = 1\n');
  for (const removed of ['.', '..']) {
    const r = run(fresh, [base, removed, '--', 'true']);
    assert.strictEqual(r.status, 3, r.stdout + r.stderr);
    assert.match(r.stderr, /^redproof: fresh\/deep does not exist at /);
  }
});
