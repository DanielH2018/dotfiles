// Regression guard for home/dot_local/bin/executable_claude-transcript-scan.
//
// The scanner is the detection half of the credential-leak problem: the Bash guard denies a
// command before it runs, but a `grep` that happens to print a line CARRYING a key names no
// secret path and no decrypt verb, and no hook can rewrite a tool result after the fact. So
// this is the only layer that sees that class at all, and the thing it must never do is
// report clean when it did not actually look.
//
// Every case below is a pair: one input that must be FLAGGED and one near-miss that must
// stay CLEAN. A detector is only ever observed passing, so without the flagged half there is
// no evidence it can fail — the failure mode this repo has paid for twice.
//
// The token in the dirty fixture is synthetic and has never been a credential. It has to be
// high-entropy: gitleaks discards a low-entropy candidate, and a `ghp_AAAA...` fixture
// reported clean against a working scanner during development.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync, spawnSync } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');

// The synthetic tokens that must NOT be allowlisted are derived at run time rather than
// written down. A committed literal PROPAGATES: any session that reads this file copies it
// into its own transcript, and the next sweep flags it there forever. That is measured, not
// theoretical — the two allowlisted fixtures below did exactly that on 2026-08-29, and the
// first version of the un-allowlisted one reintroduced the same defect within an hour of the
// commit that fixed it, in four transcripts.
//
// Allowlisting is not available here: this token's whole job is to prove the allowlist is
// not so wide that it swallows every github-pat. So it is derived instead, and appears only
// in the scratch files of the run that made it.
//
// Derived from a hash of a fixed label, never drawn at random. A random draw failed CI
// (dotfiles #835): gitleaks drops a candidate that contains one of its stopwords, among other
// filters, so a draw carrying `demo` or `help` reads as clean against a working scanner. Measured 2026-10-12, 2.5% of
// random draws in the mixed-case framing below went unflagged, and about 0.1% of the
// github-pat, Cloudflare and Discord draws. Filtering vowels or forcing digits still missed.
// A fixed derivation is checked once, against both shipped rulesets, and then cannot miss.
// Changing a label means re-checking that the new token is still flagged under both.
const ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
function derive(label, n) {
  let out = '';
  for (let i = 0; out.length < n; i++) {
    const digest = crypto.createHash('sha256').update(`claude-transcript-scan fixture ${label} ${i}`).digest();
    for (const b of digest) out += ALPHABET[b % ALPHABET.length];
  }
  return out.slice(0, n);
}
function syntheticPat(label = 'pat one') {
  return 'ghp_' + derive(label, 36);
}

const SCANNER = srcPath('dot_local', 'bin', 'executable_claude-transcript-scan');

// The scanner is a Python script. Its absolute interpreter path is what every spawn below
// uses, so a test that narrows PATH to hide gitleaks or otelq does not also hide python3.
function findPython() {
  try {
    return execFileSync('python3', ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim();
  } catch { return ''; }
}
const PYTHON = findPython();

// gitleaks is not installed system-wide; prek fetches it into its own cache. Resolve it the
// same way the scanner does, and skip rather than fail when the cache has not been populated
// (a fresh clone that has never run `prek`).
function findGitleaks() {
  try { return execFileSync('bash', ['-c', 'command -v gitleaks'], { encoding: 'utf8' }).trim(); } catch { /* fall through */ }
  const base = path.join(os.homedir(), '.cache', 'prek', 'hooks');
  try {
    for (const d of fs.readdirSync(base)) {
      const c = path.join(base, d, 'bin', 'gitleaks');
      if (fs.existsSync(c)) return c;
    }
  } catch { /* no cache */ }
  return '';
}
const GITLEAKS = findGitleaks();
const skip = !PYTHON ? 'python3 unavailable' : (GITLEAKS ? false : 'gitleaks unavailable');

const DIRTY = [
  { type: 'user', message: { role: 'user', content: 'hello' } },
  { type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'GITHUB_TOKEN=ghp_9tQz3XbW7kR2mYvL8pJdN4sH6cF1aE0uG5iT' }] } },
].map((o) => JSON.stringify(o)).join('\n') + '\n';

const CLEAN = [
  { type: 'user', message: { role: 'user', content: 'hello' } },
  { type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'ran the tests, all 22 pass' }] } },
].map((o) => JSON.stringify(o)).join('\n') + '\n';

// Every sandbox is removed when the file finishes. bin/sweep-test-tmp collects what a suite
// leaves behind, but only six hours later, and tests/sweep-test-tmp.test.js fails a suite
// that relies on it — scratch is the suite's to clean up on a clean run.

function sandbox() {
  const dir = scratch(os.tmpdir(), 'transcript-scan-');
  const projects = path.join(dir, 'projects', '-fixture');
  fs.mkdirSync(projects, { recursive: true });
  fs.writeFileSync(path.join(projects, 'dirty.jsonl'), DIRTY);
  fs.writeFileSync(path.join(projects, 'clean.jsonl'), CLEAN);
  // glConfig is a path, not a file: the tests that want the narrowed ruleset write it, and
  // the fallback test deliberately leaves it absent.
  return {
    dir, projects,
    log: path.join(dir, 'leaks.jsonl'),
    baseline: path.join(dir, 'baseline.txt'),
    glConfig: path.join(dir, 'gitleaks.toml'),
    // Same shape for the Loki arm: absent unless a test points it at the shipped file.
    // Left unset, the scanner would read the operator's deployed copy under $HOME and the
    // suite would measure this machine rather than the repo.
    glLokiConfig: path.join(dir, 'gitleaks-loki.toml'),
    // Load-bearing, not decoration. The scanner appends to this file on every finding, and
    // these fixtures deliberately produce findings — left unset it defaults to the real
    // ~/.claude/logs/transcript-leaks-pending, so a suite run would raise a credential
    // statusline alert for the operator out of a test fixture.
    pending: path.join(dir, 'pending.tsv'),
    // Absent unless a test builds it. Left unset, the scanner greps the operator's ~/server.
    publicRepo: path.join(dir, 'public-repo'),
  };
}

function run(args, sb, extraEnv = {}) {
  // Loki is scanned by default, and this file is hermetic. A transcript test that reached
  // a real Loki -- or failed on a missing otelq -- would be testing the machine it ran on,
  // so everything opts out unless it asked for the Loki arm by name.
  const wantsLoki = args.some((a) => a === '--loki');
  const argv = wantsLoki ? args : ['--no-loki', ...args];
  return spawnSync(PYTHON, [SCANNER, ...argv], {
    encoding: 'utf8',
    env: {
      ...process.env,
      CLAUDE_TRANSCRIPT_ROOT: path.join(sb.dir, 'projects'),
      CLAUDE_TRANSCRIPT_LEAK_LOG: sb.log,
      CLAUDE_TRANSCRIPT_LEAK_BASELINE: sb.baseline,
      CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: sb.glConfig,
      CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: sb.glLokiConfig,
      CLAUDE_TRANSCRIPT_LEAK_PENDING: sb.pending,
      CLAUDE_TRANSCRIPT_PUBLIC_REPO: sb.publicRepo,
      GITLEAKS_BIN: GITLEAKS,
      ...extraEnv,
    },
  });
}

// --accept-baseline reads the pending marker a scan wrote; it never scans. So "accept what a
// sweep found" is two steps: the scan that raises the finding, then the accept through the
// newest row's timestamp.
function accept(sb, extraEnv = {}) {
  const stamps = fs.readFileSync(sb.pending, 'utf8').trim().split('\n').map((r) => r.split('\t')[0]);
  return run(['--accept-baseline', '--through', stamps.sort().at(-1)], sb, extraEnv);
}

function scanThenAccept(sb, scanArgs) {
  run(scanArgs, sb);
  return accept(sb);
}

test('a transcript carrying a credential is flagged', { skip }, () => {
  const sb = sandbox();
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /github-pat/, 'the finding names the rule that matched');
});

