// Regression guard for bin/land.
// The refusals are the safety property — land is the one tool here allowed to
// rewrite a remote branch, so each guard that stops it doing so on the wrong
// branch, a dirty tree, or a half-finished rebase is worth pinning. The landing
// itself is covered too, against a bare repo on disk standing in for origin and
// a stub gh: real fetch/rebase/push/delete, no network, no GitHub. Skips without
// bash/git.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('../lib/tmp');
const { skipUnless } = require('../lib/probe');
const { repoPath } = require('../lib/paths');
const { run } = require('../lib/run');

const LAND = repoPath('bin', 'land');

const skip = skipUnless('bash', 'git', 'jq');

// Strip every GIT_* var, then point git at no global or system config. Both the fixtures and
// bin/land's own rebase run under this, so nothing here inherits the machine's identity, hooks,
// templates or commit signing — the signing in particular would send each commit to an agent
// for an approval no test can give.
// PLANKA_TRACKING is here for the same reason: land now calls `planka card move`
// and `planka card comment` after a successful merge, and those reach the real
// local board. The fixtures land a branch called `feature`, so without this every
// run of this suite hits the operator's live Kanban board — and would move a real
// card to Done if one ever existed for that name.
const CLEAN_ENV = {
  ...Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith('GIT_'))),
  GIT_CONFIG_GLOBAL: '/dev/null',
  GIT_CONFIG_SYSTEM: '/dev/null',
  PLANKA_TRACKING: '0',
};

// Stub gh: reports an open PR only when STUB_PR is set, answers the draft check
// from STUB_DRAFT, and records every call that would change something — reads
// stay unrecorded, so the tests can still prove --dry-run made no changes.
// STUB_OPEN_FOR makes the state check answer OPEN that many times before settling
// on STUB_PR_STATE, standing in for GitHub taking a moment to mark a PR merged.
//
// STUB_LOCK turns the stub into the lock probe for the two fd tests below. It runs
// mid-landing, as a child of land, which is exactly the vantage point that matters:
// it records whether the lock is visibly held from outside, and forks a `sleep` that
// outlives the landing the way `git credential-cache--daemon` does.
const BIN = scratch(os.tmpdir(), 'land-bin-');
fs.writeFileSync(path.join(BIN, 'gh'), `#!/bin/bash
if [ -n "\${STUB_LOCK:-}" ] && [ "$1" = "pr" ] && [ "$2" = "ready" ]; then
  flock -n "\$STUB_LOCK" -c true; printf '%s' "\$?" > "\$STUB_LOCK_PROBE"
  # stdio detached, fd 9 deliberately not: inheriting the lock is the whole point,
  # and holding the caller's stdout open would just hang the test harness. The real
  # credential daemon detaches its stdio too, for the same reason.
  sleep 30 >/dev/null 2>&1 </dev/null &
  printf '%s' "\$!" > "\$STUB_DAEMON_PID"
fi
# The required-check read runs land's own --jq filter over gate check-runs built from
# STUB_CHECK: ','-separated "<conclusion> [id]" or "pending [id]", a pending one queued with no
# started_at. A '|'-separated STUB_CHECK is one answer per read, the last repeating. The run lookup answers STUB_RUN, and the jobs read runs land's
# filter over STUB_JOBS. STUB_RERUN_FAILS makes that many re-run requests fail first.
if [ "$1" = "run" ] && [ "$2" = "rerun" ]; then
  echo "gh $*" >> "$STUB_GH_CALLS"
  refused=0
  [ -f "$STUB_RERUN_SEEN" ] && refused=\$(cat "$STUB_RERUN_SEEN")
  printf '%s' \$((refused + 1)) > "$STUB_RERUN_SEEN"
  [ "\$refused" -ge "\${STUB_RERUN_FAILS:-0}" ]
  exit
fi
if [ "$1" = "api" ]; then
  case "$2" in
    */check-runs*)
      seen=0
      [ -f "$STUB_CHECK_SEEN" ] && seen=\$(cat "$STUB_CHECK_SEEN")
      printf '%s' \$((seen + 1)) > "$STUB_CHECK_SEEN"
      IFS='|' read -r -a answers <<<"\${STUB_CHECK:-success}"
      [ "\$seen" -lt "\${#answers[@]}" ] || seen=\$((\${#answers[@]} - 1))
      jq -nc --arg a "\${answers[\$seen]}" '{check_runs: [$a | split(",")[] | split(" ")
        | (.[0] == "pending") as $queued
        | {id: ((.[1] // "1") | tonumber), status: (if $queued then "queued" else "completed" end),
           conclusion: (if $queued then null else .[0] end),
           started_at: (if $queued then null else "2026-12-02T21:53:33Z" end)}]}' | jq -r "$4"
      ;;
    */actions/jobs/*) printf '%s\\n' "\${STUB_RUN:-555 1}" ;;
    */attempts/*/jobs*) jq -r "$4" <<<"\${STUB_JOBS:-}" ;;
  esac
  exit 0
fi
if [ "$1" = "pr" ] && [ "$2" = "list" ]; then printf '%s' "\${STUB_PR:-}"; exit 0; fi
if [ "$1" = "pr" ] && [ "$2" = "view" ]; then
  case "$*" in
    *state*)
      seen=0
      [ -f "$STUB_STATE_SEEN" ] && seen=\$(cat "$STUB_STATE_SEEN")
      seen=\$((seen + 1))
      printf '%s' "\$seen" > "$STUB_STATE_SEEN"
      if [ "\$seen" -le "\${STUB_OPEN_FOR:-0}" ]; then
        printf 'OPEN\\n'
      else
        printf '%s\\n' "\${STUB_PR_STATE:-MERGED}"
      fi
      ;;
    *) printf '%s\\n' "\${STUB_DRAFT:-false}" ;;
  esac
  exit 0
fi
echo "gh $*" >> "$STUB_GH_CALLS"
exit 0
`, { mode: 0o755 });

