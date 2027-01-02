// Wires the repo's Python test suites into `node --test`, in the two shapes it
// has: standalone files runnable as `python3 test_x.py`, and pytest projects
// that need their own dependencies. Deterministic; skips cleanly when the
// runner it needs is absent.
const { test, describe } = require('node:test');
const assert = require('node:assert');
const { execFile, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { promisify } = require('node:util');
const { skipUnless } = require('./lib/probe');
const { REPO, srcPath } = require('./lib/paths');

const skip = skipUnless('python3');

const skipPytest = skipUnless('uv');

const VAULT_TOOLING = srcPath('private_dot_claude', 'vault-tooling');
const SHARE = srcPath('dot_local', 'share');

// The standalone suites are derived, not listed. A hand-kept list here skipped whatever it
// omitted, silently: nine hooks/test_*.py files were never on it, and one of them had gone
// red on main without anything noticing. The same way .githooks/pre-push and
// bin/sweep-test-tmp find their inputs, this asks git for every tracked test_*.py and takes
// away what is provably not a standalone suite:
//
//   - a file inside a pytest project, i.e. with a pyproject.toml in an ancestor directory
//     below the repo root: those run under PYTEST_PROJECTS below, with their own deps;
//   - a file beside a run.py: a directory that ships its own runner is one suite, run by
//     whoever runs the runner (tests/tq by tests/tq-digest.test.js);
//   - a file carrying the opt-out marker, a comment line starting `# python-suites: skip`.
//
// The marker is the only way out that is a decision rather than a fact of the tree, so it
// carries its reason on the same line and the file it sits in is the only place it lives.
// It exists because a derived list runs a Python file its author never meant as a
// node-driven suite: a script that satisfies neither contract below fails here for that
// reason, not for a failing test. A file is opted out to say why it is not wired, never to
// hide a red suite -- that one gets an issue, and the marker names it. No tracked file
// carries it: the nine hooks/ suites did, until #545 gave them a count line.
const OPT_OUT = /^# python-suites: skip\b/m;

function standaloneSuites() {
  const tracked = execFileSync('git', ['ls-files', 'test_*.py', '*/test_*.py'], { cwd: REPO, encoding: 'utf8' })
    .split('\n').filter(Boolean);
  const inPytestProject = (rel) => {
    for (let dir = path.dirname(rel); dir !== '.' && dir !== ''; dir = path.dirname(dir)) {
      if (fs.existsSync(path.join(REPO, dir, 'pyproject.toml'))) return true;
    }
    return false;
  };
  return tracked.filter((rel) => !inPytestProject(rel)
    && !fs.existsSync(path.join(REPO, path.dirname(rel), 'run.py'))
    && !OPT_OUT.test(fs.readFileSync(path.join(REPO, rel), 'utf8')));
}

const SUITES = standaloneSuites();

// A derivation that finds nothing passes for free. The floor is a named member, so the
// failure says which file went missing rather than that a count moved.
test('the derived standalone suite list is not empty and holds a known member', () => {
  assert.ok(SUITES.length >= 8, `expected at least the eight hooks suites, derived ${SUITES.length}: ${SUITES.join(', ')}`);
  assert.ok(SUITES.some((rel) => rel.endsWith('/hooks/test_prune_worktrees.py')), 'hooks/test_prune_worktrees.py is a standalone suite and must be derived');
  assert.ok(!SUITES.some((rel) => rel.startsWith('tests/tq/')), 'tests/tq is one unittest suite under run.py, not standalone files');
  assert.ok(!SUITES.some((rel) => rel.includes('claude-guard/') || rel.includes('claude-worktree/')), 'a pytest project\'s tests are not standalone suites');
});

// A suite names what it cannot run on this platform with `SKIP <n> <reason>` (n checks)
// or `SKIP <reason>` (one test); the count is credited against its declared total.
function countSkips(stdout) {
  return stdout
    .split(/\r?\n/)
    .map((line) => /^SKIP (?:(\d+) )?\S/.exec(line))
    .filter(Boolean)
    .reduce((sum, m) => sum + (m[1] ? Number(m[1]) : 1), 0);
}

test('a SKIP line credits its stated count, or one test when it states none', () => {
  assert.strictEqual(countSkips('ok  a\nSKIP 6 live-process checks: no /proc\nOK 1\n'), 6);
  assert.strictEqual(countSkips('SKIP test_x: needs POSIX paths\r\nSKIP test_y: same\r\n'), 2);
  assert.strictEqual(countSkips('ok  SKIP is not a skip mid-line\n  SKIP 3 indented\nOK 1\n'), 0);
});

test('the opt-out marker excludes a file, and its absence includes one', () => {
  assert.match('#!/usr/bin/env python3\n# python-suites: skip -- reports all passed, no count line\n', OPT_OUT);
  assert.doesNotMatch('#!/usr/bin/env python3\n"""python-suites: skip is only a marker as a comment."""\n', OPT_OUT);
  // `git grep -l` exits 1 on no match, which is the expected state of the tree.
  let optedOut = [];
  try {
    optedOut = execFileSync('git', ['grep', '-l', '^# python-suites: skip', '--', '*.py'], { cwd: REPO, encoding: 'utf8', stdio: 'pipe' })
      .split('\n').filter(Boolean);
  } catch (err) {
    if (err.status !== 1) throw err;
  }
  for (const rel of optedOut) assert.ok(!SUITES.includes(rel), `${rel} carries the marker and must not be derived`);
});

// `python3 test_x.py` exits 0 whether it ran every test, some of them, or none
// at all, so an exit code cannot tell a green suite from an empty one. Each
// suite therefore reports how many tests it ran on an `OK N` line, and this
// counts how many it declares; the two disagreeing is the signal. Two shapes
// declare a test:
//
//   - module-level `test_*` functions, run by a `__main__` globals() scan
//     (memory-consolidation's test_memory_survey.py);
//   - `check(name, condition)` calls, one printed `ok  `/`FAIL` line each,
//     counted by the helper itself (the hooks suites). The helper lives in
//     hooks/_testkit.py and is imported by name, `from _testkit import check`,
//     so a call site stays a bare `check(...)` for the count below. A check inside a loop
//     runs once per iteration, so for this shape the call-site count is a
//     floor, not an equality -- ran below it means a block of checks was never
//     reached, which is the failure the count exists to catch.
//
// Parsed, not imported: importing executes module-level code, and would still
// not fire the __main__ runner, so it would say nothing about what ran. Only
// module-level defs are counted, to match what the runner's globals() scan can
// see — a def nested inside another function is invisible to both.
const DECLARED_TESTS = `
import ast, json, sys

tree = ast.parse(open(sys.argv[1], encoding="utf-8").read())
sync, coroutines = [], []
for node in tree.body:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    if not node.name.startswith("test_"):
        continue
    if isinstance(node, ast.AsyncFunctionDef):
        coroutines.append(node.name)
    else:
        sync.append(node.name)
has_check = any(
    (isinstance(n, ast.FunctionDef) and n.name == "check")
    or (isinstance(n, ast.ImportFrom) and any((a.asname or a.name) == "check" for a in n.names))
    for n in tree.body
)
checks = sum(
    1 for n in ast.walk(tree)
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "check"
)
print(json.dumps({"sync": sync, "coroutines": coroutines, "has_check": has_check, "checks": checks}))
`;

for (const rel of SUITES) {
  const name = path.basename(rel);
  test(`python: ${name}`, { skip }, () => {
    const file = path.join(REPO, rel);
    const declared = JSON.parse(
      execFileSync('python3', ['-c', DECLARED_TESTS, file], { encoding: 'utf8' }),
    );

    const checkStyle = declared.sync.length === 0 && declared.has_check;
    if (checkStyle) {
      assert.ok(declared.checks > 0, `${name} defines check() but never calls it`);
    } else {
      assert.ok(declared.sync.length > 0, `${name} declares no module-level test_* functions and no check() helper`);
    }
    // A globals() scan filtering on callable() calls an `async def` happily,
    // gets a coroutine back, and never runs the body. The counts still agree,
    // so the comparison below is blind to it.
    assert.deepStrictEqual(
      declared.coroutines,
      [],
      `${name}: async test_* is called but never awaited, so its body never runs: ` +
        declared.coroutines.join(', '),
    );

    let stdout;
    try {
      stdout = execFileSync('python3', [file], { encoding: 'utf8', stdio: 'pipe' });
    } catch (err) {
      // Without this a red suite fails as `Command failed: python3 ...`, naming the
      // file and nothing else; the suite's own output names the check.
      const output = [err.stdout, err.stderr].filter(Boolean).join('').trim();
      throw new Error(`${name} exited ${err.status}\n${output}`);
    }
    const reported = /^OK (\d+)$/m.exec(stdout);
    assert.ok(
      reported,
      `${name} exited 0 without reporting a test count — a suite wired in here needs a ` +
        '__main__ runner ending in `print(f"OK {ran}")`, or it passes without running anything',
    );
    // Linux may not skip: CI runs there, so it is where every declared test is proven to
    // run. macOS has no /proc and Windows no fcntl.
    const skipped = countSkips(stdout);
    assert.ok(
      skipped === 0 || process.platform !== 'linux',
      `${name} printed SKIP lines on Linux — every check must run where CI proves it`,
    );
    if (checkStyle) {
      const okLines = stdout.split('\n').filter((line) => line.startsWith('ok  ')).length;
      assert.strictEqual(
        Number(reported[1]),
        okLines,
        `${name} reports OK ${reported[1]} but printed ${okLines} ok lines — the count line ` +
          'and the check() helper have come apart',
      );
      assert.ok(
        Number(reported[1]) + skipped >= declared.checks,
        `${name} ran ${reported[1]} checks (${skipped} skipped) against ${declared.checks} check() call sites — ` +
          'a block of checks was never reached',
      );
    } else {
      assert.strictEqual(
        Number(reported[1]) + skipped,
        declared.sync.length,
        `${name} ran ${reported[1]} (${skipped} skipped) of its ${declared.sync.length} declared tests ` +
          `(${declared.sync.join(', ')}) — a test below the __main__ block is not in globals() ` +
          'when the scan runs, and a hand-listed runner skips whatever the list omits',
      );
    }
  });
}

// These two rely on pytest fixtures and have no __main__ runner, so
// `python3 test_x.py` collects nothing and exits 0 — a false pass, which is why
// they went unwired rather than being wired the cheap way. Adding them to
// SUITES now fails on the missing count line instead of passing quietly, but
// they still need a real pytest run, which is what follows.
//
// Run through `uv run --no-project`, which resolves each project's deps into a
// cached ephemeral environment. Deliberately not `uv sync`: that writes a .venv
// into the chezmoi *source* tree, which a global gitignore hides from
// `git status` while chezmoi still deploys every file in it. `--no-project` and
// `-p no:cacheprovider` between them leave nothing behind to deploy.
//
// Needs the network only until uv's cache is warm, so this is the one part of
// the suite that is not offline on a cold machine.
const PYTEST_PROJECTS = [
  // config-map declares no runtime deps and sets pythonpath itself.
  { root: VAULT_TOOLING, dir: 'config-map', deps: ['pytest>=8.0'], env: {} },
  // vault-index needs duckdb, but not its other dependency: fastembed is
  // imported lazily inside embedder.py, and the suite substitutes a fake
  // embedder, so pulling ~200MB of onnxruntime in would buy nothing. It sets no
  // pythonpath of its own, hence PYTHONPATH here.
  { root: VAULT_TOOLING, dir: 'vault-index', deps: ['pytest>=8.0', 'duckdb>=1.1.0'], env: { PYTHONPATH: '.' } },
  // claude-guard is 3.15-only by design (spec: docs/specs/2026-09-06-claude-guard-design.md),
  // so it names its interpreter; uv fetches a managed 3.15 on a cold machine.
  { root: SHARE, dir: 'claude-guard', deps: ['pytest>=8.0', 'hypothesis>=6.170', 'pytest-xdist>=3.6'], env: { PYTHONPATH: '.' }, python: '3.15', args: ['-n', '4'] },
  // cc-wait runs under the same managed 3.15 (spec: docs/specs/2026-10-04-cc-wait-design.md).
  { root: SHARE, dir: 'cc-wait', deps: ['pytest>=8.0'], env: { PYTHONPATH: '.' }, python: '3.15' },
  // The artifact server runs under the managed 3.15 on a workstation and the image's 3.15 in
  // the pod.
  { root: srcPath('private_dot_claude', 'hooks'), dir: 'artifact-server', deps: ['pytest>=8.0'], env: {}, python: '3.15' },
  // claude-worktree names no interpreter. The prune-worktrees.py hook runs it under the
  // managed 3.15 (hooks/lib/run-python.sh), but falls back to the system python3 on a host
  // without one, so its floor stays 3.10, not the root's 3.9.
  { root: SHARE, dir: 'claude-worktree', deps: ['pytest>=8.0'], env: { PYTHONPATH: '.' } },
];

// Concurrent, because one after another they took most of the gate's wall time.
describe('pytest projects', { concurrency: true }, () => {
  for (const project of PYTEST_PROJECTS) {
    test(`pytest: ${project.dir}`, { skip: skipPytest }, async () => {
      const withFlags = project.deps.flatMap((dep) => ['--with', dep]);
      const pythonFlags = project.python ? ['--python', project.python] : [];
      try {
        await promisify(execFile)('uv', ['run', '--no-project', ...pythonFlags, ...withFlags, 'pytest', '-p', 'no:cacheprovider', '-q', ...(project.args || [])], {
          cwd: path.join(project.root, project.dir),
          env: { ...process.env, ...project.env },
          maxBuffer: 1 << 28,
        });
      } catch (err) {
        // Without the captured report the failure names the project and nothing else.
        const output = [err.stdout, err.stderr].filter(Boolean).join('').trim();
        throw new Error(`pytest failed in ${project.dir}\n${output || err}`);
      }
    });
  }
});

// The core's stages end each `match` in `assert_never`, which only a type checker reads: a new
// word or effect that a stage forgot is an error here and nothing at run time.
test('ty: claude_guard/core', { skip: skipPytest }, () => {
  const pin = /^ty = "([^"]+)"$/m.exec(fs.readFileSync(srcPath('.chezmoidata', 'tools.toml'), 'utf8'))[1];
  try {
    execFileSync('uvx', [`ty@${pin}`, 'check', '--python-version', '3.15', '--error-on-warning', 'claude_guard/core'], {
      cwd: path.join(SHARE, 'claude-guard'), stdio: 'pipe',
    });
  } catch (err) {
    throw new Error([err.stdout, err.stderr].filter(Boolean).join('').trim() || String(err));
  }
});