test('a transcript without one is clean', { skip }, () => {
  const sb = sandbox();
  const r = run(['--session', path.join(sb.projects, 'clean.jsonl')], sb);
  assert.strictEqual(r.status, 0, `expected exit 0, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.doesNotMatch(r.stdout, /github-pat/);
});

test('the finding never carries the secret itself', { skip }, () => {
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  const logged = fs.readFileSync(sb.log, 'utf8');
  // A detector that prints what it found is a second copy of the leak, in a file that is
  // not itself scanned. The scanner redacts the match to prevent that, and this is its
  // regression guard.
  assert.doesNotMatch(logged, /ghp_9tQz/, 'the log must not repeat the token');
  assert.match(logged, /"secret":"\[redacted\]"/);
  assert.match(logged, /"rule":"github-pat"/);
});

test('the window sweep reaches both fixtures and flags only the dirty one', { skip }, () => {
  const sb = sandbox();
  const r = run(['--since', '1'], sb);
  assert.strictEqual(r.status, 1);
  assert.match(r.stdout, /2 source\(s\) scanned/, 'both fixtures were scanned');
  // Count findings, not substring hits: each emitted record names the rule twice, once in
  // `rule` and once inside `fingerprint`.
  assert.strictEqual((fs.readFileSync(sb.log, 'utf8').match(/"rule":"github-pat"/g) || []).length, 1,
    'exactly one finding');
});

test('a missing gitleaks reports could-not-evaluate, never clean', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  // The whole point of exit 3. Reporting 0 here would make an unrunnable detector
  // indistinguishable from a clean machine, which is the failure this file exists to stop.
  const r = spawnSync(PYTHON, [SCANNER, '--session', path.join(sb.projects, 'dirty.jsonl')], {
    encoding: 'utf8',
    env: { ...process.env, PATH: '/usr/bin:/bin', GITLEAKS_BIN: '/nonexistent', HOME: sb.dir, CLAUDE_TRANSCRIPT_ROOT: path.join(sb.dir, 'projects') },
  });
  assert.strictEqual(r.status, 3, `expected exit 3, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.doesNotMatch(r.stdout, /clean/);
});

test('gitleaks is found in $HOME/.local/bin when PATH lacks it', { skip }, () => {
  const sb = sandbox();
  const home = path.join(sb.dir, 'home');
  const bin = path.join(home, '.local', 'bin');
  fs.mkdirSync(bin, { recursive: true });
  fs.symlinkSync(GITLEAKS, path.join(bin, 'gitleaks'));
  const r = run(['--session', path.join(sb.projects, 'clean.jsonl')], sb,
    { GITLEAKS_BIN: '', PATH: '/usr/bin:/bin', HOME: home });
  assert.strictEqual(r.status, 0, `scanner did not find gitleaks: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /1 source\(s\) scanned/);
});

// The baseline exists because the first real sweep returned 52 findings across 82
// transcripts, 45 of them gitleaks' `generic-api-key` firing on a k8s `secretKeyRef:` field
// name. A daily unit that goes red every day on noise gets muted, and then it caps nothing.
// The pair below is the whole contract: it must suppress what was accepted, and it must
// still report what was not.
test('an accepted finding stops being reported', { skip }, () => {
  const sb = sandbox();
  const accept = scanThenAccept(sb, ['--since', '1']);
  assert.strictEqual(accept.status, 0);
  assert.ok(fs.existsSync(sb.baseline), 'the baseline file is written');

  const after = run(['--since', '1'], sb);
  assert.strictEqual(after.status, 0, 'a fully baselined sweep is not a failure');
  // "nothing new" must not read as "nothing found" — a baseline nobody can see is one
  // nobody trusts, and then it suppresses something that mattered.
  assert.match(after.stdout, /no new findings/);
  assert.match(after.stdout, /1 already baselined/);
});

test('a finding the baseline does not cover is still reported', { skip }, () => {
  const sb = sandbox();
  scanThenAccept(sb, ['--since', '1']);
  // A second, different credential appears after the baseline was taken.
  fs.writeFileSync(path.join(sb.projects, 'newleak.jsonl'),
    JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'GITHUB_TOKEN=ghp_4kM8vB2nQ7wR5xT9zY1cD3fH6jL0pS8uA2eG' }] } }) + '\n');
  const r = run(['--since', '1'], sb);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /1 new finding/);
});

// dotfiles #849: an accept used to rewrite the baseline from its own window alone, so every
// finding accepted earlier, and every entry appended by hand, vanished at the next accept
// whose window did not hold it. A wider scan then reported all of them as new.
test('an accept keeps baseline entries outside its own window', { skip }, () => {
  const sb = sandbox();
  scanThenAccept(sb, ['--session', path.join(sb.projects, 'dirty.jsonl')]);
  const first = fs.readFileSync(sb.baseline, 'utf8').trim();
  assert.match(first, /^github-pat:dirty\.jsonl:[0-9a-f]{16}$/, 'the first accept recorded the finding');
  const byHand = 'generic-api-key:loki:0123456789abcdef';
  fs.appendFileSync(sb.baseline, byHand + '\n');

  // A second finding, from a session whose window never held the first, is accepted too.
  fs.writeFileSync(path.join(sb.projects, 'second.jsonl'),
    JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'GITHUB_TOKEN=ghp_4kM8vB2nQ7wR5xT9zY1cD3fH6jL0pS8uA2eG' }] } }) + '\n');
  const again = scanThenAccept(sb, ['--session', path.join(sb.projects, 'second.jsonl')]);
  assert.strictEqual(again.status, 0, `${again.stdout}${again.stderr}`);
  const kept = fs.readFileSync(sb.baseline, 'utf8').split('\n').filter(Boolean);
  assert.strictEqual(kept.length, 3, `expected the old entries plus the new one, got ${kept}`);
  assert.ok(kept.includes(byHand) && kept.includes(first), 'earlier entries survive the accept');
});

test('the fingerprint is rule, file name and a hash of the matched line', { skip }, () => {
  // Baselines already on disk were written by the shell version, whose fingerprint was the
  // first 16 hex of `sed -n "${line}p" | sha256sum`: the matched line WITH its newline.
  // Computed here without the scanner, so a change in how the line is hashed fails this
  // instead of silently un-baselining every accepted finding.
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  const hash = crypto.createHash('sha256')
    .update('GITHUB_TOKEN=ghp_9tQz3XbW7kR2mYvL8pJdN4sH6cF1aE0uG5iT\n').digest('hex').slice(0, 16);
  assert.match(fs.readFileSync(sb.log, 'utf8'), new RegExp(`"fingerprint":"github-pat:dirty.jsonl:${hash}"`));
});

test('the fingerprint keys on content, not on line position', { skip }, () => {
  const sb = sandbox();
  scanThenAccept(sb, ['--session', path.join(sb.projects, 'dirty.jsonl')]);
  // Prepending a record renumbers every line of the extracted stream. gitleaks' own
  // Fingerprint is `:<rule>:<line>` and would stop matching here; hashing the matched line
  // survives it. Compaction does exactly this to a real transcript.
  const shifted = JSON.stringify({ type: 'user', message: { role: 'user', content: 'padding' } }) + '\n' + DIRTY;
  fs.writeFileSync(path.join(sb.projects, 'dirty.jsonl'), shifted);
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(r.status, 0, `a renumbered but unchanged finding must stay baselined: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /no new findings/);
});

// The narrowed ruleset is the answer to the drip: the baseline clears the backlog, but live
// sessions keep producing fresh `generic-api-key` matches — 4 in the two minutes after the
// first baseline was accepted — because that rule matches entropy alone. The pair below is
// its contract: it must drop the noise and must NOT drop a real token shape. `secretKeyRef:`
// is a real line from the 2026-08-29 sweep, not an invented one.
const NARROW = '[extend]\nuseDefault = true\ndisabledRules = ["generic-api-key"]\n';
const SHIPPED = srcPath('dot_config', 'gitleaks', 'transcript-scan.toml');
const NOISE = JSON.stringify({
  type: 'assistant',
  message: { role: 'assistant', content: [{ type: 'text', text: '  secretKeyRef:\n    name: sonarr-exportarr\n  api_key: "a7Kq93MnZx2WvBc8LpRt5YdH4FgJ6sEu"' }] },
}) + '\n';

test('the narrowed ruleset drops entropy-only noise', { skip }, () => {
  const sb = sandbox();
  const p = path.join(sb.projects, 'noise.jsonl');
  fs.writeFileSync(p, NOISE);
  fs.writeFileSync(sb.glConfig, NARROW);
  const r = run(['--session', p], sb);
  assert.strictEqual(r.status, 0, `expected clean, got ${r.status}: ${r.stdout}${r.stderr}`);
});

test('--paranoid puts the entropy rule back', { skip }, () => {
  const sb = sandbox();
  const p = path.join(sb.projects, 'noise.jsonl');
  fs.writeFileSync(p, NOISE);
  fs.writeFileSync(sb.glConfig, NARROW);
  const r = run(['--session', p, '--paranoid'], sb);
  assert.strictEqual(r.status, 1, `expected a finding under --paranoid: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /generic-api-key/);
});

test('narrowing does not drop a real token shape', { skip }, () => {
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(r.status, 1, 'github-pat must still fire under the narrowed set');
  assert.match(fs.readFileSync(sb.log, "utf8"), /"rule":"github-pat"/,
    "the machine-readable record lives in the log, not on stdout");
});

test('a missing ruleset falls back to the full set rather than refusing', { skip }, () => {
  const sb = sandbox();
  const p = path.join(sb.projects, 'noise.jsonl');
  fs.writeFileSync(p, NOISE);
  // sb.glConfig deliberately not written. This is the OPPOSITE direction from a missing
  // gitleaks: no gitleaks means the question was never asked, no config means it was asked
  // too broadly. Over-reporting is recoverable by reading; under-reporting is not.
  const r = run(['--session', p], sb);
  assert.strictEqual(r.status, 1, 'the full set still finds it');
  assert.match(r.stderr, /falling back to gitleaks' full set/);
});

test('a ruleset gitleaks cannot load is could-not-evaluate, never clean', { skip }, () => {
  // gitleaks exits 1 for a ruleset it cannot load, the same code as "leaks found", and
  // writes no report, so the scanner used to count zero findings and print clean. A
  // targetRules entry naming a rule that gitleaks no longer ships is enough to break one.
  // dirty.jsonl carries a token, so a scan that silently skipped it would exit 0.
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, '[extend]\nuseDefault = true\n[[allowlists]]\ntargetRules = ["no-such-rule"]\nregexes = ["x"]\n');
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(r.status, 3, `expected could-not-evaluate, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stderr, /could not load the transcript ruleset/);
});

// The SHIPPED ruleset, not a sandbox copy. A fixture token in a committed file PROPAGATES:
// any session that reads this very file copies the token into its own transcript, and the
// next sweep flags it there. Measured 2026-08-29 — six github-pat findings in a different
// session's transcript, every one of them a line of this file. So the shipped config
// allowlists the two literals, and this pair keeps that allowlist honest: the first half
// fails if a fixture changes without the config, the second fails if the allowlist is ever
// widened into something that swallows real tokens too.
test("the shipped ruleset does not flag the suite's own fixtures", { skip }, () => {
  assert.ok(fs.existsSync(SHIPPED), 'the shipped ruleset is where the scanner expects it');
  const sb = sandbox();
  fs.writeFileSync(path.join(sb.projects, 'newleak.jsonl'),
    JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'GITHUB_TOKEN=ghp_4kM8vB2nQ7wR5xT9zY1cD3fH6jL0pS8uA2eG' }] } }) + '\n');
  const r = run(['--since', '1'], sb, { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: SHIPPED });
  assert.strictEqual(r.status, 0, `the fixtures must not read as leaks: ${r.stdout}${r.stderr}`);
});