function git(cwd, ...args) {
  return execFileSync('git', args, { cwd, encoding: 'utf8', env: CLEAN_ENV }).trim();
}

// land refuses a cwd outside its own repository (#1005), so each fixture commits its own
// copy of the scripts and the tests run that copy. Committed, not left untracked: an
// untracked file would trip the dirty-worktree refusal first.
// The whole of bin/lib goes in, so a library the scripts start sourcing needs no edit here.
function installScripts(dir) {
  fs.mkdirSync(path.join(dir, 'bin', 'lib'), { recursive: true });
  const libs = fs.readdirSync(repoPath('bin', 'lib')).map((f) => path.join('lib', f));
  for (const f of ['land', 'land-sync', ...libs]) fs.copyFileSync(repoPath('bin', f), path.join(dir, 'bin', f));
}

function makeRepo() {
  const dir = scratch(os.tmpdir(), 'land-repo-');
  git(dir, 'init', '-q', '-b', 'main');
  git(dir, 'config', 'user.email', 't@example.test');
  git(dir, 'config', 'user.name', 'Test');
  fs.writeFileSync(path.join(dir, 'README'), 'x\n');
  installScripts(dir);
  git(dir, 'add', '-A');
  git(dir, 'commit', '-qm', 'init');
  git(dir, 'checkout', '-qb', 'feature');
  fs.writeFileSync(path.join(dir, 'f'), 'y\n');
  git(dir, 'add', '-A');
  git(dir, 'commit', '-qm', 'work');
  return dir;
}

// A bare repo on disk plays origin, so a whole landing — fetch, rebase, push,
// delete — runs for real with nothing stubbed but gh.
function makeRepoWithOrigin() {
  const base = scratch(os.tmpdir(), 'land-remote-');
  const origin = path.join(base, 'origin.git');
  const dir = path.join(base, 'work');
  execFileSync('git', ['init', '-q', '--bare', '-b', 'main', origin], { env: CLEAN_ENV });
  fs.mkdirSync(dir);
  git(dir, 'init', '-q', '-b', 'main');
  git(dir, 'config', 'user.email', 't@example.test');
  git(dir, 'config', 'user.name', 'Test');
  fs.writeFileSync(path.join(dir, 'README'), 'x\n');
  installScripts(dir);
  git(dir, 'add', '-A');
  git(dir, 'commit', '-qm', 'init');
  git(dir, 'remote', 'add', 'origin', origin);
  git(dir, 'push', '-q', 'origin', 'main');
  git(dir, 'checkout', '-qb', 'feature');
  fs.writeFileSync(path.join(dir, 'f'), 'y\n');
  git(dir, 'add', '-A');
  git(dir, 'commit', '-qm', 'work');
  git(dir, 'push', '-q', '-u', 'origin', 'feature');
  return { base, dir, origin };
}

const ghCalls = (file) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '');
const remoteHas = (dir, branch) => git(dir, 'ls-remote', '--heads', 'origin', branch) !== '';

