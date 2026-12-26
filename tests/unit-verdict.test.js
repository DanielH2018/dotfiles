// Covers home/dot_local/bin/executable_unit-verdict and the user units that run it.
//
// The check library is the server repo's, so a stub stands in for it here and records the
// arguments of write_check_textfile. What the textfile looks like is the library's contract.
// An `id` stub names the user the unit runs as.
const { test } = require('node:test');
const { spawnSync } = require('node:child_process');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');

const SRC = srcPath('dot_local', 'bin', 'executable_unit-verdict');

const LIB_STUB = [
  'write_check_textfile() {',
  '  { echo "$1 $2 $3 $4 duration=${CHECK_DURATION_S:-unset}"; shift 4; printf "%s\\n" "$@"; } > "$TEXTFILE_DIR/$1.prom"',
  '}',
  '',
].join('\n');

// Monotonic microseconds: the main process ran for 42 seconds.
const SYSTEMCTL_STUB = [
  '#!/bin/sh',
  'case "$*" in',
  '  *ExecMainStartTimestampMonotonic*) echo 1000000 ;;',
  '  *ExecMainExitTimestampMonotonic*) echo 43000000 ;;',
  '  *NRestarts*) printf "%s\\n" "$STUB_UNIT" ;;',
  'esac',
  '',
].join('\n');

const ID_STUB = '#!/bin/sh\necho "$STUB_USER"\n';

function host(t, { lib = true } = {}) {
  const dir = scratch(os.tmpdir(), 'unit-verdict-', t);
  const textfiles = path.join(dir, 'textfile');
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(textfiles);
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'systemctl'), SYSTEMCTL_STUB, { mode: 0o755 });
  fs.writeFileSync(path.join(bin, 'id'), ID_STUB, { mode: 0o755 });
  const libFile = path.join(dir, 'homelab-check-lib.sh');
  if (lib) fs.writeFileSync(libFile, LIB_STUB);
  const run = (args, { env = {}, user = 'ubuntu' } = {}) => spawnSync('bash', [SRC, ...args], {
    encoding: 'utf8',
    env: {
      PATH: `${bin}:/usr/bin:/bin`,
      HOMELAB_CHECK_LIB: libFile,
      TEXTFILE_DIR: textfiles,
      STUB_USER: user,
      ...env,
    },
  });
  const prom = (check) => path.join(textfiles, `${check}.prom`);
  const written = (check) => (fs.existsSync(prom(check)) ? fs.readFileSync(prom(check), 'utf8').trim() : null);
  return { run, prom, written, textfiles };
}

test('a successful run writes verdict 1 under <unit>@<user> with the deadline and run time', (t) => {
  const h = host(t);
  const r = h.run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'success' } });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.match(h.written('claude-transcript-scan@ubuntu'), /^claude-transcript-scan@ubuntu 1 \d+ 108000 duration=42$/);
});

test('a failed run writes verdict 0 and logs a status=down line naming the check', (t) => {
  const h = host(t);
  const r = h.run(['otel-sweep-watch', '108000'], {
    env: { SERVICE_RESULT: 'exit-code', EXIT_CODE: 'exited', EXIT_STATUS: '1' },
  });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.match(h.written('otel-sweep-watch@ubuntu'), /^otel-sweep-watch@ubuntu 0 \d+ 108000 /);
  assert.match(r.stderr, /^status=down otel-sweep-watch@ubuntu result=exit-code exit=exited\/1$/m);
});

const unitState = (restarts) => `Restart=on-failure\nRestartPreventExitStatus=1 7\nNRestarts=${restarts}`;

test('a unit that restarts on failure keeps its old verdict after one failure and writes 0 after two', (t) => {
  const h = host(t);
  const fail = (restarts) => h.run(['otel-sweep-watch', '108000'], {
    env: { SERVICE_RESULT: 'exit-code', EXIT_CODE: 'exited', EXIT_STATUS: '3', STUB_UNIT: unitState(restarts) },
  });
  h.run(['otel-sweep-watch', '108000'], { env: { SERVICE_RESULT: 'success', STUB_UNIT: unitState(0) } });

  const first = fail(0);
  assert.strictEqual(first.status, 0, first.stderr);
  assert.match(first.stderr, /^status=retrying otel-sweep-watch@ubuntu result=exit-code exit=exited\/3$/m);
  assert.match(h.written('otel-sweep-watch@ubuntu'), /^otel-sweep-watch@ubuntu 1 /);

  fail(1);
  assert.match(h.written('otel-sweep-watch@ubuntu'), /^otel-sweep-watch@ubuntu 0 /);
});

test('an exit status that starts no second run writes verdict 0 at once', (t) => {
  for (const [status, held] of [['1', false], ['7', false], ['3', true], ['17', true]]) {
    const h = host(t);
    h.run(['claude-transcript-scan', '108000'], {
      env: { SERVICE_RESULT: 'exit-code', EXIT_CODE: 'exited', EXIT_STATUS: status, STUB_UNIT: unitState(0) },
    });
    assert.strictEqual(h.written('claude-transcript-scan@ubuntu') === null, held, `exit ${status}`);
  }
});

// claude-transcript-scan exits 1 for a found credential and 3 for a scan that could not run, and
// the server's rule tells them apart only by this series.
test('every exit status systemd reports reaches the textfile beside the verdict', (t) => {
  const h = host(t);
  for (let status = 0; status <= 255; status++) {
    const r = h.run(['claude-transcript-scan', '108000'], {
      env: { SERVICE_RESULT: status ? 'exit-code' : 'success', EXIT_CODE: 'exited', EXIT_STATUS: String(status) },
    });
    assert.strictEqual(r.status, 0, r.stderr);
    const lines = h.written('claude-transcript-scan@ubuntu').split('\n');
    assert.match(lines[0], new RegExp(`^claude-transcript-scan@ubuntu ${status ? 0 : 1} `));
    assert.strictEqual(lines.at(-1), `homelab_check_exit_status{check="claude-transcript-scan@ubuntu"} ${status}`);
  }
});