test('the shipped ruleset still catches a token that is not a fixture', { skip }, () => {
  const sb = sandbox();
  const p = path.join(sb.projects, 'real.jsonl');
  // A third synthetic token, deliberately NOT allowlisted — without this half, an allowlist
  // that swallowed every github-pat would pass the test above just as well. Derived at run
  // time so it never becomes a committed literal; see syntheticPat above for why.
  fs.writeFileSync(p, JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: `GITHUB_TOKEN=${syntheticPat()}` }] } }) + '\n');
  const r = run(['--session', p], sb, { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: SHIPPED });
  assert.strictEqual(r.status, 1, `expected a finding: ${r.stdout}${r.stderr}`);
  assert.match(fs.readFileSync(sb.log, "utf8"), /"rule":"github-pat"/,
    "the machine-readable record lives in the log, not on stdout");
});

// --- the Loki store ------------------------------------------------------------------
// otelq is stubbed throughout: these tests are about what the scanner does with a slice,
// not about Loki. The stub answers every slice with the same payload.
function stubOtelq(sb, payload) {
  const bin = path.join(sb.dir, 'bin');
  fs.mkdirSync(bin, { recursive: true });
  const stub = path.join(bin, 'otelq');
  fs.writeFileSync(stub, `#!/bin/sh\ncat <<'JSON'\n${payload}\nJSON\n`);
  fs.chmodSync(stub, 0o755);
  // Load-bearing, not setup noise. With no config on disk the scanner falls back to
  // gitleaks' FULL set for every arm, which would make "the Loki arm uses the full set"
  // pass without the two arms differing at all. Writing NARROW is what puts the daily
  // ruleset in play and makes that contrast real.
  fs.writeFileSync(sb.glConfig, NARROW);
  // --loki scans BOTH stores, and the shared sandbox ships a transcript that trips a rule
  // on purpose. Pointing the transcript root at an empty directory is what makes these
  // assertions about the Loki arm rather than about that fixture.
  const empty = path.join(sb.dir, 'no-transcripts');
  fs.mkdirSync(empty, { recursive: true });
  return { PATH: `${bin}:${process.env.PATH}`, CLAUDE_TRANSCRIPT_ROOT: empty };
}

// A stub whose slice ending at `--until 0h` returns nothing, the way a Loki query that times
// out does, and whose other slices return the payload.
function stubOtelqFailingNewest(sb, payload) {
  const env = stubOtelq(sb, payload);
  fs.writeFileSync(path.join(sb.dir, 'bin', 'otelq'),
    `#!/bin/sh\ncase " $* " in *" --until 0h "*) exit 1 ;; esac\ncat <<'JSON'\n${payload}\nJSON\n`);
  return env;
}

function lokiPayload(...streams) {
  return JSON.stringify({
    status: 'success',
    data: { resultType: 'streams', result: streams.map((st) => ({ stream: st })) },
  });
}

// An unstructured NAME=<32 hex> assignment: the shape every *arr API key takes, and the
// only shape `generic-api-key` catches. Built here rather than written literally so the
// suite carries no string that reads like a real credential.
const ENTROPY_ONLY = `FIXTURE_KEY=${'0123456789abcdef'.repeat(2)}`;

test('a credential in a Loki slice is flagged, keyed to the loki store', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({
    // syntheticPat(), not a literal: gitleaks discards low-entropy candidates, so a
    // repeated-character fixture reports clean against a working scanner.
    tool_parameters: `{"full_command":"curl -H \\"Authorization: token ${syntheticPat()}\\""}`,
  }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /github-pat/, 'the finding names the rule that matched');
  assert.match(fs.readFileSync(sb.log, "utf8"), /"fingerprint":"github-pat:loki:/,
    'the fingerprint names the store, so accepting a transcript finding cannot suppress it');
});

test('a quote-framed credential in a JSON-encoded tool_input is flagged', { skip }, () => {
  const sb = sandbox();
  fs.copyFileSync(SHIPPED_LOKI, sb.glLokiConfig);
  const env = stubOtelq(sb, lokiPayload({
    tool_input: JSON.stringify({ command: `curl -H "Authorization: token ${derive('curl-auth-header', 32)}" https://api.example.com` }),
  }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /curl-auth-header/);
});

test('a keyword-framed credential held as a JSON value in tool_parameters is flagged', { skip }, () => {
  const sb = sandbox();
  fs.copyFileSync(SHIPPED_LOKI, sb.glLokiConfig);
  const env = stubOtelq(sb, lokiPayload({
    tool_parameters: JSON.stringify({ mcp_server_name: 'sonarr', api_key: derive('keyed api_key', 32) }),
  }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /generic-api-key/);
});

test('a clean Loki slice raises nothing', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'deploy the monitor-bridge role please' }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 0, `expected exit 0, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.doesNotMatch(r.stdout, /github-pat/);
});

test('the Loki arm runs the FULL ruleset, not the narrowed daily one', { skip }, () => {
  // The whole reason this arm exists. `generic-api-key` is disabled for the transcript run
  // because it produced 45 false positives there, and it is the only rule matching the
  // shape above -- which is the shape of the real leak that went undetected for two days.
  // Scanning Loki with $GL_RULES would find exactly the same nothing.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ tool_parameters: `{"full_command":"${ENTROPY_ONLY}"}` }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected exit 1, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /generic-api-key/,
    'the entropy rule must be live here even though the daily config disables it');
});

// The shipped Loki ruleset is the full set plus allowlists for two public-text shapes that
// were re-logged on every run between 2026-09-03 and 2026-09-13 (127 of the 247 rows in the
// pending set triaged on 2026-09-18). The pair below keeps those allowlists honest in both
// directions: the first half fails if either shape starts reporting again, the second if an
// allowlist is ever widened until it swallows the `api_key=<hex>` shape the arm exists for.
const SHIPPED_LOKI = srcPath('dot_config', 'gitleaks', 'transcript-scan-loki.toml');

// The two shapes as they reached Loki: a signed-commit summary carrying an ED25519 key
// fingerprint, and an Edit old_string carrying a docstring that says "token: `<name>`".
// The fingerprint is a real SHA-256 digest of a fixed string, so it is deterministic and
// still carries the entropy of a real fingerprint; a repeated-character stand-in would sit
// under gitleaks' floor and make the "bare set flags it" half pass for the wrong reason.
function sshFingerprint() {
  return crypto.createHash('sha256').update('claude-transcript-scan fixture key').digest('base64').slice(0, 43);
}
const SIGNED_COMMIT_SUMMARY = () =>
  `**Commit:** signed (verified: \`Good 'git' signature with ED25519 key SHA256:${sshFingerprint()}\`).`;
const KEBAB_IN_PROSE = '"pi" must be its own hyphen-delimited token: `pihole-k8s-dns` contains it';

test('the shipped Loki ruleset drops the two measured public-text shapes', { skip }, () => {
  assert.ok(fs.existsSync(SHIPPED_LOKI), 'the shipped Loki ruleset is where the scanner expects it');
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload(
    { prompt: SIGNED_COMMIT_SUMMARY() },
    { tool_input: JSON.stringify({ file_path: '/x/y.py', old_string: KEBAB_IN_PROSE }) },
  ));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 0, `public text must not read as a leak: ${r.stdout}${r.stderr}`);
});

test('the bare default set DOES flag those shapes, so the allowlists are doing the work', { skip }, () => {
  // Without this half, an allowlist that matched nothing would pass the test above just as
  // well, because the fixtures might simply be below the entropy floor.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload(
    { prompt: SIGNED_COMMIT_SUMMARY() },
    { tool_input: JSON.stringify({ file_path: '/x/y.py', old_string: KEBAB_IN_PROSE }) },
  ));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected the bare set to flag both: ${r.stdout}${r.stderr}`);
  const log = fs.readFileSync(sb.log, 'utf8');
  assert.strictEqual((log.match(/"rule":"generic-api-key"/g) || []).length, 2,
    'both shapes must fire on the bare set, or the pair proves less than it claims');
});

test('the shipped Loki ruleset still flags an api_key on a URL', { skip }, () => {
  // The shape of the real 2026-09-09 leak: the jellyfin key as a query string on a curl
  // line. The same all-sixteen-symbols hex as ENTROPY_ONLY, not random bytes: 32 random hex
  // characters dip under gitleaks' 3.5 entropy floor about one run in ten (measured: the
  // first pre-push of this test failed that way), and a fixture that flakes proves nothing.
  const sb = sandbox();
  const hex = '0123456789abcdef'.repeat(2);
  const env = stubOtelq(sb, lokiPayload({
    tool_input: JSON.stringify({ command: `curl -sk 'https://jellyfin.example/emby/Sessions?api_key=${hex}'` }),
  }));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 1, `expected a finding: ${r.stdout}${r.stderr}`);
  assert.match(fs.readFileSync(sb.log, 'utf8'), /"rule":"generic-api-key"/,
    'the entropy rule must survive the allowlists');
});

test('a finding records the redacted framing gitleaks matched, never the value', { skip }, () => {
  // #847 could not be triaged because the slice had aged out and the re-fetched line no
  // longer showed what fired. The redacted match is that record, kept at scan time.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ tool_input: JSON.stringify({ command: `export ${ENTROPY_ONLY}` }) }));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 1, `expected a finding: ${r.stdout}${r.stderr}`);
  const record = JSON.parse(fs.readFileSync(sb.log, 'utf8').trim());
  assert.match(record.match, /^FIXTURE_KEY=REDACTED/, 'the record names the framing that fired');
  assert.doesNotMatch(JSON.stringify(record), /0123456789abcdef/, 'the log must not repeat the value');
});

test('a triage command quoting a logged fingerprint and match reads clean', { skip }, () => {
  // The loop #847 reported: triaging finding N puts its fingerprint, and now its redacted
  // match, on a command line that reaches Loki. Neither may become finding N+1.
  const sb = sandbox();
  const command = "grep -F -e 'generic-api-key:loki:16a184252e91f358' "
    + "-e '\"match\":\"FIXTURE_KEY=REDACTED\"' ~/.claude/logs/transcript-leaks.jsonl";
  const env = stubOtelq(sb, lokiPayload({ tool_input: JSON.stringify({ command }) }));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 0, `a triage command must not read as a leak: ${r.stdout}${r.stderr}`);
});

test('the same shape in a TRANSCRIPT still goes unflagged, which is why the arm exists', { skip }, () => {
  // The rejecting half of the pair above. If this starts failing, generic-api-key was
  // re-enabled for the daily run, the two arms no longer differ, and the comment
  // justifying the split has gone stale.
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  fs.writeFileSync(path.join(sb.projects, 'arr.jsonl'),
    `${JSON.stringify({ type: 'user', message: { content: ENTROPY_ONLY } })}\n`);
  const r = run(['--session', path.join(sb.projects, 'arr.jsonl')], sb);
  assert.strictEqual(r.status, 0, `expected the narrowed ruleset to MISS it, got ${r.status}`);
});

// --- allowlists scoped to one rule -------------------------------------------------------
// Three shapes triaged from the statusline alert on 2026-10-11, none of them a credential:
// a commit SHA beside the word cloudflare, a SOPS key name beside the word discord, and a
// snake_case variable quoted in prose. Each fixture is assembled at runtime. Written out
// literally, each line would trip this repo's own pre-commit gitleaks, which runs the bare
// default set.
const COMMIT_SHA = crypto.createHash('sha1').update('claude-transcript-scan fixture commit').digest('hex');
const SHA_BESIDE_CLOUDFLARE = `cloudflare-ddns.json: "${COMMIT_SHA}"`;
const KEY_NAME_BESIDE_DISCORD = `('gitops_deploy_discord_webhook', '${['healthchecks', 'discord', 'webhook', 'url'].join('_')}')`;
const SNAKE_IN_PROSE = `the inventory key, \`${['k3s', 'longhorn', 'r2', 'volumes'].join('_')}\`, names the R2 tier`;

function writeTranscript(sb, name, text) {
  const p = path.join(sb.projects, name);
  fs.writeFileSync(p, JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text }] } }) + '\n');
  return p;
}