// deadline is LAND_MERGED_DEADLINE, the wall-clock budget land gives GitHub to mark the
// PR merged before closing it itself. '0' by default so no test sits out the real
// 60s one; the test that exercises the wait sets its own.
function land(cwd, args = [], {
  pr = '7', draft = 'false', state = 'MERGED', openFor = '0', lock = null,
  deadline = '0', stubs = null, check = 'success', jobs = null, checkDeadline = '0', rerunFails = '0',
  script = path.join(cwd, 'bin', 'land'), timeout,
} = {}) {
  const calls = path.join(cwd, '.gh-calls');
  const probe = { held: path.join(cwd, '.lock-probe'), pid: path.join(cwd, '.daemon-pid') };
  const r = run('bash', [script, ...args], {
    cwd,
    timeout,
    env: {
      ...CLEAN_ENV, PATH: `${stubs ? `${stubs}:` : ''}${BIN}:${CLEAN_ENV.PATH}`,
      STUB_PR: pr, STUB_DRAFT: draft, STUB_PR_STATE: state, STUB_GH_CALLS: calls,
      STUB_OPEN_FOR: openFor, STUB_STATE_SEEN: path.join(cwd, '.gh-state-seen'),
      LAND_MERGED_DEADLINE: deadline,
      STUB_CHECK: check, STUB_CHECK_SEEN: path.join(cwd, '.gh-check-seen'),
      STUB_RERUN_FAILS: rerunFails, STUB_RERUN_SEEN: path.join(cwd, '.gh-rerun-seen'),
      ...(jobs ? { STUB_JOBS: JSON.stringify({ jobs }) } : {}),
      LAND_CHECK_DEADLINE: checkDeadline, LAND_CHECK_POLL: '0',
      // The shim above re-execs the real git through this, so it must not carry the
      // stub dirs or the shim would call itself.
      REAL_PATH: CLEAN_ENV.PATH,
      ...(lock ? { STUB_LOCK: lock, STUB_LOCK_PROBE: probe.held, STUB_DAEMON_PID: probe.pid } : {}),
    },
  });
  return { ...r, calls, probe };
}

test('refuses to land the integration branch', { skip }, () => {
  const repo = makeRepo();
  git(repo, 'checkout', '-q', 'main');
  const r = land(repo);
  assert.strictEqual(r.code, 1);
  assert.match(r.stderr, /refusing to land main/);
});

test('refuses a branch that is not checked out here', { skip }, () => {
  const repo = makeRepo();
  const r = land(repo, ['other']);
  assert.strictEqual(r.code, 1);
  assert.match(r.stderr, /not checked out here/);
});

test('refuses a dirty worktree, because the rebase needs it clean', { skip }, () => {
  const repo = makeRepo();
  fs.writeFileSync(path.join(repo, 'f'), 'dirty\n');
  const r = land(repo);
  assert.strictEqual(r.code, 1);
  assert.match(r.stderr, /dirty/);
});

test('refuses when there is no open PR to be the record', { skip }, () => {
  const repo = makeRepo();
  const r = land(repo, [], { pr: '' });
  assert.strictEqual(r.code, 1);
  assert.match(r.stderr, /no open PR/);
});

test('refuses mid-rebase rather than guessing', { skip }, () => {
  const repo = makeRepo();
  fs.mkdirSync(path.join(repo, '.git', 'rebase-merge'), { recursive: true });
  const r = land(repo);
  assert.strictEqual(r.code, 1);
  assert.match(r.stderr, /rebase is in progress/);
});

