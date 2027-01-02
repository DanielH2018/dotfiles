// Tests for M12 slices 1-2: the retention manifest data file + the sweeper
// (executable_retention-sweep, a single-file Python script).
//
// Slice 1's guarantee was that no delete code path existed at all, asserted structurally.
// Slice 2 introduces exactly one, so the structural assertions change shape rather than
// disappearing: what is now pinned is that the delete path is *reachable only* under
// --apply, only for the four rows the spec names (G2, G12, G16, G17), and only for a
// plain file — and that rotate/truncate/move still do not exist anywhere (spec §7: they
// are slice 3).
//
// The behavioural half matters more than the structural half here, because "it deleted
// the wrong thing" is the failure that costs something. Each gate — the flag, the row
// set, the grace floor, pid liveness, the live-sibling proof — gets a fixture that
// survives when the gate holds.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync, spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { skipUnless } = require('./lib/probe');
const { srcPath } = require('./lib/paths');

const SWEEP = srcPath('dot_local', 'bin', 'executable_retention-sweep');
const MANIFEST = srcPath('private_dot_claude', 'retention-manifest.json');

const skip = skipUnless('python3');

// Every fixture manifest is written into its own scratch root, so that root is also the
// right sandbox for everything else the sweeper touches.
//
// This isolates HOME as well as the individual seams, and the belt-and-braces is not
// theoretical: eight --apply tests here passed RETENTION_MANIFEST but not
// RETENTION_STATE_DIR, so the run marker was written to the developer's REAL
// ~/.claude/.retention-sweep-last-run, and the real $XDG_RUNTIME_DIR lock was taken for
// the duration. The second one is the dangerous half — the suite and the hourly timer
// contend for the same lock, so running tests could make a scheduled sweep skip itself.
// Overriding HOME means a seam added later that this helper does not know about still
// cannot reach outside the scratch directory.
function runSweep(manifestPath, args = [], extraEnv = {}) {
  const home = path.dirname(manifestPath);
  return execFileSync('python3', [SWEEP, ...args], {
    env: {
      ...process.env,
      HOME: home,
      RETENTION_MANIFEST: manifestPath,
      RETENTION_STATE_DIR: home,
      RETENTION_LOCK: path.join(home, 'sweep.lock'),
      XDG_STATE_HOME: path.join(home, '.local', 'state'),
      ...extraEnv,
    },
    encoding: 'utf8', stdio: ['pipe', 'pipe', 'pipe'],
  });
}

const ago = (ms) => new Date(Date.now() - ms);

// Writes a file and backdates it, which is how every gate below is exercised: the grace
// floor and the 48h staleness window are both measured from mtime.
function aged(file, contents, ageMs) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, contents);
  if (ageMs) fs.utimesSync(file, ago(ageMs), ago(ageMs));
  return file;
}

const manifestFile = (root, rows) => {
  const p = path.join(root, 'manifest.json');
  fs.writeFileSync(p, JSON.stringify(rows));
  return p;
};

// --- Structural no-delete guarantee -----------------------------------------------