// The two vendor-rule allowlists are mirrored in both shipped rulesets, so these tests run
// each ruleset through the transcript arm. The arm only decides which file gitleaks reads,
// and what is under test is the file.
test('a commit SHA and a key name beside a vendor word read clean under both shipped rulesets', { skip }, () => {
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    const sb = sandbox();
    const p = writeTranscript(sb, 'ids.jsonl', `${SHA_BESIDE_CLOUDFLARE}\n${KEY_NAME_BESIDE_DISCORD}`);
    const r = run(['--session', p], sb, { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: cfg });
    assert.strictEqual(r.status, 0, `${path.basename(cfg)} must not read identifiers as leaks: ${r.stdout}${r.stderr}`);
  }
});

test('the bare rules DO flag both, so the targeted allowlists are doing the work', { skip }, () => {
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  const p = writeTranscript(sb, 'ids.jsonl', `${SHA_BESIDE_CLOUDFLARE}\n${KEY_NAME_BESIDE_DISCORD}`);
  const r = run(['--session', p], sb);
  assert.strictEqual(r.status, 1, `expected the bare rules to flag both: ${r.stdout}${r.stderr}`);
  const log = fs.readFileSync(sb.log, 'utf8');
  assert.match(log, /"rule":"cloudflare-api-key"/);
  assert.match(log, /"rule":"discord-client-secret"/);
});

test('both shipped rulesets still flag a real-shaped Cloudflare token and Discord secret', { skip }, () => {
  // Derived at run time, for the reason syntheticPat is. The leading Q is uppercase, which
  // neither targeted pattern admits.
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    const sb = sandbox();
    const p = writeTranscript(sb, 'real.jsonl', `CLOUDFLARE_API_TOKEN=Q${derive('cloudflare-api-key', 39)}\nDISCORD_CLIENT_SECRET=Q${derive('discord-client-secret', 31)}`);
    const r = run(['--session', p], sb, { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: cfg });
    assert.strictEqual(r.status, 1, `${path.basename(cfg)} must still flag real shapes: ${r.stdout}${r.stderr}`);
    const log = fs.readFileSync(sb.log, 'utf8');
    assert.match(log, /"rule":"cloudflare-api-key"/);
    assert.match(log, /"rule":"discord-client-secret"/);
  }
});

test('both shipped rulesets flag a bare Riot key and pass its documented placeholder', { skip }, () => {
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    const sb = sandbox();
    const env = { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: cfg };
    const placeholder = writeTranscript(sb, 'placeholder.jsonl', '[[ $K == RGAPI-* ]] || RGAPI-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx');
    const clean = run(['--session', placeholder], sb, env);
    assert.strictEqual(clean.status, 0, `${path.basename(cfg)}: ${clean.stdout}${clean.stderr}`);
    // An escaped newline puts a word character, `n`, right before the key.
    const real = writeTranscript(sb, 'riot.jsonl', `key:\\nRGAPI-${crypto.randomUUID()}`);
    const r = run(['--session', real], sb, env);
    assert.strictEqual(r.status, 1, `${path.basename(cfg)}: ${r.stdout}${r.stderr}`);
    assert.match(fs.readFileSync(sb.log, 'utf8'), /"rule":"riot-api-key"/);
  }
});

test('the shipped Loki ruleset drops a snake_case identifier quoted in prose', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ tool_input: JSON.stringify({ file_path: '/x/y.md', old_string: SNAKE_IN_PROSE }) }));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 0, `a variable name must not read as a leak: ${r.stdout}${r.stderr}`);
});

test('the bare default set flags that identifier, so the allowlist is doing the work', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ tool_input: JSON.stringify({ file_path: '/x/y.md', old_string: SNAKE_IN_PROSE }) }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1, `expected the bare set to flag it: ${r.stdout}${r.stderr}`);
  assert.match(fs.readFileSync(sb.log, 'utf8'), /"rule":"generic-api-key"/);
});

test('the snake_case allowlist does not reach a mixed-case token in the same framing', { skip }, () => {
  // The rejecting half for the class itself. If the class ever admits uppercase, this fails.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: `the key, \`Q${derive('mixed-case left', 15)}_${derive('mixed-case right', 16)}\`, goes in the vault` }));
  const r = run(['--loki', '--since', '1'], sb, { ...env, CLAUDE_TRANSCRIPT_GITLEAKS_LOKI_CONFIG: SHIPPED_LOKI });
  assert.strictEqual(r.status, 1, `expected a finding: ${r.stdout}${r.stderr}`);
  assert.match(fs.readFileSync(sb.log, 'utf8'), /"rule":"generic-api-key"/);
});

// Two public values triaged on 2026-12-25: claude-guard's made-up header constant, and Jellyfin
// text whose `VAAPI,` generic-api-key reads as `API,`. The words here are made up; only their
// shape is the triaged one. The header value is joined at runtime so this repo's pre-commit
// gitleaks does not flag it.
const curlHeader = (value) => `curl -H 'Authorization: ${value}' https://example.invalid`;
const vaapiText = (value) => `VAAPI, ${value} decode`;
const FAKE_HEADER = curlHeader(['hunter2', 'do', 'not', 'log'].join('-'));
const JELLYFIN_TEXT = vaapiText('downscales/Vulkan');

// The rule id of each finding `cfg` raises on `lines`, in one transcript.
function rulesFired(cfg, lines) {
  const sb = sandbox();
  const p = writeTranscript(sb, 'lines.jsonl', lines.join('\n'));
  const r = run(['--session', p], sb, { CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: cfg });
  assert.ok([0, 1].includes(r.status), `the scan did not run: ${r.stdout}${r.stderr}`);
  if (r.status === 0) return [];
  return fs.readFileSync(sb.log, 'utf8').trim().split('\n').map((l) => JSON.parse(l).rule);
}

test('the made-up header value and the Jellyfin text read clean under both shipped rulesets', { skip }, () => {
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    assert.deepStrictEqual(rulesFired(cfg, [FAKE_HEADER, JELLYFIN_TEXT]), [], path.basename(cfg));
  }
});

test('the bare default set flags both, so those two allowlists are doing the work', { skip }, () => {
  const bare = path.join(sandbox().dir, 'bare.toml');
  fs.writeFileSync(bare, '[extend]\nuseDefault = true\n');
  assert.deepStrictEqual(rulesFired(bare, [FAKE_HEADER, JELLYFIN_TEXT]).sort(), ['curl-auth-header', 'generic-api-key']);
});

// Home Assistant's REST API page shows its `curl` call with a sample token: the first letters of
// the alphabet. Sliced at runtime so this file holds no copy of the framed example.
const SAMPLE_TOKEN = ALPHABET.slice(0, 8);
const bearer = (value) => curlHeader(`Bearer ${value}`);

test('the documented sample token reads clean, and a value one character off still fires', { skip }, () => {
  const near = [`${SAMPLE_TOKEN.slice(0, -1)}Z`, `${SAMPLE_TOKEN}Q7x`].map(bearer);
  const bare = path.join(sandbox().dir, 'bare.toml');
  fs.writeFileSync(bare, '[extend]\nuseDefault = true\n');
  assert.deepStrictEqual(rulesFired(bare, [bearer(SAMPLE_TOKEN)]), ['curl-auth-header']);
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    assert.deepStrictEqual(rulesFired(cfg, [bearer(SAMPLE_TOKEN)]), [], path.basename(cfg));
    assert.deepStrictEqual(rulesFired(cfg, near), near.map(() => 'curl-auth-header'), path.basename(cfg));
  }
});