test('--dry-run prints the plan and changes nothing', { skip }, () => {
  const repo = makeRepo();
  const before = git(repo, 'rev-parse', 'HEAD');

  const r = land(repo, ['--dry-run']);
  assert.strictEqual(r.code, 0);
  assert.match(r.stdout, /PR #7/);
  assert.match(r.stdout, /force-with-lease/);
  assert.match(r.stdout, /gh pr ready 7/);
  assert.match(r.stdout, /CI check gate to pass/);
  assert.match(r.stdout, /git push origin feature:main/);
  assert.match(r.stdout, /git push origin --delete feature/);
  assert.doesNotMatch(r.stdout, /gh pr merge/, 'the merge no longer goes through gh');

  assert.strictEqual(git(repo, 'rev-parse', 'HEAD'), before, 'HEAD moved');
  assert.ok(!fs.existsSync(r.calls), 'no state-changing gh call was made');
});

test('rejects an unknown flag rather than guessing', { skip }, () => {
  const repo = makeRepo();
  const r = land(repo, ['--force']);
  assert.strictEqual(r.code, 2);
  assert.match(r.stderr, /unknown flag/);
});

test('the plan names a lock shared by every worktree of the repo', { skip }, () => {
  const repo = makeRepo();
  const wtRoot = scratch(os.tmpdir(), 'land-wt-');
  const wt = path.join(wtRoot, 'w');
  git(repo, 'worktree', 'add', '-q', '-b', 'side', wt);
  fs.writeFileSync(path.join(wt, 'g'), 'z\n');
  git(wt, 'add', '-A');
  git(wt, 'commit', '-qm', 'side work');

  const fromMain = land(repo, ['--dry-run']);
  const fromWt = land(wt, ['--dry-run']);
  const lockOf = (out) => out.split('\n').find((l) => l.includes('land.lock')).trim();

  // Same lock from both, or two sessions would land concurrently anyway.
  assert.strictEqual(lockOf(fromWt.stdout), lockOf(fromMain.stdout));
});

test('still takes the PR out of draft', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 0, r.stderr);

  // The original reason was that GitHub refuses to merge a draft, which no longer
  // applies now that main is fast-forwarded by git rather than merged by GitHub.
  // Kept anyway: background jobs open drafts by convention, and a PR that landed
  // should not still read as one.
  assert.match(ghCalls(r.calls), /gh pr ready 7/);
});

test('leaves a PR that is already out of draft alone', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'false' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.doesNotMatch(ghCalls(r.calls), /pr ready/);
});

test('deletes the remote branch with git, not gh --delete-branch', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  assert.ok(remoteHas(dir, 'feature'), 'setup: origin should start with the branch');

  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 0, r.stderr);

  // gh's --delete-branch checks out the default branch locally, which cannot
  // work when another worktree holds main — and it fails there *after* the
  // merge, so a landing that worked reports as failed and the branch survives.
  assert.doesNotMatch(ghCalls(r.calls), /--delete-branch/);
  assert.ok(!remoteHas(dir, 'feature'), 'origin still holds the landed branch');
});

// The point of the fast-forward. `gh pr merge --rebase` replayed commits into new
// objects with no signature, so main collected unsigned commits on every landing.
// Moving main onto the branch's own ref keeps the objects, and with them the
// signatures — the SHA being identical is what proves nothing was replayed.
test('main lands on the branch tip itself, not a replayed copy', { skip }, () => {
  const { dir, origin } = makeRepoWithOrigin();
  const tip = git(dir, 'rev-parse', 'feature');

  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 0, r.stderr);

  const landed = execFileSync('git', ['rev-parse', 'main'], { cwd: origin, encoding: 'utf8', env: CLEAN_ENV }).trim();
  assert.strictEqual(landed, tip, 'origin/main is the exact commit that was pushed');
  assert.doesNotMatch(ghCalls(r.calls), /pr merge/, 'GitHub never re-created the commits');
});

// --- the landing is confirmed locally, not asked of GitHub ---------------------
// origin/main is updated by the push itself, so `merge-base --is-ancestor HEAD
// origin/main` answers "did this land" with no propagation lag and no network. The
// PR state below is only ever a fallback, and a fallback must not fire — least of
// all by closing the PR — when the thing it backs up did not actually happen.
//
// The reject half needs a push that reports success without moving main, which no
// fixture produces on its own. A git shim on PATH swallows exactly the `<branch>:main`
// push and forwards everything else to the real git: fault injection at the one call
// whose failure this guard exists for.
function swallowMainPushStub() {
  const dir = scratch(os.tmpdir(), 'land-git-');
  fs.writeFileSync(path.join(dir, 'git'), `#!/bin/bash
for a in "$@"; do
  case "$a" in *:main) exit 0 ;; esac
done
PATH="$REAL_PATH" exec git "$@"
`, { mode: 0o755 });
  return dir;
}

test('confirms the landing against origin/main before touching the PR', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.doesNotMatch(r.stderr, /does not contain/, 'the guard fired on a landing that worked');
  assert.match(r.stdout, /landed feature/);
});

test('refuses to close the PR when origin/main did not move', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], {
    draft: 'true', state: 'OPEN', stubs: swallowMainPushStub(),
  });
  assert.strictEqual(r.code, 1, `land reported success on a push that landed nothing:\n${r.stdout}`);
  assert.match(r.stderr, /origin\/main does not contain/);
  assert.doesNotMatch(ghCalls(r.calls), /pr close/, 'it closed a PR whose branch never landed');
});

test('closes the PR itself when GitHub has not marked it merged', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true', state: 'OPEN' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.match(ghCalls(r.calls), /pr close 7/);
});