// The script's code with its module docstring, other triple-quoted strings and `#` comments
// blanked, so a structural assertion scans what runs and not the prose around it.
const codeOf = (file) => fs.readFileSync(file, 'utf8')
  .split('\n').slice(1).join('\n')
  .replace(/"""[\s\S]*?"""/g, '')
  .split('\n')
  .map((line) => line.replace(/#.*/, ''))
  .join('\n');

// A top-level `def name(...)`, from its signature to the next top-level statement.
const defOf = (code, name) => {
  const m = code.match(new RegExp(`^def ${name}\\([\\s\\S]*?(?=^\\S)`, 'm'));
  assert.ok(m, `${name} function not found`);
  return { body: m[0], start: m.index, end: m.index + m[0].length };
};

test('removal is exactly one file unlink, one tree remove, plus rmdir', () => {
  const codeOnly = codeOf(SWEEP);

  // Exactly two deletion call sites -- the file form and the directory form. Rotation's
  // generation drop is an os.replace overwrite, not a delete (see the next test), so this
  // count is unaffected by it.
  const unlinks = codeOnly.match(/\bos\.(unlink|remove|removedirs)\(/g) || [];
  assert.deepStrictEqual(unlinks, ['os.unlink('], `expected exactly one file-delete call site, found ${unlinks.join(' | ')}`);
  const trees = codeOnly.match(/\bshutil\.rmtree\(/g) || [];
  assert.strictEqual(trees.length, 1, `expected exactly one recursive-remove call site, found ${trees.length}`);
  assert.match(defOf(codeOnly, 'remove_file').body, /os\.unlink\(path\)/, 'the file form must unlink the one path it is given');
  assert.match(defOf(codeOnly, 'remove_tree').body, /shutil\.rmtree\(path\b/, 'the directory form must remove the one path it is given');

  // The empty-dir rule must use rmdir, which refuses a non-empty directory in the kernel
  // rather than trusting an emptiness check that could race a writer.
  assert.match(codeOnly, /\bos\.rmdir\(f\)/, 'prune-empty-dir must use rmdir, not a recursive remove');

  // Nothing is delegated to another process, so no rm/mv/tail can hide behind a shell. The
  // one exception reads the host label, with a fixed argv, inside local_host_name.
  const hostFn = defOf(codeOnly, 'local_host_name');
  assert.match(hostFn.body, /subprocess\.run\(\s*\[scutil, "--get", "LocalHostName"\]/, 'the one subprocess runs scutil --get LocalHostName');
  const outsideHost = codeOnly.slice(0, hostFn.start) + codeOnly.slice(hostFn.end);
  assert.doesNotMatch(outsideHost.replace(/^import subprocess$/m, ''), /\bsubprocess\b|\bos\.system\b|\bos\.exec|\bos\.popen\b/, 'the sweeper must not shell out');
  assert.doesNotMatch(codeOnly, /\bos\.system\b|\bos\.exec|\bos\.popen\b|shell=True/, 'not even the host label goes through a shell');
});

// Slice 3 deferred rotate/truncate entirely. Slice 4 implements them, so the guarantee
// narrows rather than disappears: the rename primitive may exist, but only inside the
// functions that implement rename-then-create-fresh, never reachable from the removal path
// or anywhere else. write_measurements (slice 4's measurement write-back) joins
// rotate_by_size and truncate_lines_file here for the same reason it joined them in the
// source: it is a third legitimate rename, not a leak.
test('rotate/truncate/measure primitives (os.replace, tail selection) exist only inside their own functions', () => {
  const codeOnly = codeOf(SWEEP);

  const rotateFn = defOf(codeOnly, 'rotate_by_size');
  const truncateFn = defOf(codeOnly, 'truncate_lines_file');
  const measureFn = defOf(codeOnly, 'write_measurements');
  assert.ok(rotateFn.start < truncateFn.start, 'rotate_by_size must be defined before truncate_lines_file');
  assert.ok(truncateFn.start < measureFn.start, 'truncate_lines_file must be defined before write_measurements');

  assert.match(rotateFn.body, /\bos\.replace\(/, 'rotate_by_size must rename for rename-then-create-fresh');
  assert.doesNotMatch(rotateFn.body, /_tail_offset\(/, 'rotate_by_size has no business reading lines');
  assert.match(truncateFn.body, /_tail_offset\(/, 'truncate_lines_file must select the kept lines with the tail helper');
  assert.match(truncateFn.body, /\bos\.replace\(tmp, f\)/, 'truncate_lines_file must rename the temp file atomically over the original');
  assert.match(measureFn.body, /\bos\.replace\(tmp, out\)/, 'write_measurements must rename the temp file atomically over the measurements file');
  assert.doesNotMatch(measureFn.body, /_tail_offset\(/, 'write_measurements has no business reading lines');

  // Outside these three functions, none of the primitives that would let a rule rewrite a
  // file in place may appear. "truncate-lines"/"rotate-size" are rule-name literals, not
  // the primitive itself, so they are stripped before scanning for leaks. copyfileobj, the
  // one allowed copy, lives inside truncate_lines_file and is cut out with it.
  const outside = [measureFn, truncateFn, rotateFn]
    .sort((a, b) => b.start - a.start)
    .reduce((acc, fn) => acc.slice(0, fn.start) + acc.slice(fn.end), codeOnly)
    .replace(/truncate-lines/g, '').replace(/rotate-size/g, '');
  const primitive = /\bos\.(replace|rename|truncate|ftruncate|link|symlink|write|pwrite|sendfile)\b|\bshutil\.(move|copy\w*)\b|\.truncate\(/;
  const leaked = outside.match(primitive);
  assert.strictEqual(leaked, null, `found a rotate/truncate/measure primitive outside its function: ${leaked && leaked[0]}`);
});

// Recursive removal is the sharpest edge slice 3 adds, so its guard is pinned in source
// as well as in behaviour: remove_tree must be unreachable without contained() having passed.
test('recursive removal is gated behind the containment check', () => {
  const codeOnly = codeOf(SWEEP);
  const guardAt = codeOnly.indexOf('if not contained(prefix, f)');
  const rmAt = codeOnly.indexOf('remove_tree(f)');
  assert.ok(guardAt > -1, 'the containment guard is missing');
  assert.ok(rmAt > guardAt, 'remove_tree must come after the containment guard, not before it');
  assert.match(defOf(codeOnly, 'contained').body, /if os\.path\.islink\(entry\):\s*return False/, 'contained() must refuse a symlink outright');
});

test('the only files the sweeper writes are the run marker, the measurements file, the lock, and the rotate/truncate temp files', () => {
  const codeOnly = codeOf(SWEEP);
  const writes = [...codeOnly.matchAll(/(?<![.\w])open\(\s*([^,]+?)\s*,\s*"([^"]*)"/g)]
    .filter(([, , mode]) => /[wax+]/.test(mode))
    .map(([, target]) => target);
  // Allowed: truncate_lines_file's own `tmp` and the measurements write-back's `tmp`
  // (rename-then-replace: written once in the same directory as the file it will replace,
  // never left behind on success), and the run marker.
  const bad = writes.filter((t) => t !== 'tmp' && t !== 'cfg["marker"]');
  assert.deepStrictEqual(bad, [], 'the marker and the two temp files are the only real files the sweeper may open for writing');
  assert.ok(writes.includes('cfg["marker"]'), 'non-vacuity: the marker write must still be found by this scan');
  // os.open is the lock descriptor (a zero-byte mutex, not data) and rotation's fresh file.
  const raw = [...codeOnly.matchAll(/\bos\.open\(\s*([^,]+?)\s*,/g)].map(([, target]) => target);
  assert.deepStrictEqual(raw.sort(), ['f', 'lock'], 'os.open may create only the lock and the fresh rotated-in file');
  // No append anywhere: an append is how a log grows without bound, which is the very
  // thing this module exists to prevent. The marker is overwritten each run, and the temp
  // files are written once, never appended to.
  assert.doesNotMatch(codeOnly, /O_APPEND|"a[b+]?"|'a[b+]?'/, 'the sweeper must never append to a file');
});

// The row set is the blast radius. Reading it from the manifest would mean adding a row
// could grant itself a delete path; keeping it in the source means widening it is a
// reviewable edit. Rotation gets its own, separate row set for the same reason, and
// staying out of APPLY_ROWS is what keeps --apply alone from ever touching it.
test('the acting and rotating row sets are source literals covering their rules and no others', () => {
  const src = fs.readFileSync(SWEEP, 'utf8');

  const m = src.match(/^APPLY_ROWS = "([^"]*)"/m);
  assert.ok(m, 'APPLY_ROWS literal not found');
  const rows = m[1].trim().split(/\s+/).sort();
  assert.deepStrictEqual(rows,
    ['G1', 'G12', 'G14', 'G15', 'G16', 'G17', 'G2', 'G20', 'G21', 'G3', 'G4', 'G5', 'G6', 'G7'].sort());

  // The rotate/truncate rows must never be reachable through --apply alone.
  for (const deferred of ['G8', 'G9', 'G10', 'G11', 'G13']) {
    assert.ok(!rows.includes(deferred), `${deferred} is a rotate/truncate row and must not act under --apply alone`);
  }
  assert.strictEqual((codeOf(SWEEP).match(/^APPLY_ROWS\s*=/gm) || []).length, 1, 'the row set must be assigned exactly once, from the literal');

  const mr = src.match(/^ROTATE_ROWS = "([^"]*)"/m);
  assert.ok(mr, 'ROTATE_ROWS literal not found');
  const rotateRows = mr[1].trim().split(/\s+/).sort();
  assert.deepStrictEqual(rotateRows, ['G10', 'G13', 'G19', 'G22', 'G8', 'G9'].sort());
  assert.ok(!rotateRows.includes('G11'),
    'G11 stays cwd-skipped at runtime for every rule and must not gain a rotate row');
  assert.strictEqual((codeOf(SWEEP).match(/^ROTATE_ROWS\s*=/gm) || []).length, 1, 'the rotate row set must be assigned exactly once, from the literal');
});

// --- Manifest shape ----------------------------------------------------------------

// G18 (cmdparse-shadow.jsonl, the M02 census sink) left with its writer: claude-guard slice 6
// deleted block-dangerous-bash.sh, so nothing appends to that log any more and the row is
// gone rather than renumbered. G20 and G21 replaced the SessionStart artifact prune hook.
test('manifest has all 23 rows (the 19-row spec table plus G19-G22, minus G18) with required schema fields', () => {
  const manifest = JSON.parse(fs.readFileSync(MANIFEST, 'utf8'));
  assert.strictEqual(manifest.length, 23);
  const ids = manifest.map((r) => r.id).sort();
  const expected = ['N1', 'N2', ...Array.from({ length: 22 }, (_, i) => `G${i + 1}`)]
    .filter((id) => id !== 'G18')
    .sort();
  assert.deepStrictEqual(ids, expected);
  for (const row of manifest) {
    for (const field of ['path', 'kind', 'rule', 'owner', 'finding']) {
      assert.ok(field in row, `row ${row.id} missing required field ${field}`);
    }
  }
});

// --- Behavioral: dry run reports, never touches fixtures ----------------------------

test('dry run reports matches but leaves every fixture path untouched', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-fixture-');
  const sessionEnvDir = path.join(root, 'session-env', 'aged-empty-uuid');
  fs.mkdirSync(sessionEnvDir, { recursive: true });
  const oldTime = new Date(Date.now() - 3 * 86400 * 1000);
  fs.utimesSync(sessionEnvDir, oldTime, oldTime);

  const deadPidFile = path.join(root, 'sessions', '999999.json');
  fs.mkdirSync(path.dirname(deadPidFile), { recursive: true });
  fs.writeFileSync(deadPidFile, '{}');
  fs.utimesSync(deadPidFile, oldTime, oldTime);

  const logFile = path.join(root, 'logs', 'sessions.log');
  fs.mkdirSync(path.dirname(logFile), { recursive: true });
  fs.writeFileSync(logFile, 'x'.repeat(2_000_000));

  const fixtureManifest = path.join(root, 'manifest.json');
  fs.writeFileSync(fixtureManifest, JSON.stringify([
    { id: 'F1', path: path.join(root, 'session-env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir', cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'test' },
    { id: 'F2', path: path.join(root, 'sessions', '*.json'), kind: 'file-glob', rule: 'prune-dead-pid', cap: 'kill -0 fails', grace: '1h', owner: 'retention-sweep', finding: 'test' },
    { id: 'F3', path: logFile, kind: 'file', rule: 'rotate-size', cap: '1MB, keep 3 gen', grace: null, owner: 'retention-sweep', finding: 'test' },
  ]));

  const before = {
    sessionEnv: fs.statSync(sessionEnvDir).mtimeMs,
    deadPid: fs.readFileSync(deadPidFile, 'utf8'),
    log: fs.readFileSync(logFile, 'utf8'),
  };

  const output = runSweep(fixtureManifest);

  assert.match(output, /DRY RUN/);
  assert.match(output, /F1: .*matched=1/);
  assert.match(output, /F2: .*matched=1/);
  assert.match(output, /F3: .*matched=1/);

  // The load-bearing assertion: every fixture is byte-for-byte/timestamp identical.
  assert.strictEqual(fs.statSync(sessionEnvDir).mtimeMs, before.sessionEnv, 'empty dir was touched');
  assert.strictEqual(fs.readFileSync(deadPidFile, 'utf8'), before.deadPid, 'dead-pid file was touched');
  assert.strictEqual(fs.readFileSync(logFile, 'utf8'), before.log, 'log file was touched/rotated');
});

test('native and self-managed rows are reported as no-op, never scanned for deletion', { skip }, () => {
  // A scratch fixture, not the real MANIFEST: runSweep() isolates HOME/state/lock to
  // dirname(manifestPath), and this test was the one caller that passed MANIFEST
  // directly — every run took the real lock at home/private_dot_claude/sweep.lock and,
  // after the measured write-back below, would have rewritten the real
  // retention-manifest.json in place too. See "the measured write-back never touches
  // the real manifest" for the regression test this fixes.
  const root = scratch(os.tmpdir(), 'retention-native-');
  const m = manifestFile(root, [
    { id: 'N1', path: '~/.claude/projects/**/*.jsonl', kind: 'file-glob', rule: 'native', cap: 'cleanupPeriodDays=30', grace: null, owner: 'Claude Code binary', finding: 'test' },
    { id: 'N2', path: '~/.claude/backups/*', kind: 'file-glob', rule: 'self-managed', cap: 'keep-last-5', grace: null, owner: 'Claude Code binary', finding: 'test' },
  ]);
  const output = runSweep(m);
  assert.match(output, /N1: rule=native -> no action/);
  assert.match(output, /N2: rule=self-managed -> no action/);
});

test('missing manifest fails closed with a clear error, not a crash mid-scan', { skip }, () => {
  assert.throws(() => runSweep('/nonexistent/retention-manifest.json'));
});

// journald stores a unit's stderr at info, which a host keeping only notice and above drops.
// JOURNAL_STREAM names the stream journald reads; stderr is a file here so its dev:ino is known.
test('an error line carries the err priority prefix only when stderr is the journal', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-journal-');
  const stderrOf = (env) => {
    const errPath = path.join(root, 'stderr');
    const fd = fs.openSync(errPath, 'w');
    const { dev, ino } = fs.fstatSync(fd);
    const stream = env === 'journal' ? `${dev}:${ino}` : '';
    try {
      spawnSync('python3', [SWEEP], {
        env: { ...process.env, HOME: root, RETENTION_MANIFEST: '/nonexistent/m.json', JOURNAL_STREAM: stream },
        stdio: ['ignore', 'ignore', fd],
      });
    } finally {
      fs.closeSync(fd);
    }
    return fs.readFileSync(errPath, 'utf8');
  };

  assert.match(stderrOf('journal'), /^<3>retention-sweep: manifest not found/);
  assert.match(stderrOf('terminal'), /^retention-sweep: manifest not found/);
});

test('a grace the sweeper cannot parse makes nothing eligible', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-badgrace-');
  const f = aged(path.join(root, 'sessions', '999999.json'), '{}', 7 * 86400 * 1000);
  for (const grace of ['soon', '1w', '-1h']) {
    const m = manifestFile(root, [{
      id: 'G2', path: path.join(root, 'sessions', '*.json'), kind: 'file-glob', rule: 'prune-dead-pid',
      cap: 'kill -0 fails', grace, owner: 'retention-sweep', finding: 'test',
    }]);
    runSweep(m, ['--apply']);
    assert.ok(fs.existsSync(f), `grace=${grace} must keep the file`);
  }
});

// --- Slice 2: the delete path, one test per gate -------------------------------------

const DEAD_PID = 999999;
const deadPidRow = (id, glob) => ({
  id, path: glob, kind: 'file-glob', rule: 'prune-dead-pid',
  cap: 'kill -0 fails', grace: '1h', owner: 'retention-sweep', finding: 'test',
});

test('--apply prunes a dead-pid file, and each of the three filename shapes is understood', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-apply-');
  const week = 7 * 86400 * 1000;
  const session = aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', week);
  const fzfport = aged(path.join(root, `.agentview-fzfport.${DEAD_PID}`), '4321', week);
  const tmpjson = aged(path.join(root, `.claude.json.tmp.${DEAD_PID}.a1b2`), '{}', week);

  const m = manifestFile(root, [
    deadPidRow('G2', path.join(root, 'sessions', '*.json')),
    deadPidRow('G16', path.join(root, '.agentview-fzfport.*')),
    deadPidRow('G17', path.join(root, '.claude.json.tmp.*')),
  ]);

  const out = runSweep(m, ['--apply']);
  assert.match(out, /retention-sweep — APPLY/);
  for (const f of [session, fzfport, tmpjson]) {
    assert.ok(!fs.existsSync(f), `${path.basename(f)} should have been pruned`);
  }
  assert.match(out, /Pruned 3 entries/);
});

test('without --apply the same dead-pid fixtures are only reported', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-noapply-');
  const f = aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  const out = runSweep(m);
  assert.ok(fs.existsSync(f), 'default run must delete nothing');
  assert.match(out, /matched=1/);
  assert.doesNotMatch(out, /pruned=/);
});

// Only a plain positive decimal is a pid. Anything else in a filename keeps the file.
test('a filename that does not spell a usable pid is kept', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-oddpid-');
  const names = ['0', '007', '-5', '1e3', '99999999999999999999'];
  const files = names.map((n) => aged(path.join(root, 'sessions', `${n}.json`), '{}', 7 * 86400 * 1000));
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  runSweep(m, ['--apply']);
  for (const f of files) assert.ok(fs.existsSync(f), `${path.basename(f)} should have been kept`);
});

// The gate that matters most: a live session's own state file.
test('a live pid survives --apply', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-live-');
  const live = aged(path.join(root, 'sessions', `${process.pid}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  const out = runSweep(m, ['--apply']);
  assert.ok(fs.existsSync(live), 'a live pid must never be pruned');
  assert.match(out, new RegExp(`pid ${process.pid} is alive`));
});

test('the grace floor protects a dead-pid file that is too young', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-grace-');
  // Dead pid, so only the grace floor can save it. Two minutes old against grace=1h.
  const young = aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 2 * 60 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  const out = runSweep(m, ['--apply']);
  assert.ok(fs.existsSync(young), 'a file younger than grace must survive');
  assert.match(out, /younger than grace=1h/);
});

// Same rule, same shape, same age — only the row id differs. This is what pins the
// blast radius to the source-level set rather than to the rule name.
test('a row outside the slice-2 set is untouched even under --apply', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rowset-');
  const week = 7 * 86400 * 1000;
  const inSet = aged(path.join(root, 'in', `${DEAD_PID}.json`), '{}', week);
  const outSet = aged(path.join(root, 'out', `${DEAD_PID}.json`), '{}', week);
  const m = manifestFile(root, [
    deadPidRow('G2', path.join(root, 'in', '*.json')),
    deadPidRow('G99', path.join(root, 'out', '*.json')),
  ]);

  const out = runSweep(m, ['--apply']);
  assert.ok(!fs.existsSync(inSet), 'G2 is in the set and should have been pruned');
  assert.ok(fs.existsSync(outSet), 'G99 is not in the set and must be untouched');
  assert.match(out, /\[dry-run\] G99/);
});

test('a symlink matching the glob is reported, never followed or removed', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-symlink-');
  const outside = aged(path.join(root, 'outside.json'), 'precious', 7 * 86400 * 1000);
  const link = path.join(root, 'sessions', `${DEAD_PID}.json`);
  fs.mkdirSync(path.dirname(link), { recursive: true });
  fs.symlinkSync(outside, link);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  runSweep(m, ['--apply']);
  assert.ok(fs.existsSync(outside), 'the symlink target must never be removed');
  assert.ok(fs.lstatSync(link).isSymbolicLink(), 'the symlink itself must be left alone');
});

// --- G12: the stale duplicate ---------------------------------------------------------

const stale12 = (root, glob) => ({
  id: 'G12', path: glob, kind: 'file', rule: 'prune-stale-duplicate',
  cap: 'age>48h + mtime frozen + live sibling exists', grace: null,
  owner: 'retention-sweep (manual, slice 2)', finding: 'test',
});

test('the stale duplicate is pruned only once a newer live sibling proves it stale', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-dup-');
  const target = aged(path.join(root, 'home', 'permissions.json'), 'stale', 6 * 86400 * 1000);
  const sibling = aged(path.join(root, 'proj', 'permissions.json'), 'live', 0);
  const m = manifestFile(root, [stale12(root, target)]);

  const out = runSweep(m, ['--apply'], { RETENTION_SIBLING_CANDIDATES: sibling });
  assert.ok(!fs.existsSync(target), 'the stale duplicate should have been pruned');
  assert.ok(fs.existsSync(sibling), 'the live sibling must never be touched');
  assert.match(out, /live sibling is/);
});

test('with no newer sibling the duplicate is kept — staleness must be proven, not assumed', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-dup-nosib-');
  const target = aged(path.join(root, 'home', 'permissions.json'), 'stale', 6 * 86400 * 1000);
  // The only candidate is OLDER than the target, so nothing proves the target superseded.
  const sibling = aged(path.join(root, 'proj', 'permissions.json'), 'older', 9 * 86400 * 1000);
  const m = manifestFile(root, [stale12(root, target)]);

  const out = runSweep(m, ['--apply'], { RETENTION_SIBLING_CANDIDATES: sibling });
  assert.ok(fs.existsSync(target), 'without proof the duplicate must survive');
  assert.match(out, /no live sibling is newer/);
});

test('a duplicate younger than 48h is kept even with a newer sibling', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-dup-young-');
  const target = aged(path.join(root, 'home', 'permissions.json'), 'recent', 3600 * 1000);
  const sibling = aged(path.join(root, 'proj', 'permissions.json'), 'live', 0);
  const m = manifestFile(root, [stale12(root, target)]);

  const out = runSweep(m, ['--apply'], { RETENTION_SIBLING_CANDIDATES: sibling });
  assert.ok(fs.existsSync(target), 'a duplicate inside the 48h window must survive');
  assert.match(out, /newer than 48h/);
});

// --- Slice 3: age rules, empty dirs, containment, the lock, the marker ----------------

const ageRow = (id, glob, cap) => ({
  id, path: glob, kind: 'file-glob', rule: 'prune-age',
  cap, grace: '1h', owner: 'retention-sweep', finding: 'test',
});

test('prune-age removes an aged directory tree and keeps one inside the cap', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-age-');
  // G4's real shape: file-history/<uuid>/ holding content-addressed versions.
  const old = path.join(root, 'hist', 'old-uuid');
  aged(path.join(old, 'abc@v1'), 'v1', 20 * 86400 * 1000);
  fs.utimesSync(old, ago(20 * 86400 * 1000), ago(20 * 86400 * 1000));
  const recent = path.join(root, 'hist', 'recent-uuid');
  aged(path.join(recent, 'def@v1'), 'v1', 3 * 86400 * 1000);
  fs.utimesSync(recent, ago(3 * 86400 * 1000), ago(3 * 86400 * 1000));

  const m = manifestFile(root, [ageRow('G4', path.join(root, 'hist', '*'), '14d')]);
  const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });

  assert.ok(!fs.existsSync(old), 'the 20-day-old tree should have been removed');
  assert.ok(fs.existsSync(recent), 'the 3-day-old tree is inside the 14d cap and must survive');
  assert.match(out, /younger than cap=14d/);
});

// G15's real failure: the sandbox user's uv lock in sticky /tmp, which the kernel refuses
// to let the operator unlink. RETENTION_UID stands in for that other owner, since a test
// cannot chown a file to another user.
test('an entry another user owns is kept and is not an error', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-owner-');
  const tmp = path.join(root, 'tmp');
  const lock = aged(path.join(tmp, 'uv-0123456789abcdef.lock'), '', 3 * 86400 * 1000);
  fs.chmodSync(tmp, 0o1777);

  const m = manifestFile(root, [ageRow('G15', path.join(tmp, 'uv-*'), 'mtime+24h')]);
  const out = runSweep(m, ['--apply'], { RETENTION_UID: String(os.userInfo().uid + 1) });

  assert.ok(fs.existsSync(lock), 'another user\'s lock must survive');
  assert.match(out, /owned by uid \d+, not the sweeping user/);
  assert.match(out, /0 error\(s\)/);
});

test('prune-empty-dir removes an empty directory and never a populated one', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-empty-');
  const week = 7 * 86400 * 1000;
  const empty = path.join(root, 'env', 'empty-uuid');
  fs.mkdirSync(empty, { recursive: true });
  fs.utimesSync(empty, ago(week), ago(week));
  const full = path.join(root, 'env', 'full-uuid');
  aged(path.join(full, 'payload'), 'x', week);
  fs.utimesSync(full, ago(week), ago(week));

  const m = manifestFile(root, [{
    id: 'G1', path: path.join(root, 'env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir',
    cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'test',
  }]);
  const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });

  assert.ok(!fs.existsSync(empty), 'the empty directory should have been removed');
  assert.ok(fs.existsSync(path.join(full, 'payload')), 'a populated directory must be untouched');
  assert.match(out, /directory is not empty/);
});

// The guard that makes unattended recursive removal defensible.
test('a symlink inside the swept directory is refused, so its target survives', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-escape-');
  const precious = path.join(root, 'outside');
  aged(path.join(precious, 'keepme'), 'precious', 30 * 86400 * 1000);
  fs.utimesSync(precious, ago(30 * 86400 * 1000), ago(30 * 86400 * 1000));

  const link = path.join(root, 'hist', 'link-uuid');
  fs.mkdirSync(path.dirname(link), { recursive: true });
  fs.symlinkSync(precious, link);
  // Backdate the LINK itself, not its target: GNU stat does not follow symlinks, so a
  // freshly-created link would be held by the grace floor and never reach the
  // containment check this test exists to exercise.
  fs.lutimesSync(link, ago(30 * 86400 * 1000), ago(30 * 86400 * 1000));

  const m = manifestFile(root, [ageRow('G4', path.join(root, 'hist', '*'), '14d')]);
  const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });

  assert.ok(fs.existsSync(path.join(precious, 'keepme')), 'the symlink target must never be removed');
  assert.ok(fs.lstatSync(link).isSymbolicLink(), 'the symlink itself must be left alone');
  assert.match(out, /outside its glob prefix or a symlink/);
});

test('an unparseable cap refuses to act rather than falling back to a default', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-badcap-');
  const f = aged(path.join(root, 'hist', 'old-uuid'), 'x', 40 * 86400 * 1000);
  const m = manifestFile(root, [ageRow('G4', path.join(root, 'hist', '*'), 'fourteen days')]);

  const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });
  assert.ok(fs.existsSync(f), 'a cap the sweeper cannot parse must mean no action');
  assert.match(out, /cap not understood: fourteen days/);
});

// The critical constraint on this slice: the hourly timer already passes --apply, so
// rotate-size/truncate-lines must not become automatic just by being implemented. They
// only earn --apply's automatic reach once they have their own supervised --rotate runs,
// the same way the removal rules earned --apply in slice 2.
test('--apply alone leaves a rotate-size row completely untouched, even 2x over cap', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-deferred-');
  const log = path.join(root, 'sessions.log');
  fs.writeFileSync(log, 'x'.repeat(2_000_000));
  const m = manifestFile(root, [{
    id: 'G8', path: log, kind: 'file', rule: 'rotate-size', cap: '1MB, keep 3 gen',
    grace: null, owner: 'retention-sweep', finding: 'test',
  }]);

  const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });
  assert.strictEqual(fs.statSync(log).size, 2_000_000, '--apply alone must not rotate anything');
  assert.ok(!fs.existsSync(`${log}.1`), 'no rotation generation may be created');
  assert.match(out, /\[dry-run\] G8/);
});

// --- Slice 4: rotate-size and truncate-lines, gated behind --apply --rotate ----------

const rotateRow = (id, glob, cap) => ({
  id, path: glob, kind: 'file', rule: 'rotate-size',
  cap, grace: null, owner: 'retention-sweep', finding: 'test',
});
const truncateRow = (id, glob, cap) => ({
  id, path: glob, kind: 'file', rule: 'truncate-lines',
  cap, grace: null, owner: 'retention-sweep', finding: 'test',
});
const countLines = (p) => fs.readFileSync(p, 'utf8').split('\n').filter((l) => l.length).length;

test('rotate-size: --apply --rotate is required together; --rotate alone (no --apply) does nothing', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-gate-');
  const log = path.join(root, 'sessions.log');
  fs.writeFileSync(log, 'x'.repeat(2_000_000));
  const m = manifestFile(root, [rotateRow('G8', log, '1MB, keep 3 gen')]);

  const out = runSweep(m, ['--rotate']);
  assert.strictEqual(fs.statSync(log).size, 2_000_000, '--rotate without --apply must not rotate');
  assert.ok(!fs.existsSync(`${log}.1`), 'no rotation generation may be created');
  assert.match(out, /\[dry-run\] G8/);

  const out2 = runSweep(m, ['--apply', '--rotate']);
  assert.match(out2, /\[rotate\] G8/);
  assert.strictEqual(fs.statSync(log).size, 0, 'the current file must be fresh after rotation');
  assert.ok(fs.existsSync(`${log}.1`), 'the rotated generation must exist');
  assert.strictEqual(fs.statSync(`${log}.1`).size, 2_000_000, 'no data lost in the rotated generation');
});

test('rotate-size leaves a file under cap untouched even with --apply --rotate', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-undercap-');
  const log = path.join(root, 'sessions.log');
  fs.writeFileSync(log, 'small');
  const m = manifestFile(root, [rotateRow('G8', log, '1MB, keep 3 gen')]);

  const out = runSweep(m, ['--apply', '--rotate']);
  assert.ok(!fs.existsSync(`${log}.1`), 'a file under cap must not be rotated');
  assert.strictEqual(fs.readFileSync(log, 'utf8'), 'small');
  assert.match(out, /under cap=1MB, keep 3 gen/);
});

test('rotate-size shifts generations and drops the oldest', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-gens-');
  const log = path.join(root, 'sessions.log');
  fs.writeFileSync(log, 'x'.repeat(2_000_000));
  fs.writeFileSync(`${log}.1`, 'gen1-content\n');
  fs.writeFileSync(`${log}.2`, 'gen2-content\n');
  fs.writeFileSync(`${log}.3`, 'gen3-content-must-be-dropped\n');
  const m = manifestFile(root, [rotateRow('G8', log, '1MB, keep 3 gen')]);

  runSweep(m, ['--apply', '--rotate']);
  assert.strictEqual(fs.statSync(log).size, 0, 'the current file must be fresh');
  assert.strictEqual(fs.readFileSync(`${log}.1`, 'utf8'), 'x'.repeat(2_000_000), 'the old current became .1');
  assert.strictEqual(fs.readFileSync(`${log}.2`, 'utf8'), 'gen1-content\n', 'the old .1 shifted to .2');
  assert.strictEqual(fs.readFileSync(`${log}.3`, 'utf8'), 'gen2-content\n', 'the old .2 shifted to .3, dropping the old .3');
});

// Mirrors the spec's own fixture (M12 spec section 6): current file is fresh/empty after
// rotation, a .1 sibling exists, and the line count across current + .1 equals the
// pre-rotation total exactly -- a race can only interleave lines into the old segment,
// never lose them.
test('rotate-size: no data loss -- line count across current + .1 equals the pre-rotation total', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-nodataloss-');
  const log = path.join(root, 'sessions.log');
  // Padded to 50 bytes/line so 30000 lines comfortably clears the 1MB cap (short lines
  // like "line 42" wouldn't: 30000 * ~8 bytes is well under 1MB).
  const content = Array.from({ length: 30000 }, (_, i) => `line ${i.toString().padStart(6, '0')}`.padEnd(50, '-')).join('\n') + '\n';
  fs.writeFileSync(log, content);
  assert.ok(fs.statSync(log).size > 1024 * 1024, 'test setup: fixture must exceed the 1MB cap');
  const preLineCount = countLines(log);
  const m = manifestFile(root, [rotateRow('G8', log, '1MB, keep 3 gen')]);

  runSweep(m, ['--apply', '--rotate']);
  const curLines = fs.existsSync(log) ? countLines(log) : 0;
  const g1Lines = countLines(`${log}.1`);
  assert.strictEqual(curLines, 0, 'the current file must be fresh/empty after rotation');
  assert.strictEqual(curLines + g1Lines, preLineCount, 'no line lost across current + .1');
});

test('rotate-size preserves the file mode across rotation', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-mode-');
  const log = path.join(root, 'daemon.log');
  fs.writeFileSync(log, 'x'.repeat(1_500_000));
  fs.chmodSync(log, 0o600);
  const m = manifestFile(root, [rotateRow('G9', log, '1MB, keep 3 gen')]);

  runSweep(m, ['--apply', '--rotate']);
  assert.strictEqual(fs.statSync(log).mode & 0o777, 0o600, 'the fresh current file must keep the original mode');
  assert.strictEqual(fs.statSync(`${log}.1`).mode & 0o777, 0o600, 'the rotated generation must keep the original mode');
});

test('an unparseable rotate-size cap refuses to act rather than falling back to a default', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-rotate-badcap-');
  const log = path.join(root, 'sessions.log');
  fs.writeFileSync(log, 'x'.repeat(2_000_000));
  const m = manifestFile(root, [rotateRow('G8', log, 'one megabyte')]);

  const out = runSweep(m, ['--apply', '--rotate']);
  assert.strictEqual(fs.statSync(log).size, 2_000_000, 'an unparseable cap must mean no rotation');
  assert.ok(!fs.existsSync(`${log}.1`));
  assert.match(out, /cap not understood: one megabyte/);
});

test('truncate-lines: --apply alone leaves a 2x-over-cap file untouched; --apply --rotate truncates it', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-truncate-gate-');
  const log = path.join(root, 'history.jsonl');
  const lines = Array.from({ length: 4000 }, (_, i) => `{"n":${i}}`);
  fs.writeFileSync(log, lines.join('\n') + '\n');
  const before = fs.readFileSync(log, 'utf8');
  const m = manifestFile(root, [truncateRow('G13', log, 'keep last 2000')]);

  const out1 = runSweep(m, ['--apply']);
  assert.strictEqual(fs.readFileSync(log, 'utf8'), before, '--apply alone must not truncate');
  assert.match(out1, /\[dry-run\] G13/);

  const out2 = runSweep(m, ['--apply', '--rotate']);
  assert.match(out2, /\[rotate\] G13/);
  assert.strictEqual(countLines(log), 2000, 'must keep exactly the last 2000 lines');
});

test('truncate-lines keeps exactly the last N lines and preserves mode', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-truncate-');
  const log = path.join(root, 'history.jsonl');
  const lines = Array.from({ length: 6000 }, (_, i) => `{"n":${i}}`);
  fs.writeFileSync(log, lines.join('\n') + '\n');
  fs.chmodSync(log, 0o600);
  const m = manifestFile(root, [truncateRow('G13', log, 'keep last 5000')]);

  runSweep(m, ['--apply', '--rotate']);
  const kept = fs.readFileSync(log, 'utf8').split('\n').filter((l) => l.length);
  assert.strictEqual(kept.length, 5000, 'must keep exactly the last 5000 lines');
  assert.strictEqual(kept[0], '{"n":1000}', 'must keep the tail, not the head');
  assert.strictEqual(kept[kept.length - 1], '{"n":5999}', 'must keep up to the very last line');
  assert.strictEqual(fs.statSync(log).mode & 0o777, 0o600, 'mode must be preserved across truncation');
});

test('truncate-lines leaves a file under cap untouched', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-truncate-undercap-');
  const log = path.join(root, 'reap-origin.log');
  const content = Array.from({ length: 10 }, (_, i) => `l${i}`).join('\n') + '\n';
  fs.writeFileSync(log, content);
  const m = manifestFile(root, [truncateRow('G10', log, 'keep last 2000')]);

  const out = runSweep(m, ['--apply', '--rotate']);
  assert.strictEqual(fs.readFileSync(log, 'utf8'), content, 'a file under cap must be untouched');
  assert.match(out, /under cap=keep last 2000/);
});

test('an unparseable truncate-lines cap refuses to act rather than falling back to a default', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-truncate-badcap-');
  const log = path.join(root, 'history.jsonl');
  const content = Array.from({ length: 100 }, (_, i) => `l${i}`).join('\n') + '\n';
  fs.writeFileSync(log, content);
  const m = manifestFile(root, [truncateRow('G13', log, 'a lot')]);

  const out = runSweep(m, ['--apply', '--rotate']);
  assert.strictEqual(fs.readFileSync(log, 'utf8'), content, 'an unparseable cap must mean no truncation');
  assert.match(out, /cap not understood: a lot/);
});

test('the run marker records the counts and is overwritten, never appended', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-marker-');
  aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);

  runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });
  const markerPath = path.join(root, '.retention-sweep-last-run');
  const first = JSON.parse(fs.readFileSync(markerPath, 'utf8'));
  assert.strictEqual(first.entries_pruned, 1);
  assert.strictEqual(first.errors, 0);
  assert.ok(first.timestamp, 'the marker must carry a timestamp');

  // A second run finds nothing; the marker must be replaced, not grown.
  runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root });
  const second = JSON.parse(fs.readFileSync(markerPath, 'utf8'));
  assert.strictEqual(second.entries_pruned, 0, 'the marker must reflect the latest run only');
});

// The timer and a hand-run sweep can collide. Contention must be a quiet no-op, not a
// failed unit and not two sweeps racing over the same directories.
// `skip` carries a reason string; the flock probe needs its own, or this reports as a bare
// "# SKIP" — the only one of the suite's skips that never said why it sat out.
test('a second sweep exits cleanly while another holds the lock', { skip: skip || skipUnless('bash', 'flock'), timeout: 20000 }, () => {
  const root = scratch(os.tmpdir(), 'retention-lock-');
  const f = aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);
  const lock = path.join(root, 'sweep.lock');

  // Hold the lock from an unrelated process, then confirm it really is held before
  // running the sweeper — no sleep-and-hope.
  const holder = spawn('bash', ['-c', `exec 9>"${lock}"; flock 9; sleep 10`], { detached: true, stdio: 'ignore' });
  try {
    let held = false;
    for (let i = 0; i < 100 && !held; i += 1) {
      const r = spawnSync('bash', ['-c', `flock -n "${lock}" -c true`]);
      held = r.status !== 0;
      if (!held) spawnSync('bash', ['-c', 'sleep 0.05']);
    }
    assert.ok(held, 'setup: could not get the holder to take the lock');

    const failed = path.join(root, '.local', 'state', 'retention-sweep', 'failed');
    fs.mkdirSync(path.dirname(failed), { recursive: true });
    fs.writeFileSync(failed, '2026-11-14T03:00:00Z\n');
    const out = runSweep(m, ['--apply'], { RETENTION_STATE_DIR: root, RETENTION_LOCK: lock });
    assert.match(out, /another sweep is running/);
    assert.ok(fs.existsSync(f), 'the blocked sweep must not have deleted anything');
    assert.ok(fs.existsSync(failed), 'a skipped sweep must not clear the failure record');
  } finally {
    try { process.kill(-holder.pid, 9); } catch { /* already gone */ }
  }
});

test('a clean --apply run clears the failure record', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-failed-');
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);
  const failed = path.join(root, '.local', 'state', 'retention-sweep', 'failed');
  fs.mkdirSync(path.dirname(failed), { recursive: true });
  fs.writeFileSync(failed, '2026-11-14T03:00:00Z\n');
  runSweep(m);
  assert.ok(fs.existsSync(failed), 'a dry run proves nothing about --apply');
  runSweep(m, ['--apply']);
  assert.ok(!fs.existsSync(failed));
});

// The suite runs on the same machine the sweeper maintains, and an hourly timer runs the
// real thing. A test that reaches the real ~/.claude does not just make a mess: it
// contends for the sweep lock, so it can silently cause a scheduled sweep to skip.
test('running the suite never touches the real home or the real lock', { skip }, () => {
  const realMarker = path.join(os.homedir(), '.claude', '.retention-sweep-last-run');
  const realLock = path.join(process.env.XDG_RUNTIME_DIR || '/tmp', 'retention-sweep.lock');
  const stamp = (p) => (fs.existsSync(p) ? fs.statSync(p).mtimeMs : null);
  const before = { marker: stamp(realMarker), lock: stamp(realLock) };

  const root = scratch(os.tmpdir(), 'retention-isolation-');
  aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2', path.join(root, 'sessions', '*.json'))]);
  runSweep(m, ['--apply']);

  assert.strictEqual(stamp(realMarker), before.marker, 'a test wrote the real run marker');
  assert.strictEqual(stamp(realLock), before.lock, 'a test took the real sweep lock');
  assert.ok(fs.existsSync(path.join(root, '.retention-sweep-last-run')),
    'the marker should have landed inside the scratch home instead');
});

// --- Slice 4: measurements written to the sweep's own state file ----------------------
//
// The manifest's notes fields ("1180 dirs, 4.7M dirents", "measured 2026-07-30") were
// hand-typed once and never updated. Every row the sweep scans already produces a live
// match count and byte total (`count`/`bytes` in the loop above); the sweep records them
// in $RETENTION_STATE_DIR/.retention-sweep-measured.json, keyed by row id. It used to
// write them into the manifest, but chezmoi deploys the manifest, so once the hourly
// timer ran the deployed copy never matched the source again and every `chezmoi apply`
// stopped to ask about it. The second test is the regression guard for that.

const measuredOf = (root) => JSON.parse(fs.readFileSync(path.join(root, '.retention-sweep-measured.json'), 'utf8'));

test('a sweep run records at/count/bytes for a processed row in the state file', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-measure-');
  fs.mkdirSync(path.join(root, 'env', 'a'), { recursive: true });
  fs.mkdirSync(path.join(root, 'env', 'b'), { recursive: true });
  const m = manifestFile(root, [{
    id: 'G1', path: path.join(root, 'env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir',
    cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'test',
    notes: 'stale hand-typed note',
  }]);

  runSweep(m);

  const measured = measuredOf(root).G1;
  assert.ok(measured, 'expected a G1 entry in the measurements file after the run');
  assert.strictEqual(measured.count, 2, 'both directories should have been counted');
  assert.strictEqual(measured.bytes, 0, 'empty directories contribute no bytes');
  assert.match(measured.at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/, 'at must be an ISO-8601 UTC timestamp');
});

test('a sweep run leaves the manifest byte-identical', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-measure-preserve-');
  fs.mkdirSync(path.join(root, 'env', 'a'), { recursive: true });
  const m = manifestFile(root, [{
    id: 'G1', path: path.join(root, 'env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir',
    cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'A19-09, A19-05',
    notes: '1180 dirs, 4.7M dirents, 0 files in any',
  }]);
  const before = fs.readFileSync(m, 'utf8');

  runSweep(m);
  runSweep(m, ['--apply']);

  assert.strictEqual(fs.readFileSync(m, 'utf8'), before, 'chezmoi deploys the manifest, so the sweep must never edit it');
});

test('a native/self-managed row is never measured', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-measure-native-');
  const m = manifestFile(root, [
    { id: 'N1', path: '~/.claude/projects/**/*.jsonl', kind: 'file-glob', rule: 'native', cap: 'x', grace: null, owner: 'Claude Code binary', finding: 'test' },
  ]);

  runSweep(m);

  const file = path.join(root, '.retention-sweep-measured.json');
  assert.ok(!fs.existsSync(file) || measuredOf(root).N1 === undefined, 'native rows are out of scope for this sweeper');
});

test('running the suite never rewrites the real retention-manifest.json', { skip }, () => {
  const before = fs.readFileSync(MANIFEST, 'utf8');
  const root = scratch(os.tmpdir(), 'retention-measure-isolation-');
  fs.mkdirSync(path.join(root, 'env', 'a'), { recursive: true });
  const m = manifestFile(root, [{
    id: 'G1', path: path.join(root, 'env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir',
    cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'test',
  }]);

  runSweep(m);

  assert.strictEqual(fs.readFileSync(MANIFEST, 'utf8'), before,
    'a scratch-isolated sweep must never touch the tracked manifest — RETENTION_MANIFEST scopes the write-back same as every other seam');
});

test('an unknown argument is refused rather than ignored', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-badflag-');
  const m = manifestFile(root, []);
  try {
    runSweep(m, ['--force']);
    assert.fail('expected a non-zero exit');
  } catch (e) {
    assert.strictEqual(e.status, 2);
    assert.match(String(e.stderr), /unknown argument --force/);
  }
});

// --- Globbing and byte totals -------------------------------------------------------------
// G5's `tasks/**/.lock` needs `**` to reach hidden entries and to stay out of linked
// directories, and the byte totals are apparent sizes as `du -sb` counts them.

test('a `**` glob reaches hidden files at every depth, and does not descend through a symlinked directory', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-globstar-');
  const week = 20 * 86400 * 1000;
  const top = aged(path.join(root, 'tasks', '.lock'), '', week);
  const nested = aged(path.join(root, 'tasks', 'a', 'b', '.lock'), '', week);
  const hiddenDir = aged(path.join(root, 'tasks', '.hid', '.lock'), '', week);
  const fresh = aged(path.join(root, 'tasks', 'c', '.lock'), '', 60 * 1000);
  const behindLink = aged(path.join(root, 'elsewhere', 'deep', '.lock'), '', week);
  aged(path.join(root, 'elsewhere', '.lock'), '', week);
  fs.symlinkSync(path.join(root, 'elsewhere'), path.join(root, 'tasks', 'linked'));
  const m = manifestFile(root, [ageRow('G5', path.join(root, 'tasks', '**', '.lock'), '14d')]);

  const out = runSweep(m, ['--apply']);
  for (const f of [top, nested, hiddenDir]) assert.ok(!fs.existsSync(f), `${path.relative(root, f)} should have been pruned`);
  assert.ok(fs.existsSync(fresh), 'a lock inside the cap must survive');
  assert.ok(fs.existsSync(behindLink), '`**` must not walk through a symlink into another tree');
  // matched=4, not 5: the link's own direct child is not listed either.
  assert.match(out, /G5: .*matched=4 .*pruned=3 /);
});

test('a manifest id that merely contains an acting id is not an acting row', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-idtoken-');
  const f = aged(path.join(root, 'sessions', `${DEAD_PID}.json`), '{}', 7 * 86400 * 1000);
  const m = manifestFile(root, [deadPidRow('G2 G3', path.join(root, 'sessions', '*.json'))]);

  const out = runSweep(m, ['--apply']);
  assert.ok(fs.existsSync(f), 'a row id is matched as a whole token, never as a substring of the row set');
  assert.match(out, /\[dry-run\] G2 G3/);
});

test('directory bytes are apparent file bytes: a hard link counts once and directories add nothing', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-bytes-');
  const dir = path.join(root, 'env', 'tree');
  aged(path.join(dir, 'sub', 'a'), 'x'.repeat(100));
  aged(path.join(dir, 'b'), 'y'.repeat(50));
  fs.linkSync(path.join(dir, 'b'), path.join(dir, 'sub', 'b-link'));
  const m = manifestFile(root, [{
    id: 'G1', path: path.join(root, 'env', '*'), kind: 'dir-glob', rule: 'prune-empty-dir',
    cap: 'unconditional once eligible', grace: '1h', owner: 'retention-sweep', finding: 'test',
  }]);

  runSweep(m);

  assert.strictEqual(measuredOf(root).G1.bytes, 150);
});

// --- G20/G21: the artifact rows that replaced the SessionStart prune hook -------------
// Each case is one rule prune-artifacts.sh kept. The rows' window, host label and star
// list come from variables a Claude session exports, so the ambient copies are dropped
// here: a test run from a session would otherwise sweep under the real ones.

const DAY = 86400 * 1000;
const ARTIFACT_VARS = ['CLAUDE_ARTIFACT_RETENTION_DAYS', 'CLAUDE_ARTIFACTS_HOST', 'CLAUDE_ARTIFACT_STARS_FILE'];

const artifactRow = (root, extra = {}) => ({
  id: 'G20', path: path.join(root, 'artifacts', '**', '*'), kind: 'file-glob', rule: 'prune-age',
  cap: '30d', cap_env: 'CLAUDE_ARTIFACT_RETENTION_DAYS', files_only: true,
  keep: ['executable', 'pinned', 'starred'], grace: '1h', owner: 'retention-sweep', finding: 'test',
  ...extra,
});

function sweepArtifacts(root, rows, env = {}) {
  const saved = Object.fromEntries(ARTIFACT_VARS.map((k) => [k, process.env[k]]));
  for (const k of ARTIFACT_VARS) delete process.env[k];
  try {
    return runSweep(manifestFile(root, rows), ['--apply'], {
      CLAUDE_ARTIFACTS_HOST: 'testhost',
      CLAUDE_ARTIFACT_STARS_FILE: path.join(root, 'stars.txt'),
      ...env,
    });
  } finally {
    for (const [k, v] of Object.entries(saved)) if (v !== undefined) process.env[k] = v;
  }
}

test('G20 prunes stale artifact files, not the directories that hold fresh ones, and drops emptied dirs', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-');
  const art = path.join(root, 'artifacts');
  const stale = aged(path.join(art, 'stale.html'), 'x', 40 * DAY);
  const fresh = aged(path.join(art, 'fresh.html'), 'x', 29 * DAY);
  aged(path.join(art, 'k3s', 'old.html'), 'x', 40 * DAY);
  fs.utimesSync(path.join(art, 'k3s'), ago(40 * DAY), ago(40 * DAY));
  // A directory's mtime ignores edits to the files under it, so an old directory can hold
  // a live page. files_only is what keeps the sweep from removing it as one tree.
  const live = aged(path.join(art, 'plan', 'slice.html'), 'x', DAY);
  fs.utimesSync(path.join(art, 'plan'), ago(40 * DAY), ago(40 * DAY));

  sweepArtifacts(root, [artifactRow(root)]);

  assert.ok(!fs.existsSync(stale), 'a 40-day-old artifact goes');
  assert.ok(fs.existsSync(fresh), 'one inside the 30-day window stays');
  assert.ok(!fs.existsSync(path.join(art, 'k3s')), 'a directory the sweep emptied goes too');
  assert.ok(fs.existsSync(live), 'a fresh file inside an old directory survives');
  assert.ok(fs.existsSync(art), 'the artifacts directory itself is never removed');
});

test('G20 keeps an executable however old, and the directory it sits in', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-x-');
  const art = path.join(root, 'artifacts');
  const script = aged(path.join(art, 'mx-ergo', 'setup.sh'), 'x', 60 * DAY);
  fs.chmodSync(script, 0o755);
  fs.utimesSync(script, ago(60 * DAY), ago(60 * DAY));
  const doc = aged(path.join(art, 'mx-ergo', 'notes.sh'), 'x', 60 * DAY);

  const out = sweepArtifacts(root, [artifactRow(root)]);

  assert.ok(fs.existsSync(script), 'the u+x bit spares it, not the extension');
  assert.ok(!fs.existsSync(doc), 'a non-executable .sh is still a stale file');
  assert.match(out, /kept_example="executable \(u\+x\)"/);
  assert.ok(fs.existsSync(path.dirname(script)), 'the directory is not empty, so the empty-dir pass leaves it');
});

test('G20 keeps files under the top-level pinned/ at any depth, and nowhere else', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-pin-');
  const art = path.join(root, 'artifacts');
  const top = aged(path.join(art, 'pinned', 'architecture.html'), 'x', 60 * DAY);
  const nested = aged(path.join(art, 'pinned', 'maps', 'network.html'), 'x', 60 * DAY);
  const lookalike = aged(path.join(art, 'unpinned', 'pinned', 'page.html'), 'x', 60 * DAY);

  sweepArtifacts(root, [artifactRow(root)]);

  assert.ok(fs.existsSync(top) && fs.existsSync(nested), 'pinned pages survive');
  assert.ok(!fs.existsSync(lookalike), 'a pinned/ further down the tree is not exempt');
});

test('G20 keeps a starred artifact: this host\'s lines only, each matched as a literal relpath', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-star-');
  const art = path.join(root, 'artifacts');
  fs.writeFileSync(path.join(root, 'stars.txt'),
    'testhost/starred.html\ntesthost/sub/deep.html\nother-host/elsewhere.html\ntesthost/[ab].html\ntesthost/plan\n');
  const starred = aged(path.join(art, 'starred.html'), 'x', 60 * DAY);
  const deep = aged(path.join(art, 'sub', 'deep.html'), 'x', 60 * DAY);
  const bracket = aged(path.join(art, '[ab].html'), 'x', 60 * DAY);
  const gone = ['elsewhere.html', 'a.html', 'plan.html'].map((n) => aged(path.join(art, n), 'x', 60 * DAY));

  sweepArtifacts(root, [artifactRow(root)]);

  for (const f of [starred, deep, bracket]) assert.ok(fs.existsSync(f), `${path.relative(art, f)} is starred`);
  for (const f of gone) {
    assert.ok(!fs.existsSync(f), `${path.relative(art, f)} is another host's star, a glob match or a prefix, not a star`);
  }
});

test('an unreadable star list refuses the artifact row, and the state row still runs',
  { skip: skip || (process.getuid && process.getuid() === 0 ? 'root reads a 0000 file' : false) }, () => {
    const root = scratch(os.tmpdir(), 'retention-art-unread-');
    const stars = path.join(root, 'stars.txt');
    fs.writeFileSync(stars, 'testhost/starred.html\n');
    fs.chmodSync(stars, 0o000);
    const starred = aged(path.join(root, 'artifacts', 'starred.html'), 'x', 60 * DAY);
    const stale = aged(path.join(root, 'artifacts', 'stale.html'), 'x', 60 * DAY);
    const entry = aged(path.join(root, 'state', 'abc123.current'), 'x', 60 * DAY);
    const stateRow = artifactRow(root, { id: 'G21', path: path.join(root, 'state', '**', '*'), keep: undefined });

    let out;
    try {
      out = sweepArtifacts(root, [artifactRow(root), stateRow]);
    } finally {
      fs.chmodSync(stars, 0o644);
    }

    assert.ok(fs.existsSync(starred) && fs.existsSync(stale), 'the whole artifact row waits');
    assert.match(out, /G20: .*kept_example="star list .* is unreadable"/);
    assert.ok(!fs.existsSync(entry), 'the registry row has no star rule and still sweeps');
  });

test('cap_env replaces the cap in days, 0 disables the row, and a non-number refuses it', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-env-');
  const f = aged(path.join(root, 'artifacts', 'stale.html'), 'x', 9 * DAY);

  let out = sweepArtifacts(root, [artifactRow(root)], { CLAUDE_ARTIFACT_RETENTION_DAYS: '0' });
  assert.ok(fs.existsSync(f), '0 is the escape hatch');
  assert.match(out, /disabled by CLAUDE_ARTIFACT_RETENTION_DAYS=0/);

  out = sweepArtifacts(root, [artifactRow(root)], { CLAUDE_ARTIFACT_RETENTION_DAYS: 'week' });
  assert.ok(fs.existsSync(f), 'a value the sweeper cannot read acts on nothing');
  assert.match(out, /CLAUDE_ARTIFACT_RETENTION_DAYS not understood: week/);

  sweepArtifacts(root, [artifactRow(root)]);
  assert.ok(fs.existsSync(f), 'nine days is inside the manifest\'s 30d cap');

  sweepArtifacts(root, [artifactRow(root)], { CLAUDE_ARTIFACT_RETENTION_DAYS: '7' });
  assert.ok(!fs.existsSync(f), 'and outside a 7-day override');
});

// The timer case: launchd and systemd export none of the session's env, so the k3s
// nodes' star file and label have to come from settings.json itself.
test('with the variables unset, the window, host label and star list come from settings.json', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-settings-');
  const stars = path.join(root, 'cluster-stars.txt');
  fs.writeFileSync(stars, 'daniel-box/starred.html\n');
  fs.mkdirSync(path.join(root, '.claude'));
  fs.writeFileSync(path.join(root, '.claude', 'settings.json'), JSON.stringify({ env: {
    CLAUDE_ARTIFACT_RETENTION_DAYS: '7', CLAUDE_ARTIFACTS_HOST: 'daniel-box', CLAUDE_ARTIFACT_STARS_FILE: stars,
  } }));
  const starred = aged(path.join(root, 'artifacts', 'starred.html'), 'x', 9 * DAY);
  const stale = aged(path.join(root, 'artifacts', 'stale.html'), 'x', 9 * DAY);

  sweepArtifacts(root, [artifactRow(root)], {
    CLAUDE_ARTIFACTS_HOST: '', CLAUDE_ARTIFACT_STARS_FILE: '',
  });

  assert.ok(fs.existsSync(starred), 'the star in settings.json\'s list under its label holds');
  assert.ok(!fs.existsSync(stale), 'settings.json\'s 7-day window applies');
});

// The browser writes star lines under lib/artifact-state.sh's artifact_host_label, and the
// sweeper reimplements it. So the star line here comes from the lib itself, run under the
// same stubs: if the two ever disagree, the starred artifact is deleted and this fails.
test('on macOS the sweeper\'s host label is the lib\'s: scutil\'s LocalHostName', { skip: skip || skipUnless('bash') }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-scutil-');
  const bin = path.join(root, 'bin');
  fs.mkdirSync(bin);
  const stub = (name, body) => {
    fs.writeFileSync(path.join(bin, name), `#!/bin/sh\n${body}\n`);
    fs.chmodSync(path.join(bin, name), 0o755);
  };
  stub('uname', 'echo Darwin');
  stub('hostname', 'echo fakehost-2');
  stub('scutil', '[ "$1 $2" = "--get LocalHostName" ] && echo fakehost');
  const scutil = path.join(bin, 'scutil');
  const lib = srcPath('private_dot_claude', 'hooks', 'lib', 'artifact-state.sh');
  const label = execFileSync('bash', ['-c', '. "$1"; artifact_host_label', '-', lib], {
    env: { HOME: root, PATH: `${bin}:/usr/bin:/bin`, ARTIFACT_SCUTIL: scutil }, encoding: 'utf8',
  });
  assert.strictEqual(label, 'fakehost', 'the lib takes LocalHostName over hostname -s');
  fs.writeFileSync(path.join(root, 'stars.txt'), `${label}/starred.html\n`);
  const starred = aged(path.join(root, 'artifacts', 'starred.html'), 'x', 60 * DAY);

  sweepArtifacts(root, [artifactRow(root)], {
    CLAUDE_ARTIFACTS_HOST: '', RETENTION_SYSNAME: 'Darwin', ARTIFACT_SCUTIL: scutil,
  });

  assert.ok(fs.existsSync(starred), 'the star the lib\'s label wrote holds in the sweep');
});

test('a keep name the sweeper does not implement refuses the row', { skip }, () => {
  const root = scratch(os.tmpdir(), 'retention-art-keep-');
  const f = aged(path.join(root, 'artifacts', 'stale.html'), 'x', 60 * DAY);

  const out = sweepArtifacts(root, [artifactRow(root, { keep: ['executable', 'recent'] })]);

  assert.ok(fs.existsSync(f));
  assert.match(out, /keep not understood/);
});

test('the real manifest\'s G20 and G21 keep every rule the prune hook had', () => {
  const rows = Object.fromEntries(JSON.parse(fs.readFileSync(MANIFEST, 'utf8')).map((r) => [r.id, r]));
  assert.strictEqual(rows.G20.path, '~/.claude/artifacts/**/*');
  assert.deepStrictEqual([...rows.G20.keep].sort(), ['executable', 'pinned', 'starred']);
  assert.strictEqual(rows.G21.path, '~/.claude/logs/artifact-state/**/*');
  for (const id of ['G20', 'G21']) {
    assert.strictEqual(rows[id].rule, 'prune-age');
    assert.strictEqual(rows[id].cap, '90d');
    assert.strictEqual(rows[id].cap_env, 'CLAUDE_ARTIFACT_RETENTION_DAYS');
    assert.strictEqual(rows[id].files_only, true, `${id} must never remove a directory as one tree`);
  }
  const settings = fs.readFileSync(srcPath('.chezmoitemplates', 'settings.base.json'), 'utf8');
  assert.match(settings, /"CLAUDE_ARTIFACT_RETENTION_DAYS": "90"/, 'the env value, which wins, equals the cap');
});