test('a run killed by a signal writes verdict 0 and no exit status', (t) => {
  const h = host(t);
  for (const [code, status] of [['killed', 'TERM'], ['dumped', 'SEGV'], ['killed', 'KILL']]) {
    const r = h.run(['claude-transcript-scan', '108000'], {
      env: { SERVICE_RESULT: 'signal', EXIT_CODE: code, EXIT_STATUS: status },
    });
    assert.strictEqual(r.status, 0, r.stderr);
    assert.match(h.written('claude-transcript-scan@ubuntu'), /^claude-transcript-scan@ubuntu 0 \d+ 108000 duration=42$/);
  }
});

test("one user's successful run leaves another user's failed verdict for the same unit", (t) => {
  const h = host(t);
  h.run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'exit-code' }, user: 'claude' });
  h.run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'success' }, user: 'ubuntu' });
  assert.match(h.written('claude-transcript-scan@claude'), /^claude-transcript-scan@claude 0 /);
  assert.match(h.written('claude-transcript-scan@ubuntu'), /^claude-transcript-scan@ubuntu 1 /);
});

test('a host without the textfile directory gets no verdict and no failure', (t) => {
  const h = host(t, { lib: false });
  fs.rmdirSync(h.textfiles);
  const r = h.run(['retention-sweep', '10800'], { env: { SERVICE_RESULT: 'exit-code' } });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.ok(!fs.existsSync(h.textfiles));
});

test('a host with the textfile directory but no check library fails and says so', (t) => {
  const h = host(t, { lib: false });
  const r = h.run(['retention-sweep', '10800'], { env: { SERVICE_RESULT: 'success' } });
  assert.strictEqual(r.status, 1);
  assert.match(r.stderr, /homelab-check-lib\.sh is missing; retention-sweep@ubuntu gets no verdict/);
  assert.deepStrictEqual(fs.readdirSync(h.textfiles), []);
});

test('outside systemd, with no SERVICE_RESULT, it refuses rather than guess a verdict', (t) => {
  const h = host(t);
  const r = h.run(['retention-sweep', '10800']);
  assert.strictEqual(r.status, 2);
  assert.deepStrictEqual(fs.readdirSync(h.textfiles), []);
});

test("--clear deletes the calling user's verdict and leaves another user's", (t) => {
  const h = host(t);
  for (const user of ['ubuntu', 'claude']) {
    h.run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'success' }, user });
  }
  const r = h.run(['--clear', 'claude-transcript-scan'], { user: 'ubuntu' });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.ok(!fs.existsSync(h.prom('claude-transcript-scan@ubuntu')));
  assert.ok(fs.existsSync(h.prom('claude-transcript-scan@claude')));
});

test('--clear empties a verdict file the caller can write but not delete', (t) => {
  const h = host(t);
  h.run(['claude-transcript-scan', '108000'], { env: { SERVICE_RESULT: 'success' }, user: 'claude' });
  fs.chmodSync(h.textfiles, 0o555);
  t.after(() => fs.chmodSync(h.textfiles, 0o755));
  const r = h.run(['--clear', 'claude-transcript-scan'], { user: 'claude' });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.strictEqual(fs.readFileSync(h.prom('claude-transcript-scan@claude'), 'utf8'), '');
});

test('every Claude user timer reports its verdict after each run', () => {
  for (const [unit, deadline] of [
    ['claude-transcript-scan', 108000],
    ['otel-sweep-watch', 108000],
    ['otel-savings-rollup', 108000],
    ['retention-sweep', 10800],
  ]) {
    const file = fs.readFileSync(srcPath('dot_config', 'systemd', 'user', `${unit}.service`), 'utf8');
    assert.match(file, new RegExp(`^ExecStopPost=-%h/\\.local/bin/unit-verdict %N ${deadline}$`, 'm'), unit);
  }
});

test('every user service that writes a verdict runs once more after a failure, and no more than once', () => {
  const unitDir = srcPath('dot_config', 'systemd', 'user');
  const units = fs.readdirSync(unitDir)
    .filter((f) => f.endsWith('.service'))
    .map((f) => [f, fs.readFileSync(path.join(unitDir, f), 'utf8')])
    .filter(([, text]) => /^ExecStopPost=.*unit-verdict/m.test(text));
  assert.ok(units.some(([f]) => f === 'retention-sweep.service'));
  for (const [unit, text] of units) {
    for (const line of ['Restart=on-failure', 'RestartMode=direct', 'StartLimitBurst=2']) {
      assert.ok(text.split('\n').includes(line), `${unit}: ${line}`);
    }
  }
});

// The homelab hosts' journald stores nothing below notice, and a unit's stdout and the verdict's
// status=down line are unprefixed, so they log at the unit's SyslogLevel.
test('every user service that writes a verdict logs its output at notice, where journald stores it', () => {
  const unitDir = srcPath('dot_config', 'systemd', 'user');
  const units = fs.readdirSync(unitDir).filter((f) => f.endsWith('.service')
    && /^ExecStopPost=.*unit-verdict/m.test(fs.readFileSync(path.join(unitDir, f), 'utf8')));
  assert.ok(units.length > 0, 'no unit calls unit-verdict');
  for (const unit of units) {
    assert.match(fs.readFileSync(path.join(unitDir, unit), 'utf8'), /^SyslogLevel=notice$/m, unit);
  }
});