// The bug this replaced: one check straight after the push read OPEN, so land closed
// a PR GitHub marked MERGED a moment later — the fallback racing what it backs up.
// The wait is a wall-clock deadline rather than a sample count, so this sets a budget
// long enough for the stub's two OPEN answers to pass before it expires.
test('waits for GitHub to catch up before closing anything', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true', openFor: '2', deadline: '10' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.match(r.stdout, /waiting for GitHub/);
  assert.doesNotMatch(ghCalls(r.calls), /pr close/, 'GitHub got there on its own');
});

test('leaves the PR alone when GitHub already marked it merged', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true', state: 'MERGED' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.doesNotMatch(ghCalls(r.calls), /pr close/);
});

test('lands from a linked worktree while the primary holds main', { skip }, () => {
  const { base, dir } = makeRepoWithOrigin();
  git(dir, 'checkout', '-q', 'main');
  const wt = path.join(base, 'wt');
  git(dir, 'worktree', 'add', '-q', wt, 'feature');

  // The primary checkout's copy, not the worktree's: another worktree of the same
  // repository shares its common dir, so the foreign-repo refusal must not fire.
  const r = land(wt, [], { draft: 'true', script: path.join(dir, 'bin', 'land') });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.match(r.stdout, /landed feature/);
  assert.ok(!remoteHas(dir, 'feature'), 'origin still holds the landed branch');
});

