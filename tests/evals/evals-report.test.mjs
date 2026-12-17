import { test } from 'node:test';
import assert from 'node:assert';
import { parseThreshold, aggregateCase, skippedCase, overallExitCode, sweepCostUsd, formatReport } from '../../evals/lib/report.mjs';

const ok = (pass) => ({ status: 'ok', pass });
const infra = () => ({ status: 'infra_error' });

test('parseThreshold parses all and rate', () => {
  assert.deepStrictEqual(parseThreshold('all'), { kind: 'all' });
  assert.deepStrictEqual(parseThreshold('rate>=4/5'), { kind: 'rate', num: 4, den: 5 });
});

test('all: every healthy run must pass', () => {
  const c = { id: 'x', k: 5, threshold: 'all' };
  const passAll = aggregateCase(c, [ok(true), ok(true), ok(true), ok(true), ok(true)]);
  assert.strictEqual(passAll.status, 'PASS');
  const oneFail = aggregateCase(c, [ok(true), ok(false), ok(true), ok(true), ok(true)]);
  assert.strictEqual(oneFail.status, 'FAIL');
});

test('rate: passRate over healthy runs meets bar', () => {
  const c = { id: 'x', k: 5, threshold: 'rate>=4/5' };
  assert.strictEqual(aggregateCase(c, [ok(true), ok(true), ok(true), ok(true), ok(false)]).status, 'PASS');
  assert.strictEqual(aggregateCase(c, [ok(true), ok(true), ok(true), ok(false), ok(false)]).status, 'FAIL');
});

test('infra errors are excluded from denominator', () => {
  const c = { id: 'x', k: 5, threshold: 'rate>=4/5' };
  const r = aggregateCase(c, [ok(true), ok(true), ok(true), ok(true), infra()]);
  assert.strictEqual(r.healthy, 4);
  assert.strictEqual(r.passRate, 1);
  assert.strictEqual(r.status, 'PASS');
});

test('too few healthy runs is INCONCLUSIVE', () => {
  const c = { id: 'x', k: 5, threshold: 'all' };
  const r = aggregateCase(c, [ok(true), ok(true), infra(), infra(), infra()]);
  assert.strictEqual(r.status, 'INCONCLUSIVE');
});

test('overallExitCode is 1 if any case is not PASS', () => {
  assert.strictEqual(overallExitCode([{ status: 'PASS' }, { status: 'PASS' }]), 0);
  assert.strictEqual(overallExitCode([{ status: 'PASS' }, { status: 'FAIL' }]), 1);
  assert.strictEqual(overallExitCode([{ status: 'INCONCLUSIVE' }]), 1);
});

test('case costUsd sums every run, infra errors included', () => {
  const c = { id: 'x', k: 3, threshold: 'all' };
  const r = aggregateCase(c, [{ ...ok(true), costUsd: 0.25 }, { ...infra(), costUsd: 0.5 }, ok(true)]);
  assert.strictEqual(r.costUsd, 0.75);
});

test('sweepCostUsd sums the case reports', () => {
  assert.strictEqual(sweepCostUsd([{ costUsd: 0.25 }, { costUsd: 0.5 }]), 0.75);
});

test('a skipped case reports SKIPPED with no pass signal, no cost and no effect on the exit code', () => {
  const r = skippedCase({ id: 'x/001', k: 3, threshold: 'all' });
  assert.strictEqual(r.status, 'SKIPPED');
  assert.strictEqual(r.thresholdMet, null);
  assert.strictEqual(r.passes, 0);
  assert.strictEqual(r.costUsd, 0);
  assert.strictEqual(overallExitCode([{ status: 'PASS' }, r]), 0);
  assert.strictEqual(overallExitCode([{ status: 'FAIL' }, r]), 1);
  assert.match(formatReport([r]), /^SKIPPED\s+x\/001\s+\(not run\)$/);
});
