// Tests for bin/ci-gate, the verdict of CI's required check, bin/ci-mac-needed, which decides
// whether a run asks for a Mac, and bin/ci-mac-retry, which asks main's Mac test again.
//
// `gh` is a stub on PATH that answers from tests/fixtures/ci-mac-jobs.json: the jobs API's own
// answers for real runs of this repo, cut to the fields the scripts read. `result` there is what
// `needs.bootstrap-macos.result` held in the same run.
const { test } = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('../lib/tmp');
const { skipUnless } = require('../lib/probe');
const { repoPath } = require('../lib/paths');
const { macParts, BASH_32 } = require('../../bin/lib/mac-only');

const skip = skipUnless('bash', 'git');
const RECORDED = JSON.parse(fs.readFileSync(repoPath('tests', 'fixtures', 'ci-mac-jobs.json'), 'utf8'));
const NO_MAC = RECORDED['no Mac'];

const BIN = scratch(os.tmpdir(), 'ci-gate-bin-');
fs.writeFileSync(path.join(BIN, 'gh'), `#!/bin/bash
echo "$*" >> "$STUB_CALLS"
case "$*" in
  *--method*) ;;
  *workflows/ci.yml/runs*) printf '%s' "$STUB_RUNS" ;;
  *) if [ -n "\${STUB_JOBS_NEXT:-}" ] && grep -q POST "$STUB_CALLS"; then STUB_JOBS=$STUB_JOBS_NEXT; fi
     [ -n "\${STUB_JOBS:-}" ] || { echo 'HTTP 502' >&2; exit 1; }; printf '%s' "$STUB_JOBS" ;;
esac
`, { mode: 0o755 });