// #1005: run by its absolute path from a server worktree, land picked up that repo's
// branch and PR and fetched its remote. The fixture has an origin/main, so without the
// refusal this run lands the scratch branch onto it.
test('refuses to land a repository other than its own checkout', { skip }, () => {
  const { dir, origin } = makeRepoWithOrigin();
  const mainBefore = execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim();
  const r = land(dir, [], { draft: 'true', script: LAND });
  assert.strictEqual(r.code, 1, r.stdout);
  assert.match(r.stderr, /a different repository from this script's/);
  assert.doesNotMatch(r.stdout, /landing feature/);
  assert.strictEqual(execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim(), mainBefore, 'main moved');
  assert.ok(!fs.existsSync(r.calls), 'land made a state-changing gh call');
});

// --- the lock fd -------------------------------------------------------------
// These two are a pair and only mean something together. The lock has to be held
// against other landers for the whole landing, and held by *nobody* once it ends.
// Fixing either one alone is easy and wrong: closing the fd in the parent would
// pass the leak test while silently removing the mutual exclusion, and that is the
// failure you would not notice until two sessions rebased onto each other.
const fdSkip = skip || skipUnless('flock');

const lockOf = (dir) => path.join(dir, '.git', 'land.lock');

test('the lock is held against other landers for the whole landing', { skip: fdSkip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true', lock: lockOf(dir) });
  assert.strictEqual(r.code, 0, r.stderr);

  // The probe ran mid-landing, from a child of land, and asked for the lock by
  // path — a fresh open, so it sees the lock exactly as a second lander would.
  assert.ok(fs.existsSync(r.probe.held), 'the probe never ran');
  assert.strictEqual(fs.readFileSync(r.probe.held, 'utf8'), '1',
    'a second lander could take the lock mid-landing — the mutex is gone');
});

// The leak: `exec 9>"$LOCK"` sets no close-on-exec, so everything land forks
// inherits fd 9 — including `git credential-cache--daemon`, which `git push`
// starts and which by design never exits. It then holds the flock forever and
// every later land blocks at "another worktree is landing" with no lander
// running. Measured 2026-07-30: a daemon from one landing blocked the next one
// 45 minutes later, and the lock path had to be unlinked by hand.
test('a process forked during the landing does not inherit the lock', { skip: fdSkip }, () => {
  const { dir } = makeRepoWithOrigin();
  const lock = lockOf(dir);
  const r = land(dir, [], { draft: 'true', lock });
  assert.strictEqual(r.code, 0, r.stderr);

  const pid = Number(fs.readFileSync(r.probe.pid, 'utf8'));
  try {
    // Still alive, standing in for the credential daemon: the point is that a
    // live process forked mid-landing holds nothing once land has exited.
    assert.doesNotThrow(() => process.kill(pid, 0), 'setup: the stand-in daemon died early');
    assert.ok(fs.existsSync(lock), 'setup: land never created the lock');

    const code = execFileSync('bash', ['-c',
      `flock -n ${JSON.stringify(lock)} -c true; printf '%s' "$?"`], { encoding: 'utf8' });
    assert.strictEqual(code, '0',
      'the lock is still held after land exited — a forked process inherited fd 9');
  } finally {
    try { process.kill(pid, 9); } catch { /* already gone */ }
  }
});

// ---- "landing is not deploying" ----
// land pushes <branch>:main, which moves ORIGIN's main and leaves the local one where it
// was. chezmoi deploys from the primary checkout's working tree, so an apply right after a
// land redeploys the pre-merge file and silently reverts what landed. A printed reminder to
// run bin/land-sync was missed three times in one day, so land runs it (#624).

// main's ruleset refuses to move onto a commit whose `gate` check has not passed, so land
// waits for that verdict on the pushed head. The accepting half is every landing above,
// which runs with the stub answering `success`.
test('refuses to move main when the required check failed on the pushed head', { skip }, () => {
  // `skipped` sits beside `failure` because it is a verdict: only the server's no-verdict
  // set waits, and a glob widened to skipped* would sit out the whole deadline.
  for (const check of ['failure', 'skipped']) {
    const { dir, origin } = makeRepoWithOrigin();
    const mainBefore = execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim();
    const r = land(dir, [], { check });
    assert.strictEqual(r.code, 1, check);
    assert.match(r.stderr, new RegExp(`CI check gate is ${check} `));
    assert.strictEqual(execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim(), mainBefore, `main moved on ${check}`);
    assert.doesNotMatch(ghCalls(r.calls), /gh pr close/, 'a PR that did not land must stay open');
  }
});

test('gives up without moving main when the required check has no verdict by the deadline', { skip }, () => {
  // `cancelled`, `stale` and `skipped_by_concurrency` are no verdict for this SHA -- the
  // server's _CI_NO_VERDICT_CONCLUSIONS -- so they wait like a queued run rather than refusing.
  for (const check of ['pending', 'cancelled', 'stale', 'skipped_by_concurrency']) {
    const { dir, origin } = makeRepoWithOrigin();
    const mainBefore = execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim();
    const r = land(dir, [], { check });
    assert.strictEqual(r.code, 1, check);
    assert.match(r.stderr, /has no verdict/, check);
    assert.strictEqual(execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim(), mainBefore, `main moved on ${check}`);
  }
});

// A macOS job left queued for a runner is cancelled by GitHub with no runner_name, which fails
// gate the same way a real failure does (#1502). land re-runs that run's failed jobs once.
const mainOf = (origin) => execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim();
const reruns = (calls) => ghCalls(calls).split('\n').filter((l) => l.startsWith('gh run rerun'));
const job = (id, conclusion, runner) => ({ id, name: `job ${id}`, conclusion, runner_name: runner });
const ABANDONED = [
  job(99, 'failure', 'GitHub Actions 7'),
  job(1, 'success', 'GitHub Actions 1'),
  job(2, 'cancelled', ''),
  job(3, 'cancelled', null),
];

test('re-runs a gate that failed only on jobs no runner picked up, then lands', { skip }, () => {
  const { dir, origin } = makeRepoWithOrigin();
  const r = land(dir, [], { check: 'failure 99|success 100', jobs: ABANDONED });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.deepStrictEqual(reruns(r.calls), ['gh run rerun 555 --failed']);
  assert.strictEqual(mainOf(origin), git(dir, 'rev-parse', 'feature'), 'main did not land on the branch');
});

test('waits while the failed gate is still the latest check-run after the re-run', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], {
    check: 'failure 99|failure 99|failure 99|success 100', jobs: ABANDONED, checkDeadline: '10',
  });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.strictEqual(reruns(r.calls).length, 1);
});

test('refuses without a re-run when a job the gate needs ran and did not pass', { skip }, () => {
  const cases = {
    'cancelled mid-run': [job(99, 'failure', 'g'), job(2, 'cancelled', 'GitHub Actions 2')],
    'one real failure beside an abandoned job': [job(99, 'failure', 'g'), job(2, 'cancelled', ''), job(3, 'failure', 'GitHub Actions 3')],
    'nothing but the gate failed': [job(99, 'failure', 'g'), job(1, 'success', 'GitHub Actions 1')],
  };
  for (const [label, jobs] of Object.entries(cases)) {
    const { dir, origin } = makeRepoWithOrigin();
    const before = mainOf(origin);
    const r = land(dir, [], { check: 'failure 99|success 100', jobs });
    assert.strictEqual(r.code, 1, label);
    assert.match(r.stderr, /CI check gate is failure /, label);
    assert.deepStrictEqual(reruns(r.calls), [], label);
    assert.strictEqual(mainOf(origin), before, `main moved: ${label}`);
  }
});