test('a real-looking value in the same position still fires, as does a near miss of the ignored one', { skip }, () => {
  const headers = [
    derive('curl header', 18),
    ['hunter2', 'do', 'not', 'logs'].join('-'),
    ['my', 'hunter2', 'do', 'not', 'log'].join('-'),
  ].map(curlHeader);
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    assert.deepStrictEqual(rulesFired(cfg, headers), headers.map(() => 'curl-auth-header'), path.basename(cfg));
  }
  const vaapi = [
    `${derive('vaapi left', 10)}/${derive('vaapi right', 6)}`,
    derive('vaapi unbroken', 17),
    'passthrough/Vulkan',
  ].map(vaapiText);
  assert.deepStrictEqual(rulesFired(SHIPPED_LOKI, vaapi), vaapi.map(() => 'generic-api-key'));
});

// A documentation example key is a named prefix followed only by `x`. The values are joined at
// run time so no example key sits in this file. Short runs matter: the rule's entropy floor
// already passes a long one, so only a short run reaches the allowlist.
const keyPrefix = (kind) => ['sk', 'ant', kind, ''].join('-');
const KEY_KINDS = ['api01', 'api03', 'admin01', 'oat01'];
const keyHeaders = (value) => [curlHeader(value), `curl https://example.invalid -H "x-api-key: ${value}"`];

test('a named key prefix followed only by x reads clean under both shipped rulesets', { skip }, () => {
  const lines = KEY_KINDS.flatMap((kind) => Array.from({ length: 12 }, (_, i) => keyPrefix(kind) + 'x'.repeat(i + 1)))
    .flatMap(keyHeaders);
  const bare = path.join(sandbox().dir, 'bare.toml');
  fs.writeFileSync(bare, '[extend]\nuseDefault = true\n');
  assert.ok(rulesFired(bare, lines).includes('curl-auth-header'), 'the bare rule flags none, so nothing is tested');
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    assert.deepStrictEqual(rulesFired(cfg, lines), [], path.basename(cfg));
  }
});

test('one character off a documentation example key still fires', { skip }, () => {
  const run8 = 'x'.repeat(8);
  const values = KEY_KINDS.flatMap((kind) => {
    const prefix = keyPrefix(kind);
    return [
      `${prefix}q${run8}`,
      `${prefix}xxxxqxxxx`,
      `${prefix}${run8}q`,
      `${prefix}${run8}X`,
      `q${prefix}${run8}`,
      prefix + derive(`after ${kind}`, 12),
    ];
  }).concat(keyPrefix('api02') + run8);
  const headers = values.map(curlHeader);
  for (const cfg of [SHIPPED, SHIPPED_LOKI]) {
    assert.deepStrictEqual(rulesFired(cfg, headers), headers.map(() => 'curl-auth-header'), path.basename(cfg));
  }
});

test('a slice at the entry cap is a failure, never a clean scan', { skip }, () => {
  // Loki refuses limit > 5000, so a slice returning exactly the cap has been truncated.
  // Under-reporting is the one failure this tool cannot recover from, so a capped slice
  // must not be able to produce a clean verdict.
  const sb = sandbox();
  const streams = Array.from({ length: 5000 }, () => ({ prompt: 'ordinary text' }));
  const env = stubOtelq(sb, lokiPayload(...streams));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.match(r.stderr, /hit the 5000-entry cap/, 'a truncated slice must say so');
  assert.ok(fs.existsSync(sb.pending), 'and must leave the could-not-evaluate marker');
});

test('a slice under the cap leaves no truncation marker', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.doesNotMatch(r.stderr, /entry cap/, 'nothing was truncated, so nothing may claim it was');
  assert.strictEqual(r.status, 0);
});

test('one failed slice among clean ones is could-not-evaluate, never clean', { skip }, () => {
  // The run used to read FAILED only when every source failed, so one slice that timed out
  // sat behind "clean — N source(s) scanned" with exit 0 and no marker (dotfiles #832).
  const sb = sandbox();
  const env = stubOtelqFailingNewest(sb, lokiPayload({ prompt: 'ordinary text' }));
  const r = run(['--loki', '--since', '2'], sb, env);
  assert.strictEqual(r.status, 3, `expected could-not-evaluate, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.doesNotMatch(r.stdout, /clean —/);
  assert.match(r.stdout, /1 failed: Loki slice 1h\.\.0h/, 'the verdict names the slice that was not scanned');
  const rows = fs.readFileSync(sb.pending, 'utf8').trim().split('\n');
  assert.strictEqual(rows.length, 1, `one incomplete run is one marker row: ${rows}`);
  const [, count, why] = rows[0].split('\t');
  assert.strictEqual(count, '0');
  assert.match(why, /1 source\(s\) failed to scan: Loki slice 1h\.\.0h/);
});

test('a failed slice does not hide a finding in the slices that did scan', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelqFailingNewest(sb, lokiPayload({ prompt: `token ${syntheticPat()}` }));
  const r = run(['--loki', '--since', '2'], sb, env);
  assert.strictEqual(r.status, 1, `expected the finding to win: ${r.stdout}${r.stderr}`);
  assert.match(fs.readFileSync(sb.log, 'utf8'), /"rule":"github-pat"/);
  assert.match(r.stdout, /Not scanned: Loki slice 1h\.\.0h/);
  const counts = fs.readFileSync(sb.pending, 'utf8').trim().split('\n').map((row) => row.split('\t')[1]);
  assert.deepStrictEqual(counts.sort(), ['0', '1'], 'one could-not-run row beside the finding row');
});

test('a missing otelq reports could-not-evaluate, never clean', { skip }, () => {
  const sb = sandbox();
  const bin = path.join(sb.dir, 'emptybin');
  fs.mkdirSync(bin, { recursive: true });
  const r = run(['--loki', '--since', '1'], sb, { PATH: `${bin}:/usr/bin:/bin` });
  assert.strictEqual(r.status, 3, `expected exit 3, got ${r.status}: ${r.stdout}${r.stderr}`);
  assert.match(r.stderr, /otelq unavailable/);
});

test('every verdict names the stores it covered', { skip }, () => {
  // "clean across 37 source(s)" cannot be told apart from a scan that skipped a whole
  // store. For one day --loki lived only in the systemd unit, so a hand-run scan covered
  // transcripts alone and printed exactly that -- a clean verdict for a store it never
  // opened, which is the could-not-run-reads-as-clean failure this tool exists to prevent.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  assert.match(run(['--loki', '--since', '1'], sb, env).stdout, /in transcripts\+loki/);
});

test('--no-loki says so in the verdict rather than looking complete', { skip }, () => {
  // The rejecting half: opting out must be visible in the output, or the escape hatch
  // recreates the trap it exists to make explicit.
  const sb = sandbox();
  const r = run(['--no-loki', '--session', path.join(sb.projects, 'clean.jsonl')], sb);
  assert.match(r.stdout, /scanned in transcripts\./, 'the verdict covers transcripts alone');
  // Naming the skip is the point -- "Loki skipped (--no-loki)" is the opposite of the
  // silent partial coverage this test guards. What must never appear is loki inside the
  // list of stores the verdict claims to have covered.
  assert.match(r.stdout, /Loki skipped/, 'the skip is stated, not silent');
  assert.doesNotMatch(r.stdout, /scanned in transcripts\+loki/,
    'a skipped store must not appear as covered');
});

test('macOS skips Loki by default, says why, and --loki still turns it on', { skip }, () => {
  // The work Mac has no Loki by design (org telemetry override), so defaulting to Loki there
  // only failed every slice. Spawned directly: run() would add --no-loki and hide the default.
  const sb = sandbox();
  // gitleaks stays on PATH; otelq does not, so the --loki half never reaches a real Loki.
  const noOtelq = process.env.PATH.split(':').filter((d) => !fs.existsSync(path.join(d, 'otelq'))).join(':');
  const scan = (args) => spawnSync(PYTHON, [SCANNER, ...args], {
    encoding: 'utf8',
    env: {
      ...process.env,
      PATH: noOtelq,
      CLAUDE_TRANSCRIPT_SCAN_OS: 'Darwin',
      CLAUDE_TRANSCRIPT_ROOT: path.join(sb.dir, 'projects'),
      CLAUDE_TRANSCRIPT_LEAK_LOG: sb.log,
      CLAUDE_TRANSCRIPT_LEAK_BASELINE: sb.baseline,
      CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: sb.glConfig,
      CLAUDE_TRANSCRIPT_LEAK_PENDING: sb.pending,
      GITLEAKS_BIN: GITLEAKS,
    },
  });
  const clean = path.join(sb.projects, 'clean.jsonl');
  const off = scan(['--session', clean]);
  assert.strictEqual(off.status, 0, off.stderr);
  assert.match(off.stdout, /Loki skipped \(no Loki on macOS/, 'the default skip names its reason');
  assert.doesNotMatch(off.stdout, /scanned in transcripts\+loki/, 'a skipped store is not claimed');
  // The rejecting half: --loki overrides the platform default. PATH holds no otelq, so a
  // scan that really tried Loki reports could-not-evaluate rather than skipping it.
  const on = scan(['--loki', '--session', clean]);
  assert.strictEqual(on.status, 3, '--loki makes Loki required on macOS too');
  assert.match(on.stderr, /otelq unavailable — did not scan Loki/, 'it tried Loki rather than skipping it');
});

test('an agent user skips Loki on every path, and the operator does not', { skip }, () => {
  const sb = sandbox();
  const noOtelq = process.env.PATH.split(':').filter((d) => !fs.existsSync(path.join(d, 'otelq'))).join(':');
  const scanAs = (agent) => {
    const config = path.join(sb.dir, `xdg-${agent}`);
    fs.mkdirSync(path.join(config, 'chezmoi'), { recursive: true });
    fs.writeFileSync(path.join(config, 'chezmoi', 'chezmoi.toml'), `[data]\n    agent = ${agent}\n`);
    return spawnSync(PYTHON, [SCANNER, '--session', path.join(sb.projects, 'clean.jsonl')], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: noOtelq,
        XDG_CONFIG_HOME: config,
        CLAUDE_TRANSCRIPT_SCAN_OS: 'Linux',
        CLAUDE_TRANSCRIPT_ROOT: path.join(sb.dir, 'projects'),
        CLAUDE_TRANSCRIPT_LEAK_LOG: sb.log,
        CLAUDE_TRANSCRIPT_LEAK_BASELINE: sb.baseline,
        CLAUDE_TRANSCRIPT_GITLEAKS_CONFIG: sb.glConfig,
        CLAUDE_TRANSCRIPT_LEAK_PENDING: sb.pending,
        GITLEAKS_BIN: GITLEAKS,
      },
    });
  };
  const agent = scanAs(true);
  assert.strictEqual(agent.status, 0, agent.stderr);
  assert.match(agent.stdout, /Loki skipped \(agent user/);
  // PATH holds no otelq, so a scan that tried Loki is could-not-evaluate.
  const operator = scanAs(false);
  assert.strictEqual(operator.status, 3);
  assert.match(operator.stderr, /otelq unavailable — did not scan Loki/);
});

test('an hourly slice asks for an hourly WIDTH, not a window back to now', { skip }, () => {
  // The bug that made this whole area wrong. --since is the window WIDTH and --until moves
  // its END, so a slice is `--since <width> --until Nh`. It read `--since ${h}h` until
  // 2026-08-31, making slice 30 a THIRTY-hour window ending 29h ago -- every slice
  // re-scanned everything newer than it. Two abutting slices returned an identical 4858
  // entries against an authoritative 4130 for the whole 30h period.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  const argsLog = path.join(sb.dir, 'otelq-args.txt');
  fs.writeFileSync(path.join(sb.dir, 'bin', 'otelq'),
    `#!/bin/sh\necho "$*" >> '${argsLog}'\ncat <<'JSON'\n${lokiPayload({ prompt: 'ordinary text' })}\nJSON\n`);
  const r = run(['--loki', '--since', '2'], sb, env);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  const calls = fs.readFileSync(argsLog, 'utf8').trim().split('\n');
  assert.strictEqual(calls.length, 2, 'one query per hourly slice');
  assert.match(calls[0], /--stream --since 70m --until 1h /, 'the width is a fixed slice width');
  assert.match(calls[1], /--stream --since 70m --until 0h /);
  assert.ok(!calls.some((c) => /--since \d+h /.test(c)), 'never the distance back to now');
});

test('every slice reads only this host\'s events, and a store with no node in full', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  const argsLog = path.join(sb.dir, 'otelq-args.txt');
  fs.writeFileSync(path.join(sb.dir, 'bin', 'otelq'),
    `#!/bin/sh\nprintf '%s\\n' "$2" >> '${argsLog}'\ncat <<'JSON'\n${lokiPayload({ prompt: 'ordinary text' })}\nJSON\n`);
  const r = run(['--loki', '--since', '2'], sb, env);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  const queries = fs.readFileSync(argsLog, 'utf8').trim().split('\n');
  assert.strictEqual(queries.length, 2);
  for (const q of queries) {
    assert.ok(q.includes(`| node="" or node=\`${os.hostname()}\` | keep `), q);
  }
});

