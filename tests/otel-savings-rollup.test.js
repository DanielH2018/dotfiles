// Regression guard for home/dot_local/bin/executable_otel-savings-rollup.
// Drives the ACTUAL script against a stub otelq, so no backend is needed.
//
// The rollup exists because Loki's window is finite and a stack rebuild has
// already emptied it once. That makes its failure mode specific: a bad record
// appended today is indistinguishable from a real change a month from now, when
// the events behind it are long gone and nothing can re-derive them. So the
// tests are mostly about what it refuses to write.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');
const { run: spawnScript } = require('./lib/run');

const ROLLUP = srcPath('dot_local', 'bin', 'executable_otel-savings-rollup');

const DAY = 86400;
const SLOT = 85800; // 23:50 UTC
const newestSlot = () => Math.floor((Date.now() / 1000 - SLOT) / DAY) * DAY + SLOT;

// A stub standing in for otelq. It stamps its record with the end of the window
// `--until` asked for, prints `out` instead when given, and fails from its
// `failFrom`th call on.
function stub(dir, { out, failFrom = 0 } = {}) {
  const p = path.join(dir, 'otelq-stub');
  const calls = path.join(dir, 'calls');
  const print = out === undefined
    ? `until=\${6%s}
printf '{"report": "all", "generated_at": %s}\\n' "$(($(date +%s) - until))"`
    : `cat <<'STUBOUT'\n${out}\nSTUBOUT`;
  fs.writeFileSync(p, `#!/usr/bin/env bash
echo x >>'${calls}'
if [ ${failFrom} -gt 0 ] && [ "$(wc -l <'${calls}')" -ge ${failFrom} ]; then
  echo 'otelq: timed out'
  exit 2
fi
${print}
`);
  fs.chmodSync(p, 0o755);
  return p;
}

function run(env) {
  const r = spawnScript('bash', [ROLLUP], { env: Object.assign({}, process.env, env) });
  return { code: r.code ?? 1, out: r.stdout.trim(), err: r.stderr.trim() };
}

function fixture(opts, seed) {
  const dir = scratch(os.tmpdir(), 'rollup-');
  const out = path.join(dir, 'claude-metrics', 'daily.jsonl');
  if (seed !== undefined) {
    fs.mkdirSync(path.dirname(out));
    fs.writeFileSync(out, `{"report": "all", "generated_at": ${seed}}\n`);
  }
  return { dir, out, env: { XDG_DATA_HOME: dir, OTELQ: stub(dir, opts) } };
}

const stamps = (file) => fs.readFileSync(file, 'utf8').trim().split('\n')
  .map((l) => JSON.parse(l).generated_at);

// The stub and the script read the clock separately, so a stamp can be off by a second.
function assertSlots(actual, expected) {
  assert.strictEqual(actual.length, expected.length, `${actual} vs ${expected}`);
  expected.forEach((e, i) => assert.ok(Math.abs(actual[i] - e) <= 5, `${actual[i]} vs ${e}`));
}

test('with no file, records only the newest completed day', () => {
  const f = fixture();
  const r = run(f.env);
  assert.strictEqual(r.code, 0, r.err);
  assertSlots(stamps(f.out), [newestSlot()]);
});

test('fills each missed day, oldest first, then adds nothing on a rerun', () => {
  const n = newestSlot();
  const seed = n - 3 * DAY + 290; // a row stamped a few minutes after its slot
  const f = fixture({}, seed);
  assert.strictEqual(run(f.env).code, 0);
  assertSlots(stamps(f.out), [seed, n - 2 * DAY, n - DAY, n]);
  const second = run(f.env);
  assert.strictEqual(second.code, 0, 'nothing to do is success, so a manual run clears the alert');
  assert.match(second.out, /nothing to do/);
  assert.strictEqual(stamps(f.out).length, 4);
});

test('a failure part-way keeps the earlier days and writes no further', () => {
  const n = newestSlot();
  const f = fixture({ failFrom: 2 }, n - 3 * DAY);
  const r = run(f.env);
  assert.strictEqual(r.code, 1);
  assert.match(r.err, /query failed/);
  assertSlots(stamps(f.out), [n - 3 * DAY, n - 2 * DAY]);
});

test("does not reach past Loki's retention", () => {
  const n = newestSlot();
  const f = fixture({}, 1700000000);
  assert.strictEqual(run(f.env).code, 0);
  const got = stamps(f.out).slice(1);
  assert.strictEqual(got.length, 30);
  assertSlots([got[0], got[29]], [n - 29 * DAY, n]);
});

test('refuses to append anything that is not an "all" record', () => {
  for (const bad of ['{"report": "prompts"}', 'otelq: bad duration', '', '{"report":']) {
    const f = fixture({ out: bad });
    const r = run(f.env);
    assert.strictEqual(r.code, 1, `should refuse: ${bad}`);
    assert.match(r.err, /unexpected output/);
    assert.ok(!fs.existsSync(f.out),
      'a half-record is worse than a gap — the gap is visible in the trend');
  }
});

test('reports a missing otelq rather than silently doing nothing', () => {
  const dir = scratch(os.tmpdir(), 'rollup-');
  const r = run({ XDG_DATA_HOME: dir, OTELQ: 'otelq-that-does-not-exist' });
  assert.strictEqual(r.code, 2);
  assert.match(r.err, /not on PATH/);
});
