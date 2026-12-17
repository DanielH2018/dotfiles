// Covers home/dot_local/bin/executable_unit-verdict and the user units that run it.
//
// The check library is the server repo's, so a stub stands in for it here and records the
// arguments of write_check_textfile. What the textfile looks like is the library's contract.
const { test } = require('node:test');
const { spawnSync } = require('node:child_process');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');
const { renderFile, chezmoiAvailable } = require('./lib/render');

const SRC = srcPath('dot_local', 'bin', 'executable_unit-verdict');

const LIB_STUB = [
  'write_check_textfile() {',
  '  echo "$* duration=${CHECK_DURATION_S:-unset}" > "$TEXTFILE_DIR/$1.prom"',
  '}',
  '',
].join('\n');

// Monotonic microseconds: the main process ran for 42 seconds.
const SYSTEMCTL_STUB = [
  '#!/bin/sh',
  'case "$*" in',
  '  *ExecMainStartTimestampMonotonic*) echo 1000000 ;;',
  '  *ExecMainExitTimestampMonotonic*) echo 43000000 ;;',
  'esac',
  '',
].join('\n');

function run(args, { env = {}, lib = true } = {}, t) {
  const dir = scratch(os.tmpdir(), 'unit-verdict-', t);
  const textfiles = path.join(dir, 'textfile');
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(textfiles);
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'systemctl'), SYSTEMCTL_STUB, { mode: 0o755 });
  const libFile = path.join(dir, 'homelab-check-lib.sh');
  if (lib) fs.writeFileSync(libFile, LIB_STUB);
  const r = spawnSync('bash', [SRC, ...args], {
    encoding: 'utf8',
    env: {
      PATH: `${bin}:/usr/bin:/bin`,
      HOMELAB_CHECK_LIB: libFile,
      TEXTFILE_DIR: textfiles,
      ...env,
    },
  });
  const prom = path.join(textfiles, `${args[0]}.prom`);
  return { ...r, textfiles, prom, written: fs.existsSync(prom) ? fs.readFileSync(prom, 'utf8').trim() : null };
}

test('a successful run writes verdict 1 with the deadline and the main process run time', (t) => {
  const r = run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'success' } }, t);
  assert.strictEqual(r.status, 0, r.stderr);
  assert.match(r.written, /^claude-transcript-scan 1 \d+ 108000 duration=42$/);
});

test('a failed run writes verdict 0 and logs a status=down line naming the result', (t) => {
  const r = run(['otel-sweep-watch', '108000'], {
    env: { SERVICE_RESULT: 'exit-code', EXIT_CODE: 'exited', EXIT_STATUS: '1' },
  }, t);
  assert.strictEqual(r.status, 0, r.stderr);
  assert.match(r.written, /^otel-sweep-watch 0 \d+ 108000 /);
  assert.match(r.stderr, /^status=down otel-sweep-watch result=exit-code exit=exited\/1$/m);
});

test('a host without the check library gets no verdict and no failure', (t) => {
  const r = run(['retention-sweep', '10800'], { env: { SERVICE_RESULT: 'exit-code' }, lib: false }, t);
  assert.strictEqual(r.status, 0, r.stderr);
  assert.strictEqual(r.written, null);
});

test('outside systemd, with no SERVICE_RESULT, it refuses rather than guess a verdict', (t) => {
  const r = run(['retention-sweep', '10800'], {}, t);
  assert.strictEqual(r.status, 2);
  assert.strictEqual(r.written, null);
});

test('--clear deletes the unit verdict', (t) => {
  const first = run(['claude-changelog-watch', '108000'], { env: { SERVICE_RESULT: 'success' } }, t);
  assert.ok(first.written);
  const r = spawnSync('bash', [SRC, '--clear', 'claude-changelog-watch'], {
    encoding: 'utf8',
    env: { PATH: '/usr/bin:/bin', TEXTFILE_DIR: first.textfiles },
  });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.ok(!fs.existsSync(first.prom));
});

const SKIP_RENDER = chezmoiAvailable ? false : 'chezmoi unavailable';
const unitFile = (unit, agent) => {
  const plain = srcPath('dot_config', 'systemd', 'user', `${unit}.service`);
  if (fs.existsSync(plain)) return fs.readFileSync(plain, 'utf8');
  return renderFile(`${plain}.tmpl`, { data: { agent, profile: 'server', work: false } });
};
const reportsVerdict = (deadline) => new RegExp(`^ExecStopPost=-%h/\\.local/bin/unit-verdict %N ${deadline}$`, 'm');

test("every Claude user timer reports the operator's verdict after each run", { skip: SKIP_RENDER }, () => {
  for (const [unit, deadline] of [
    ['claude-transcript-scan', 108000],
    ['claude-changelog-watch', 108000],
    ['otel-sweep-watch', 108000],
    ['otel-savings-rollup', 108000],
    ['retention-sweep', 10800],
  ]) {
    assert.match(unitFile(unit, false), reportsVerdict(deadline), unit);
  }
});

test("the agent's transcript scan writes no verdict under the operator's check name", { skip: SKIP_RENDER }, () => {
  const agent = unitFile('claude-transcript-scan', true);
  assert.doesNotMatch(agent, /unit-verdict/);
  assert.match(agent, /^ExecStart=%h\/\.local\/bin\/claude-transcript-scan --since 25$/m);
});