test('asks again when GitHub refuses the re-run while the run is still finishing', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], {
    check: 'failure 99|failure 99|success 100', jobs: ABANDONED, checkDeadline: '10', rerunFails: '1',
  });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.strictEqual(reruns(r.calls).length, 2);
});

test('gives up with the failure when GitHub keeps refusing the re-run', { skip }, () => {
  const { dir, origin } = makeRepoWithOrigin();
  const before = mainOf(origin);
  const r = land(dir, [], { check: 'failure 99', jobs: ABANDONED, checkDeadline: '10', rerunFails: '99' });
  assert.strictEqual(r.code, 1, r.stdout);
  assert.match(r.stderr, /CI check gate is failure .* refused to re-run CI run 555/);
  assert.doesNotMatch(r.stderr, /no verdict/);
  assert.strictEqual(mainOf(origin), before, 'main moved');
});

// The newest check-run is a queued re-run, with no started_at yet, listed beside the failure it
// replaces; one the operator started by hand looks the same. A real failure in the jobs makes
// reading the older check-run as the latest one refuse the landing.
test('reads the newest check-run as the verdict, even while it is queued', { skip }, () => {
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], {
    check: 'failure 99,pending 100|failure 99,success 100',
    jobs: [job(99, 'failure', 'g'), job(3, 'failure', 'GitHub Actions 3')],
    checkDeadline: '10',
  });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.deepStrictEqual(reruns(r.calls), []);
});

test('re-runs once, and refuses when the re-run is abandoned too', { skip }, () => {
  const { dir, origin } = makeRepoWithOrigin();
  const before = mainOf(origin);
  const r = land(dir, [], { check: 'failure 99|failure 100', jobs: [job(2, 'cancelled', '')] });
  assert.strictEqual(r.code, 1, r.stdout);
  assert.match(r.stderr, /CI check gate is failure /);
  assert.strictEqual(reruns(r.calls).length, 1);
  assert.strictEqual(mainOf(origin), before, 'main moved');
});

test('a successful land moves the primary checkout\'s main onto the landed tip', { skip }, () => {
  // `dir` is the primary checkout, parked on the landed branch, so land-sync advances the
  // main ref without leaving the branch.
  const { dir } = makeRepoWithOrigin();
  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 0, r.stderr);
  assert.strictEqual(git(dir, 'rev-parse', 'main'), git(dir, 'rev-parse', 'origin/main'),
    `local main was left behind origin/main:\n${r.stdout}`);
  assert.strictEqual(git(dir, 'rev-parse', '--abbrev-ref', 'HEAD'), 'feature', 'the sync moved the checkout');
});

test('a sync that fails after a landing exits 3 and names land-sync, not land', { skip }, () => {
  // A local main holding a commit origin has never seen will not fast-forward, so the sync
  // refuses. The branch has still landed, which is what separates this from exit 1.
  const { dir, origin } = makeRepoWithOrigin();
  git(dir, 'checkout', '-q', 'main');
  git(dir, 'commit', '-q', '--allow-empty', '-m', 'local only');
  git(dir, 'checkout', '-q', 'feature');
  const r = land(dir, [], { draft: 'true' });
  assert.strictEqual(r.code, 3, r.stderr);
  assert.match(r.stdout, /landed feature/);
  assert.match(r.stderr, /re-run bin\/land-sync, not land/);
  assert.strictEqual(execFileSync('git', ['--git-dir', origin, 'rev-parse', 'main'], { encoding: 'utf8', env: CLEAN_ENV }).trim(),
    git(dir, 'rev-parse', 'feature'), 'the landing itself did not go through');
});

test('--help still reaches the usage block', { skip }, () => {
  // The help text is a line-numbered slice of the header (sed -n '2,Np'), so growing the
  // header silently truncates the usage lines off the end. That nearly shipped.
  const r = land(makeRepo(), ['--help']);
  assert.strictEqual(r.code, 0, r.stderr);
  assert.match(r.stdout, /land --dry-run/, 'the slice must still include the usage lines');
  assert.match(r.stdout, /land runs bin\/land-sync/, 'and the local-main note it was widened for');
});

// Two PRs that each add a script both rewrite the generated lint lists, so the second to
// land stopped on a conflict every time. The fixture gives main and the branch one
// new python script each on top of a shared generated config.
const LINT_HOOKS = ['ruff-check', 'oxlint', 'bsd-portability'];