test('a finding reached twice in one run is counted once', { skip }, () => {
  // Slices overlap by ten minutes on purpose, because each query computes `now` when it
  // runs and exactly-abutting windows drift apart. That hands the same finding back twice,
  // so the run must dedupe or the overlap would inflate every count.
  const sb = sandbox();
  const dup = lokiPayload(
    { tool_parameters: `{"full_command":"GITHUB_TOKEN=${syntheticPat()} gh pr list"}` },
  );
  // The stub answers EVERY slice with the same payload, so a 3h scan sees it three times.
  const env = stubOtelq(sb, dup);
  const r = run(['--loki', '--since', '3'], sb, env);
  assert.strictEqual(r.status, 1);
  const records = fs.readFileSync(sb.log, 'utf8').trim().split('\n').filter(Boolean);
  assert.strictEqual(records.length, 1,
    `the same fingerprint across slices is one finding, got ${records.length}`);
  assert.match(r.stdout, /1 new finding/);
});

test('two DIFFERENT findings in one run are both kept', { skip }, () => {
  // The rejecting half: a dedupe keyed too broadly would collapse distinct credentials
  // into one and hide a real leak, which is worse than the double-count it fixes.
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload(
    { tool_parameters: `{"full_command":"GITHUB_TOKEN=${syntheticPat()} gh pr list"}` },
    { prompt: `a second, different one: ${syntheticPat('pat two')}` },
  ));
  const r = run(['--loki', '--since', '1'], sb, env);
  assert.strictEqual(r.status, 1);
  const records = fs.readFileSync(sb.log, 'utf8').trim().split('\n').filter(Boolean);
  assert.strictEqual(records.length, 2, 'distinct fingerprints must survive the dedupe');
});

test('a bad argument is a usage error, not a silent pass', { skip }, () => {
  const sb = sandbox();
  assert.strictEqual(run(['--nope'], sb).status, 2);
  assert.strictEqual(run(['--since', 'yesterday'], sb).status, 2);
  // A flag with no value takes the empty string. The shell version re-read the same flag
  // forever here, because `shift 2` fails when one argument remains.
  assert.strictEqual(run(['--since'], sb).status, 2);
  assert.strictEqual(run(['--session'], sb).status, 2);
  assert.strictEqual(run(['--session', path.join(sb.dir, 'absent.jsonl')], sb).status, 2);
});

// ── The pending marker ────────────────────────────────────────────────────────
//
// Both unattended callers used to throw the verdict away: session-end.sh backgrounds this
// with its output discarded, and the timer's journal line reaches nobody on a headless
// host. notify-send does not close that (it needs a daemon) and neither does osascript
// (it needs a Mac). The marker is the platform-independent half, read back by
// the statusline (statusline-command.sh) until it is cleared.

test('a finding leaves a durable marker, not just a log line', { skip }, () => {
  const sb = sandbox();
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(r.status, 1);
  const rows = fs.readFileSync(sb.pending, 'utf8').trim().split('\n');
  assert.strictEqual(rows.length, 1, 'one run reports one row');
  const [ts, count, log] = rows[0].split('\t');
  assert.match(ts, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/, 'the row is timestamped');
  assert.strictEqual(Number(count) > 0, true, `expected a positive count, got ${count}`);
  assert.strictEqual(log, sb.log, 'the row points at the log holding the detail');
});

test('a finding re-found by a later scan is not counted again', { skip }, () => {
  // Loki is machine-wide, so every SessionEnd scan in its window re-finds the same event.
  // Three sessions ending a second apart wrote three count-1 rows for one leak, and the
  // statusline summed them into "3 transcript leak(s)" (dotfiles #785).
  const sb = sandbox();
  const dirty = path.join(sb.projects, 'dirty.jsonl');
  run(['--session', dirty], sb);
  const r = run(['--session', dirty], sb);
  assert.strictEqual(r.status, 1, 'the finding is still unbaselined, so the verdict stays 1');
  const rows = fs.readFileSync(sb.pending, 'utf8').trim().split('\n');
  assert.strictEqual(rows.length, 1, `a repeat finding must not add a row, got: ${rows.join(' | ')}`);
  const [, count, , fps] = rows[0].split('\t');
  assert.strictEqual(fps.split(',').length, Number(count), 'the count is the number of fingerprints held');
});

test('a clean transcript writes no marker', { skip }, () => {
  const sb = sandbox();
  const r = run(['--session', path.join(sb.projects, 'clean.jsonl')], sb);
  assert.strictEqual(r.status, 0);
  assert.strictEqual(fs.existsSync(sb.pending), false,
    'a clean run must not arm the banner — a marker nobody can clear by fixing anything '
    + 'is how the banner stops being read');
});

test('--clear-pending disarms the banner and keeps the evidence', { skip }, () => {
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(fs.existsSync(sb.pending), true, 'precondition: the marker is armed');
  const before = fs.readFileSync(sb.log, 'utf8');

  const r = run(['--clear-pending'], sb);
  assert.strictEqual(r.status, 0);
  assert.strictEqual(fs.existsSync(sb.pending), false, 'the marker is gone');
  // The reverse operation must not also destroy the record. Rotating a credential settles
  // a finding; it does not mean the finding never happened.
  assert.strictEqual(fs.readFileSync(sb.log, 'utf8'), before, 'the log is untouched');
  assert.strictEqual(fs.existsSync(sb.baseline), false, 'nothing was baselined');
});

test('--accept-baseline also disarms the banner', { skip }, () => {
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  assert.strictEqual(fs.existsSync(sb.pending), true, 'precondition: the marker is armed');
  accept(sb);
  assert.strictEqual(fs.existsSync(sb.pending), false,
    'everything outstanding is now baselined, so the banner has nothing left to report');
});

// Exit 3 is the one verdict with no other durable trace: a finding lands in the log, but a
// scan that never ran leaves nothing at all — which is indistinguishable from a clean run.
test('a scan that could not run records that it could not run', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  // PATH stays real — emptying it means the interpreter itself cannot be found, and the
  // test fails for a reason that has nothing to do with the scanner. HOME is redirected so the prek
  // cache glob finds nothing either; between them the scanner has no gitleaks to resolve.
  const r = run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb, {
    PATH: '/usr/bin:/bin',
    GITLEAKS_BIN: '/nonexistent',
    HOME: sb.dir,
  });
  assert.strictEqual(r.status, 3, `expected could-not-evaluate, got ${r.status}: ${r.stdout}${r.stderr}`);
  const [ts, count, why] = fs.readFileSync(sb.pending, 'utf8').trim().split('\t');
  assert.match(ts, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  assert.strictEqual(count, '0', 'a could-not-evaluate row carries count 0, not a finding count');
  assert.match(why, /gitleaks/, `the row says what was missing, got: ${why}`);
});

