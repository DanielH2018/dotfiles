// home/private_dot_claude/workflows/security-sweep.js must never report code that nobody
// reviewed as code without findings. The Workflow tool runs the script's body with its own
// globals, and agent() answers null when a subagent is skipped or dies, so each test runs the
// body with a stub agent that fails at one stage.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const { srcPath } = require('./lib/paths');

const SCRIPT = srcPath('private_dot_claude', 'workflows', 'security-sweep.js');
const GLOBALS = ['agent', 'pipeline', 'parallel', 'log', 'phase', 'args'];
const AsyncFunction = (async () => {}).constructor;
const body = new AsyncFunction(...GLOBALS, fs.readFileSync(SCRIPT, 'utf8').replace(/^export const meta/, 'const meta'));

// As in the Workflow tool, an item whose stage throws becomes null and skips its later stages.
const pipeline = (items, ...stages) => Promise.all(items.map(async (item, i) => {
  try {
    let value = item;
    for (const stage of stages) value = await stage(value, item, i);
    return value;
  } catch {
    return null;
  }
}));
const parallel = (thunks) => Promise.all(thunks.map(async (thunk) => {
  try {
    return await thunk();
  } catch {
    return null;
  }
}));

const finding = (severity, title) => ({
  severity, confidence: 'HIGH', reachability: 'external-input', file: 'a.js', line: '1', title, detail: 'd', fix: 'f',
});

// Runs the sweep. Each of scope, review and verify replaces that stage's answer; review and
// verify receive the agent's label. By default the authz reviewer reports one HIGH finding.
async function sweep({ args, scope, review, verify } = {}) {
  const prompts = {};
  const logs = [];
  const agent = async (prompt, { label }) => {
    prompts[label] = prompt;
    const [stage] = label.split(':');
    if (stage === 'scope') return scope ? scope() : { files: ['a.js'], ref: 'origin/master...HEAD', usedFallback: false };
    if (stage === 'review') {
      if (review) return review(label);
      return { findings: label === 'review:authz' ? [finding('HIGH', 'open door')] : [] };
    }
    return verify ? verify(prompt) : { real: true, reasoning: 'r' };
  };
  const result = await body(agent, pipeline, parallel, (line) => logs.push(line), () => {}, args);
  return { result, prompts, logs };
}

test('a high finding whose verifier gave no verdict is listed as unverified, never dropped', async () => {
  for (const [verify, reason] of [
    [() => null, /returned no verdict/],
    [() => { throw new Error('API error'); }, /API error/],
  ]) {
    const { result } = await sweep({ verify });
    assert.strictEqual(result.confirmedCount, 0);
    assert.strictEqual(result.verificationFailedCount, 1);
    assert.deepStrictEqual(result.unverified.map((f) => [f.title, f.unverified]), [['open door', true]]);
    assert.match(result.unverified[0].reason, reason);
  }
});

test('findings without a verdict come first and are counted apart from the ones never sent to a verifier', async () => {
  const { result } = await sweep({
    review: (label) => ({
      findings: label === 'review:authz'
        ? [finding('LOW', 'low'), finding('MEDIUM', 'medium'), finding('HIGH', 'high'), finding('CRITICAL', 'critical')]
        : [],
    }),
    verify: () => null,
  });
  assert.deepStrictEqual(result.unverified.map((f) => f.title), ['critical', 'high', 'medium', 'low']);
  assert.deepStrictEqual([result.verificationFailedCount, result.notSentToVerifierCount], [2, 2]);
});

test('a finding a verifier refuted is dropped, and one it upheld is confirmed', async () => {
  const review = (label) => ({
    findings: label === 'review:authz' ? [finding('HIGH', 'upheld'), finding('HIGH', 'refuted')] : [],
  });
  const verify = (prompt) => ({ real: prompt.includes('upheld'), reasoning: 'r' });
  const { result } = await sweep({ review, verify });
  assert.deepStrictEqual(result.confirmed.map((f) => f.title), ['upheld']);
  assert.deepStrictEqual([result.unverified, result.notReviewed], [[], []]);
});

test('a dimension whose reviewer gave nothing is named in notReviewed and logged', async () => {
  const { result, logs } = await sweep({
    review: (label) => {
      if (label === 'review:crypto') return null;
      if (label === 'review:input') throw new Error('API error');
      return { findings: [] };
    },
  });
  assert.deepStrictEqual(result.notReviewed.map((n) => n.dimension).sort(), ['crypto', 'input']);
  for (const dimension of ['crypto', 'input']) {
    assert.ok(logs.some((line) => line.includes(`No ${dimension} review`)), logs.join('\n'));
  }
});

test('a scope agent that gave nothing is an error, not an empty scope', async () => {
  const { result } = await sweep({ scope: () => null });
  assert.match(result.error, /nothing was reviewed/);
  assert.strictEqual(result.note, undefined);
});

test('the ref the scope agent used reaches the reviewers and the result, and a fallback is logged', async () => {
  const plain = await sweep();
  assert.match(plain.prompts['review:authz'], /diff vs origin\/master\.\.\.HEAD\./);
  assert.strictEqual(plain.result.ref, 'origin/master...HEAD');
  assert.ok(!plain.logs.some((line) => line.includes('HEAD~1')), plain.logs.join('\n'));

  const fallback = await sweep({ scope: () => ({ files: ['a.js'], ref: 'HEAD~1', usedFallback: true }) });
  assert.strictEqual(fallback.result.ref, 'HEAD~1');
  assert.ok(fallback.logs.some((line) => line.includes('HEAD~1')), fallback.logs.join('\n'));
});

test('without a ref the base is resolved from origin/HEAD, by the scope agent or by each reviewer', async () => {
  assert.match((await sweep()).prompts.scope, /git symbolic-ref --short refs\/remotes\/origin\/HEAD/);

  const paths = await sweep({ args: { paths: ['a.js'] } });
  assert.strictEqual(paths.prompts.scope, undefined);
  assert.match(paths.prompts['review:authz'], /git symbolic-ref --short refs\/remotes\/origin\/HEAD/);

  const both = await sweep({ args: { paths: ['a.js'], ref: 'v1..v2' } });
  assert.match(both.prompts['review:authz'], /diff vs v1\.\.v2\./);
  assert.strictEqual(both.result.ref, 'v1..v2');
});