function addScript(dir, name) {
  fs.writeFileSync(path.join(dir, 'bin', name), '#!/usr/bin/env python3\nprint(1)\n');
  git(dir, 'add', '-A');
  git(dir, 'update-index', '--chmod=+x', `bin/${name}`);
  execFileSync('node', [path.join(dir, 'bin', 'gen-lint-files')], { cwd: dir, env: CLEAN_ENV });
  git(dir, 'add', '-A');
  git(dir, 'commit', '-qm', `add ${name}`);
}

function makeLintRace({ mainEdit = null, branchEdit = null } = {}) {
  const fixture = makeRepoWithOrigin();
  const { dir } = fixture;
  git(dir, 'checkout', '-q', 'main');
  for (const f of ['gen-lint-files', 'gen-lint-files-lib.js', 'gen-lib.js']) {
    fs.copyFileSync(repoPath('bin', f), path.join(dir, 'bin', f));
  }
  const cfg = ['repos:', '  - repo: local', '    hooks:',
    ...LINT_HOOKS.flatMap((id) => [`      - id: ${id}`, `        # gen-lint-files: ${id}`, '        files: x'])];
  fs.writeFileSync(path.join(dir, '.pre-commit-config.yaml'), `${cfg.join('\n')}\n`);
  execFileSync('node', [path.join(dir, 'bin', 'gen-lint-files')], { cwd: dir, env: CLEAN_ENV });
  git(dir, 'add', '-A');
  git(dir, 'update-index', '--chmod=+x', 'bin/gen-lint-files');
  git(dir, 'commit', '-qm', 'lint lists');
  git(dir, 'push', '-q', 'origin', 'main');

  git(dir, 'checkout', '-q', 'feature');
  git(dir, 'rebase', '-q', 'main');
  if (branchEdit) branchEdit(dir);
  addScript(dir, 'bravo');
  git(dir, 'push', '-q', '--force-with-lease', 'origin', 'feature');

  git(dir, 'checkout', '-q', 'main');
  if (mainEdit) mainEdit(dir);
  addScript(dir, 'alpha');
  git(dir, 'push', '-q', 'origin', 'main');
  git(dir, 'checkout', '-q', 'feature');
  return fixture;
}

const nodeSkip = skip || skipUnless('node');

const editConfigRepoLine = (line) => (dir) => {
  const p = path.join(dir, '.pre-commit-config.yaml');
  fs.writeFileSync(p, fs.readFileSync(p, 'utf8').replace('  - repo: local', line));
};
const writeReadme = (text) => (dir) => fs.writeFileSync(path.join(dir, 'README'), text);

// Bounded, because a resolver that stages its files beside a foreign conflict sends land
// round its resolve-and-continue loop forever.
function assertRefused(dir) {
  const before = git(dir, 'rev-parse', 'HEAD');
  const r = land(dir, [], { timeout: 60000 });
  assert.strictEqual(r.code, 1, r.stderr);
  assert.match(r.stderr, /does not rebase cleanly onto origin\/main — resolve by hand/);
  assert.strictEqual(git(dir, 'rev-parse', 'HEAD'), before, 'the aborted rebase moved the branch');
  assert.strictEqual(git(dir, 'status', '--porcelain'), '', 'the abort left the tree dirty');
}

test('lands a branch whose only conflict is in the generated lint lists', { skip: nodeSkip }, () => {
  const { dir, origin } = makeLintRace();
  const r = land(dir);
  assert.strictEqual(r.code, 0, r.stderr);
  const ruff = execFileSync('git', ['--git-dir', origin, 'show', 'main:ruff.toml'], { encoding: 'utf8', env: CLEAN_ENV });
  assert.match(ruff, /"bin\/alpha"/);
  assert.match(ruff, /"bin\/bravo"/);
  const check = run('node', [path.join(dir, 'bin', 'gen-lint-files'), '--check'], { cwd: dir, env: CLEAN_ENV });
  assert.strictEqual(check.code, 0, check.stderr);
});

test('still refuses a conflict in a hand-written line of the lint config', { skip: nodeSkip }, () => {
  assertRefused(makeLintRace({
    mainEdit: editConfigRepoLine('  - repo: main-side'),
    branchEdit: editConfigRepoLine('  - repo: branch-side'),
  }).dir);
});

test('still refuses when another file conflicts beside the generated lint lists', { skip: nodeSkip }, () => {
  assertRefused(makeLintRace({ mainEdit: writeReadme('main\n'), branchEdit: writeReadme('branch\n') }).dir);
});