// The bug this pair pins: --accept-baseline used to rescan with its own 24h window and baseline
// whatever THAT found, so a leak that appeared after triage was accepted unseen, and a triaged
// finding older than the window was never baselined while its marker was still cleared.
test('--accept-baseline takes the marker fingerprints and scans nothing', { skip }, () => {
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  const marked = fs.readFileSync(sb.pending, 'utf8').trim().split('\t')[3];
  // A leak that appears after the operator read the marker. A rescan would accept it.
  fs.writeFileSync(path.join(sb.projects, 'late.jsonl'),
    JSON.stringify({ type: 'assistant', message: { role: 'assistant', content: [{ type: 'text', text: 'GITHUB_TOKEN=ghp_4kM8vB2nQ7wR5xT9zY1cD3fH6jL0pS8uA2eG' }] } }) + '\n');
  // No gitleaks and no otelq resolvable: only a path that never scans can succeed.
  const r = accept(sb, { PATH: '/usr/bin:/bin', GITLEAKS_BIN: '/nonexistent', HOME: sb.dir });
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.strictEqual(fs.readFileSync(sb.baseline, 'utf8').trim(), marked, 'exactly the marker fingerprint');
  assert.strictEqual(fs.existsSync(sb.pending), false, 'the marker is cleared');
  const after = run(['--session', path.join(sb.projects, 'late.jsonl')], sb);
  assert.strictEqual(after.status, 1, 'the unseen leak is still reported');
});

test('--accept-baseline with no marker accepts nothing', { skip }, () => {
  const sb = sandbox();
  const r = run(['--accept-baseline'], sb);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /nothing accepted/);
  assert.strictEqual(fs.existsSync(sb.baseline), false, 'no baseline is written');
});

test('--accept-baseline keeps the could-not-scan rows', { skip }, () => {
  const sb = sandbox();
  run(['--session', path.join(sb.projects, 'dirty.jsonl')], sb);
  const down = '2026-10-25T00:00:00Z\t0\t1 source(s) failed to scan: loki';
  fs.appendFileSync(sb.pending, down + '\n');
  const r = accept(sb);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.strictEqual(fs.readFileSync(sb.pending, 'utf8').trim(), down,
    'nothing was accepted for an unscanned source, so its row stays');
});

// dotfiles #1505: an accept baselined every finding row in the marker, so approving the 4
// findings of one alert also approved 20 older ones the operator never read. A row a
// SessionEnd scan appends after the alert is unread too, whichever end of the marker it is.
function markTwoRuns(sb) {
  const older = '2026-11-13T04:00:00Z\t1\t' + sb.log + '\tprivate-key:old.jsonl:aaaaaaaaaaaaaaaa';
  const newest = '2026-12-03T04:00:00Z\t1\t' + sb.log + '\tgithub-pat:new.jsonl:bbbbbbbbbbbbbbbb';
  fs.writeFileSync(sb.pending, older + '\n' + newest + '\n');
  return { older, newest };
}

test('--accept-baseline alone names every row and fingerprint and accepts nothing', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  markTwoRuns(sb);
  const before = fs.readFileSync(sb.pending, 'utf8');
  const r = run(['--accept-baseline'], sb);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /2026-11-13T04:00:00Z {2}1 finding\(s\)\n {4}private-key:old\.jsonl:a{16}/);
  assert.match(r.stdout, /2026-12-03T04:00:00Z {2}1 finding\(s\)\n {4}github-pat:new\.jsonl:b{16}/);
  assert.match(r.stdout, /--accept-baseline --through 2026-12-03T04:00:00Z/);
  assert.strictEqual(fs.existsSync(sb.baseline), false, 'nothing is baselined');
  assert.strictEqual(fs.readFileSync(sb.pending, 'utf8'), before, 'the marker is untouched');
});

test('the listing marks a fingerprint whose transcript was deleted', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  markTwoRuns(sb);
  fs.appendFileSync(sb.pending, `2026-12-04T04:00:00Z\t1\t${sb.log}\tgeneric-api-key:loki:cccccccccccccccc\n`);
  fs.writeFileSync(path.join(sb.projects, 'new.jsonl'), CLEAN);
  const r = run(['--accept-baseline'], sb);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /^ {4}private-key:old\.jsonl:a{16} {2}transcript deleted$/m);
  assert.match(r.stdout, /^ {4}github-pat:new\.jsonl:b{16}$/m);
  assert.match(r.stdout, /^ {4}generic-api-key:loki:c{16}$/m);
  assert.match(r.stdout, /^1 finding\(s\) name a transcript no longer under /m);
});

test('--through accepts the rows up to its stamp and leaves a later row armed', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  const { newest } = markTwoRuns(sb);
  const r = run(['--accept-baseline', '--through', '2026-11-13T04:00:00Z'], sb);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.strictEqual(fs.readFileSync(sb.baseline, 'utf8'), 'private-key:old.jsonl:aaaaaaaaaaaaaaaa\n');
  assert.match(r.stdout, /private-key:old\.jsonl:a{16} {2}found 2026-11-13T04:00:00Z/);
  assert.match(r.stdout, /1 finding row\(s\) stamped after 2026-11-13T04:00:00Z were NOT accepted/);
  assert.strictEqual(fs.readFileSync(sb.pending, 'utf8').trim(), newest, 'the unread row stays armed');
});

test('--through alone, or with a value that is not a marker stamp, is a usage error', { skip: PYTHON ? false : skip }, () => {
  const sb = sandbox();
  markTwoRuns(sb);
  assert.strictEqual(run(['--through', '2026-12-03T04:00:00Z'], sb).status, 2);
  // A loose value compares as a string, so `9` would sort after every stamp and accept all.
  assert.strictEqual(run(['--accept-baseline', '--through', '9'], sb).status, 2);
  assert.strictEqual(fs.existsSync(sb.baseline), false, 'nothing is baselined');
});

// A zero row's fifth column is where the period it failed to cover begins.
const hoursAgo = (h) => new Date(Date.now() - h * 3600e3).toISOString().replace(/\.\d+Z$/, 'Z');
const zeroRow = (from, to) => `${hoursAgo(to)}\t0\t1 source(s) failed to scan: loki\t\t${hoursAgo(from)}`;
const markerRows = (sb) => fs.readFileSync(sb.pending, 'utf8').trim().split('\n');

test('a clean scan drops the could-not-scan row it covers and keeps the finding row', { skip }, () => {
  const sb = sandbox();
  const payload = lokiPayload({ prompt: 'ordinary text' });
  assert.strictEqual(run(['--loki', '--since', '2'], sb, stubOtelqFailingNewest(sb, payload)).status, 3);
  const finding = `${hoursAgo(1)}\t1\t${sb.log}\tgithub-pat:new.jsonl:bbbbbbbbbbbbbbbb`;
  fs.appendFileSync(sb.pending, finding + '\n');
  const r = run(['--loki', '--since', '3'], sb, stubOtelq(sb, payload));
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(markerRows(sb), [finding]);
});

test('a could-not-scan row stays until clean scans together cover its whole period', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  fs.writeFileSync(`${sb.pending}.covered`, `${hoursAgo(40)}\t${hoursAgo(10)}\n`);
  const startsEarlier = zeroRow(60, 50);
  const noPeriod = `${hoursAgo(20)}\t0\t1 source(s) failed to scan: loki`;
  fs.writeFileSync(sb.pending, [zeroRow(30, 20), startsEarlier, noPeriod].join('\n') + '\n');
  run(['--loki', '--since', '12'], sb, env);
  assert.deepStrictEqual(markerRows(sb), [startsEarlier, noPeriod]);
});

test('a --session scan and a --no-loki scan cover no period', { skip }, () => {
  const sb = sandbox();
  const env = stubOtelq(sb, lokiPayload({ prompt: 'ordinary text' }));
  const row = zeroRow(0.5, 0.25);
  fs.writeFileSync(sb.pending, row + '\n');
  fs.rmSync(path.join(sb.projects, 'dirty.jsonl'));
  assert.strictEqual(run(['--loki', '--session', path.join(sb.projects, 'clean.jsonl')], sb, env).status, 0);
  // run() adds --no-loki to any call without --loki.
  assert.match(run(['--since', '1'], sb).stdout, /clean — 1 source/);
  assert.deepStrictEqual(markerRows(sb), [row], 'neither run read the whole period');
});

// --- values public by construction -------------------------------------------------------
// The 2026-12-18 triage found every pending finding was one of these classes. Each test
// below scans a dropped value beside one that must still fire, and checks the verdict
// counts the drop. Fixtures are assembled at runtime: written out, each would trip this
// repo's own pre-commit gitleaks.
const pemHead = (kind) => `-----BEGIN ${kind} PRIVATE KEY-----`;
const pemFoot = (kind) => `-----END ${kind} PRIVATE KEY-----`;

function findingRules(sb) {
  return fs.readFileSync(sb.log, 'utf8').trim().split('\n').map((l) => JSON.parse(l).rule);
}

function scanText(text, env = {}) {
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  return { sb, r: run(['--session', writeTranscript(sb, 'case.jsonl', text)], sb, env) };
}

// A checkout of the public repo holding `text`, with the origin/master ref the scanner reads.
function publicRepo(sb, text) {
  const git = (...args) => execFileSync('git', ['-C', sb.publicRepo, ...args], {
    env: { ...process.env, GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@t', GIT_COMMITTER_NAME: 't',
      GIT_COMMITTER_EMAIL: 't@t' },
  });
  fs.mkdirSync(sb.publicRepo);
  git('init', '-q');
  fs.writeFileSync(path.join(sb.publicRepo, 'fixture.py'), text);
  git('add', '.');
  git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'x');
  git('update-ref', 'refs/remotes/origin/master', 'HEAD');
}