const env = { ...process.env, PATH: `${BIN}:${process.env.PATH}`, GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1' };
for (const key of Object.keys(env)) if (/^GIT_(DIR|WORK_TREE|INDEX_FILE|COMMON_DIR|OBJECT_DIRECTORY|PREFIX)$/.test(key)) delete env[key];

function run(script, cwd, extra, args = []) {
  const calls = path.join(scratch(os.tmpdir(), 'ci-gate-calls-'), 'calls');
  fs.writeFileSync(calls, '');
  const r = spawnSync(repoPath('bin', script), args, { cwd, encoding: 'utf8', env: { ...env, STUB_CALLS: calls, ...extra } });
  return { ...r, calls: fs.readFileSync(calls, 'utf8') };
}

// A checkout whose HEAD^1..HEAD is one change, from each file's [before, after] text. Null is absent.
function change(t, files) {
  const dir = scratch(os.tmpdir(), 'ci-gate-repo-', t);
  const git = (...args) => {
    const r = spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false', ...args], { cwd: dir, encoding: 'utf8', env });
    assert.strictEqual(r.status, 0, r.stderr);
  };
  git('init', '-q');
  for (const side of [0, 1]) {
    for (const [file, texts] of Object.entries(files)) {
      const at = path.join(dir, file);
      fs.mkdirSync(path.dirname(at), { recursive: true });
      if (texts[side] === null) fs.rmSync(at, { force: true });
      else fs.writeFileSync(at, texts[side]);
    }
    git('add', '-A');
    git('commit', '-q', '--allow-empty', '-m', `side ${side}`);
  }
  return dir;
}

function gate(cwd, { mac = NO_MAC.result, needed = 'true', jobs = NO_MAC.jobs, suite = 'success', event = 'pull_request' } = {}) {
  return run('ci-gate', cwd, {
    NEEDS: JSON.stringify({
      suite: { result: suite, outputs: {} },
      'mac-needed': { result: needed ? 'success' : 'failure', outputs: needed ? { needed } : {} },
      'bootstrap-macos': { result: mac, outputs: {} },
    }),
    GITHUB_RUN_ID: '555', GITHUB_RUN_ATTEMPT: '2', GITHUB_EVENT_NAME: event, GITHUB_STEP_SUMMARY: '',
    ...(jobs ? { STUB_JOBS: JSON.stringify({ jobs }) } : {}),
  });
}

const PLAIN = { 'home/dot_bashrc': ['a\n', 'b\n'] };

test('passes when every job passed, without a warning', { skip }, (t) => {
  const r = gate(change(t, PLAIN), { mac: 'success' });
  assert.strictEqual(r.status, 0, r.stdout);
  assert.doesNotMatch(r.stdout, /::/);
});

test('passes a skipped Mac test only when the change was found not to need it', { skip }, (t) => {
  const dir = change(t, PLAIN);
  assert.strictEqual(gate(dir, { mac: 'skipped', needed: 'false' }).status, 0);
  assert.strictEqual(gate(dir, { mac: 'skipped', needed: 'true' }).status, 1, 'the change needs a Mac');
  assert.strictEqual(gate(dir, { mac: 'skipped', needed: '' }).status, 1, 'nothing answered the question');
  assert.strictEqual(gate(dir, { mac: 'failure', needed: 'false' }).status, 1, 'the Mac test ran and failed');
});

test('a pull request asks for a Mac only for a change only a Mac exercises, a push always', { skip }, (t) => {
  const needed = (files, event) => {
    const out = path.join(scratch(os.tmpdir(), 'ci-mac-needed-', t), 'out');
    const r = run('ci-mac-needed', change(t, files), { GITHUB_EVENT_NAME: event, GITHUB_OUTPUT: out });
    assert.strictEqual(r.status, 0, r.stderr);
    return fs.readFileSync(out, 'utf8');
  };
  assert.strictEqual(needed(PLAIN, 'pull_request'), 'needed=false\n');
  assert.strictEqual(needed({ 'home/Brewfile.tmpl': ['a\n', 'b\n'] }, 'pull_request'), 'needed=true\n');
  assert.strictEqual(needed(PLAIN, 'push'), 'needed=true\n');
});

test('passes with a warning when GitHub had no Mac', { skip }, (t) => {
  const r = gate(change(t, PLAIN));
  assert.strictEqual(r.status, 0, r.stdout);
  assert.match(r.stdout, /^::warning .*Mac test did not run/m);
  assert.match(r.calls, /runs\/555\/attempts\/2\/jobs/);
});

test('blocks on every other way the jobs can end', { skip }, (t) => {
  const dir = change(t, PLAIN);
  const recorded = Object.entries(RECORDED).filter(([name]) => name !== 'no Mac');
  assert.ok(recorded.length >= 4, 'the recorded answers are missing');
  for (const [name, { result, jobs }] of recorded) {
    assert.strictEqual(gate(dir, { mac: result, jobs }).status, 1, name);
  }
  // `abandoned` alone is not enough: the record has to show that no runner took the job.
  for (const name of ['superseded while running', 'ran and failed']) {
    assert.strictEqual(gate(dir, { jobs: RECORDED[name].jobs }).status, 1, `abandoned, but ${name}`);
  }
  assert.strictEqual(gate(dir, { suite: 'failure' }).status, 1, 'another job failed');
  assert.strictEqual(gate(dir, { suite: 'abandoned' }).status, 1, 'another job found no runner');
  assert.strictEqual(gate(dir, { jobs: null }).status, 1, 'GitHub did not answer');
  assert.strictEqual(gate(dir, { jobs: [] }).status, 1, 'the answer holds no Mac job');
});

const BREW = 'brew "jq"\n';
const branch = (inside, outside) => `{{ if eq .chezmoi.os "darwin" }}\n${inside}\n{{ end }}\n${outside}\n`;
const ci = (job, other) => `jobs:\n  suite:\n    run: ${other}\n  bootstrap-macos:\n    # a note\n    run: ${job}\n`;

test('a change only the Mac test exercises waits for a Mac', { skip }, (t) => {
  const waits = {
    'home/Brewfile.tmpl': [BREW, `${BREW}brew "fd"\n`],
    'home/.chezmoiscripts/os-darwin/run_x.sh.tmpl': [null, 'x\n'],
    'home/.chezmoiscripts/os-unix/run_x.sh.tmpl': ['x\n', null],
    'home/dot_zshrc.tmpl': [branch('a', 'c'), branch('b', 'c')],
    '.github/workflows/ci.yml': [ci('brew --version', 'x'), ci('brew --config', 'x')],
    'home/dot_local/share/claude-guard/claude_guard/core/words.py': ['a\n', 'b\n'],
  };
  for (const [file, texts] of Object.entries(waits)) {
    const r = gate(change(t, { ...PLAIN, [file]: texts }));
    assert.strictEqual(r.status, 1, file);
    assert.ok(r.stdout.includes(`${file}: `), r.stdout);
    assert.match(r.stdout, /gh run rerun 555 --failed/);
  }
  const script = { '.github/workflows/ci.yml': [ci('bin/ci-tool', 'x'), ci('bin/ci-tool', 'x')], 'bin/ci-tool': ['a\n', 'b\n'] };
  assert.strictEqual(gate(change(t, script)).status, 1, 'a script the Mac job runs');
});

test('a change the other jobs exercise too does not wait', { skip }, (t) => {
  const passes = {
    'home/.chezmoiscripts/os-linux/run_x.sh.tmpl': [branch('a', 'c'), branch('b', 'c')],
    'home/dot_zshrc.tmpl': [branch('a', 'c'), branch('a', 'd')],
    '.github/workflows/ci.yml': [ci('brew --version', 'x'), ci('brew --version', 'y')],
    'home/dot_local/share/claude-guard/README.md': ['a\n', 'b\n'],
  };
  for (const [file, texts] of Object.entries(passes)) {
    const r = gate(change(t, { [file]: texts }));
    assert.strictEqual(r.status, 0, `${file}: ${r.stdout}`);
  }
});

test('a push to main never waits, because the commit is already there', { skip }, (t) => {
  assert.strictEqual(gate(change(t, { 'home/Brewfile.tmpl': [BREW, ''] }), { event: 'push' }).status, 0);
});

test('macParts keeps what renders on a Mac and not on Linux', () => {
  const cases = [
    ['{{ if eq .chezmoi.os "darwin" }}M{{ else }}x{{ end }}', 'M'],
    ['{{ if eq .chezmoi.os "linux" }}x{{ else }}M{{ end }}', 'M'],
    ['{{ if ne .chezmoi.os "linux" }}M{{ end }}x', 'M'],
    ['{{ if ne .chezmoi.os "windows" }}x{{ end }}', ''],
    ['{{ if or (eq .chezmoi.os "linux") (eq .chezmoi.os "darwin") }}x{{ end }}', ''],
    ['{{ if eq .chezmoi.os "linux" }}x{{ else if .work }}M{{ end }}x', 'M'],
    ['{{ if eq .chezmoi.os "darwin" }}{{ if .work }}M{{ end }}M{{ end }}x', 'MM'],
    ['{{/* {{ if eq .chezmoi.os "darwin" }} */}}x', ''],
  ];
  for (const [text, want] of cases) {
    assert.strictEqual(macParts(text).replace(/\{\{[\s\S]*?\}\}/g, ''), want, text);
  }
  assert.notStrictEqual(macParts('{{ $sums := dict "darwin/arm64" "a" }}'), macParts('{{ $sums := dict "darwin/arm64" "b" }}'));
});

test('the bash 3.2 files the rule names exist, and the Mac job still tests them', () => {
  for (const file of BASH_32) assert.ok(fs.existsSync(repoPath(file)), file);
  const job = fs.readFileSync(repoPath('.github', 'workflows', 'ci.yml'), 'utf8').split('\n  bootstrap-macos:\n')[1];
  assert.match(job, /CLAUDE_GUARD_TEST_BASH: \/bin\/bash[\s\S]*tests\/core\/test_against_bash\.py/);
});

// The re-runs asked for by one look, or by every look within HOURS, when the test ends in
// `next` after the first re-run.
function retry(status, jobs, { hours, next } = {}) {
  const runs = { workflow_runs: [{ id: 555, run_attempt: 3, status, head_sha: 'a'.repeat(40) }] };
  const r = run('ci-mac-retry', os.tmpdir(), { STUB_RUNS: JSON.stringify(runs), STUB_JOBS: JSON.stringify({ jobs }),
    MAC_RETRY_PAUSE_MS: '50', ...(next && { STUB_JOBS_NEXT: JSON.stringify({ jobs: next }) }) }, hours ? [hours] : []);
  assert.strictEqual(r.status, 0, r.stderr);
  return r.calls.split('\n').filter((call) => call.includes('POST'));
}

test("asks main's Mac test again only when it never ran", { skip }, () => {
  const mac = NO_MAC.jobs.find((job) => job.labels[0].startsWith('macos-'));
  assert.deepStrictEqual(retry('completed', NO_MAC.jobs), [`api --method POST repos/{owner}/{repo}/actions/jobs/${mac.id}/rerun`]);
  assert.deepStrictEqual(retry('completed', RECORDED['ran and failed'].jobs), []);
  assert.deepStrictEqual(retry('in_progress', NO_MAC.jobs), []);
});

test('keeps asking while there is no Mac, and stops once the test ran or time is up', { skip }, () => {
  // An hour would outlast the test run, so returning at all shows it stopped at the result.
  assert.strictEqual(retry('completed', NO_MAC.jobs, { hours: '1', next: RECORDED['ran and failed'].jobs }).length, 1);
  assert.ok(retry('completed', NO_MAC.jobs, { hours: '0.0002' }).length > 1);
});