test('a renderer stub is dropped and counted; a real-shaped secret after it on the same line fires', { skip }, () => {
  // One line gives both matches one fingerprint, so the drop must not claim it first.
  const stub = ['stub', 'monitor', 'discord', 'webhook', 'url'].join('-');
  const { sb, r } = scanText(`DISCORD_CLIENT_SECRET="${stub}" DISCORD_CLIENT_SECRET=Q${derive('discord-client-secret', 31)}`);
  assert.strictEqual(r.status, 1, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(findingRules(sb), ['discord-client-secret']);
  assert.match(r.stdout, /1 public value\(s\) dropped: 1 renderer stub\./);
});

test('a private-key header with no key body is dropped and counted', { skip }, () => {
  const text = `    secret = "${pemHead('OPENSSH')}"\n`
    + '    with pytest.raises(ValueError, match=r"expected 7 lines from the host read") as err:\n'
    + `${pemFoot('OPENSSH')}`;
  const { r } = scanText(text);
  assert.strictEqual(r.status, 0, `${r.stdout}${r.stderr}`);
  assert.match(r.stdout, /clean — 1 source\(s\) scanned in transcripts\. 1 public value\(s\) dropped: 1 key header with no body\./);
});

test('a real-shaped key body fires, even with its header line committed', { skip }, () => {
  // git grep -f reads a pattern per line, so a multi-line value asked whole would match on
  // its header alone.
  const body = [1, 2, 3].map((i) => derive(`pem body ${i}`, 64)).join('\n');
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  publicRepo(sb, `secret = "${pemHead('RSA')}"\n`);
  const r = run(['--session', writeTranscript(sb, 'key.jsonl', `${pemHead('RSA')}\n${body}\n${pemFoot('RSA')}`)], sb);
  assert.strictEqual(r.status, 1, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(findingRules(sb), ['private-key']);
  assert.doesNotMatch(r.stdout, /dropped/);
});

test('a YOUR- documentation placeholder is dropped and counted; a real-shaped token fires', { skip }, () => {
  const placeholder = ['YOUR', 'TOKEN'].join('-');
  const { sb, r } = scanText(`curl -H 'Authorization: token ${placeholder}' https://api.github.com/user\n`
    + `curl -H 'Authorization: token Q${derive('curl auth header', 39)}' https://api.github.com/user`);
  assert.strictEqual(r.status, 1, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(findingRules(sb), ['curl-auth-header']);
  assert.match(r.stdout, /1 public value\(s\) dropped: 1 doc placeholder\./);
});

test('a value committed in the public repo is dropped; one character off still fires', { skip }, () => {
  const committed = syntheticPat('committed in the public repo');
  const last = committed.at(-1);
  const offByOne = committed.slice(0, -1) + (last === 'Q' ? 'R' : 'Q');
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  publicRepo(sb, `VECTOR = "${committed}"\n`);
  const r = run(['--session', writeTranscript(sb, 'repo.jsonl', `GITHUB_TOKEN=${committed}\nGITHUB_TOKEN=${offByOne}`)], sb);
  assert.strictEqual(r.status, 1, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(findingRules(sb), ['github-pat']);
  assert.match(r.stdout, /1 public value\(s\) dropped: 1 committed in the server repo\./);
  assert.doesNotMatch(fs.readFileSync(sb.log, 'utf8'), new RegExp(offByOne.slice(4)), 'the log must not repeat the value');
});

test('a value that occurs in the public repo only inside a longer token still fires', { skip }, () => {
  const committed = syntheticPat('inside a longer token');
  const sb = sandbox();
  fs.writeFileSync(sb.glConfig, NARROW);
  publicRepo(sb, `VECTOR = "${committed}extra"\n`);
  const r = run(['--session', writeTranscript(sb, 'longer.jsonl', `GITHUB_TOKEN=${committed}`)], sb);
  assert.strictEqual(r.status, 1, `${r.stdout}${r.stderr}`);
  assert.deepStrictEqual(findingRules(sb), ['github-pat']);
  assert.doesNotMatch(r.stdout, /dropped/);
});

test('the verdict says the committed-value check was off only when a value reached it', { skip }, () => {
  const off = /The committed-value check was off: \S+ has no origin\/master\./;
  const noRepo = scanText(`GITHUB_TOKEN=${syntheticPat('no public repo')}`);
  assert.strictEqual(noRepo.r.status, 1, `${noRepo.r.stdout}${noRepo.r.stderr}`);
  assert.deepStrictEqual(findingRules(noRepo.sb), ['github-pat']);
  assert.match(noRepo.r.stdout, off);
  // A key header with no body is dropped before the committed check, so nothing reached it.
  const unasked = scanText(`secret = "${pemHead('OPENSSH')}"\n${pemFoot('OPENSSH')}`);
  assert.strictEqual(unasked.r.status, 0, `${unasked.r.stdout}${unasked.r.stderr}`);
  assert.doesNotMatch(unasked.r.stdout, off);
});

test('drop_reason drops exactly the four classes, over enumerated and seeded inputs', { skip: PYTHON ? false : 'python3 unavailable' }, () => {
  // The pure core, loaded from the scanner. Each class is checked against inputs one step
  // outside it, which must still count.
  const out = execFileSync(PYTHON, ['-c', `
import importlib.util, random
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("scan", ${JSON.stringify(SCANNER)})
spec = importlib.util.spec_from_loader("scan", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
never = lambda v: False
rng = random.Random(1597)
B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
bad = []

head, foot = "-----BEGIN RSA PRIV" "ATE KEY-----", "-----END RSA PRIV" "ATE KEY-----"
for n in range(0, 81):
    body = "".join(rng.choice(B64) for _ in range(n))
    key = f"{head}\\n{body}\\n{foot}"
    want = "key header with no body" if n < 64 else None
    if m.drop_reason("private-key", key, never) != want:
        bad.append(("private-key", n))
    if m.drop_reason("generic-api-key", key, never) is not None:
        bad.append(("other rule", n))

for mask in range(16):
    word = "".join(c.upper() if mask >> i & 1 else c for i, c in enumerate("your"))
    for tail in ("-TOKEN", "_CLIENT_ID:YOUR_CLIENT_SECRET", "", "-token-here"):
        if m.drop_reason("curl-auth-header", word + tail, never) != "doc placeholder":
            bad.append(("placeholder", word + tail))
        digit = word + tail + str(rng.randrange(10))
        if m.drop_reason("curl-auth-header", digit, never) is not None:
            bad.append(("placeholder with digit", digit))
        if m.drop_reason("curl-auth-header", "x" + word + tail, never) is not None:
            bad.append(("placeholder not leading", word + tail))

STUB = "abcdefghijklmnopqrstuvwxyz0123456789-"
for _ in range(500):
    stub = "stub-" + "".join(rng.choice(STUB) for _ in range(rng.randrange(1, 40)))
    if m.drop_reason("discord-client-secret", stub, never) != "renderer stub":
        bad.append(("stub", stub))
    i = rng.randrange(5, len(stub) + 1)
    off = stub[:i] + rng.choice("ABCXYZ_./") + stub[i:]
    if m.drop_reason("discord-client-secret", off, never) is not None:
        bad.append(("stub with a foreign char", off))

for _ in range(200):
    value = "Q" + "".join(rng.choice(B64) for _ in range(39))
    if m.drop_reason("github-pat", value, lambda v: v == value) != "committed in the server repo":
        bad.append(("committed", value))
    if m.drop_reason("github-pat", value, never) is not None:
        bad.append(("not committed", value))

always = lambda v: True
for n in range(1, 41):
    value = "Q" + "".join(rng.choice(B64) for _ in range(n - 1))
    want = "committed in the server repo" if n >= 20 else None
    if m.drop_reason("github-pat", value, always) != want:
        bad.append(("committed floor", n))
print(bad)
`], { encoding: 'utf8' });
  assert.strictEqual(out.trim(), '[]');
});

test('_loki_text reads every string leaf of a JSON tool field beside its key and leaves other text alone', { skip: PYTHON ? false : 'python3 unavailable' }, () => {
  const out = execFileSync(PYTHON, ['-c', `
import importlib.util, json, random
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("scan", ${JSON.stringify(SCANNER)})
spec = importlib.util.spec_from_loader("scan", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
rng = random.Random(1600)
CHARS = "abcXYZ019 -_=:'\\"\\\\/\\n\\t{}[],é✓"
def word():
    return "".join(rng.choice(CHARS) for _ in range(rng.randrange(0, 30)))
def slice_of(stream):
    return {"data": {"result": [{"stream": stream}]}}
bad = []
for _ in range(500):
    leaves = [word() for _ in range(rng.randrange(1, 4))]
    if rng.random() < 0.5:
        doc = {f"k{i}": v for i, v in enumerate(leaves)}
        want = "\\n".join(f'"k{i}": "{v}"' for i, v in enumerate(leaves))
    else:
        doc, want = leaves, "\\n".join(leaves)
    for field in ("tool_input", "tool_parameters"):
        got = m._loki_text(slice_of({field: json.dumps(doc)}))
        if got != want:
            bad.append((field, doc, got))
    plain = word()
    try:
        json.loads(plain)
        is_json = True
    except ValueError:
        is_json = False
    if not is_json and m._loki_text(slice_of({"tool_input": plain})) != plain:
        bad.append(("plain", plain))
    as_prompt = json.dumps(doc)
    if m._loki_text(slice_of({"prompt": as_prompt})) != as_prompt:
        bad.append(("prompt", as_prompt))
for scalar in ('"a string"', "12345", "true", "null"):
    if m._loki_text(slice_of({"tool_input": scalar})) != scalar:
        bad.append(("scalar", scalar))
print(bad[:5])
`], { encoding: 'utf8' });
  assert.strictEqual(out.trim(), '[]');
});
