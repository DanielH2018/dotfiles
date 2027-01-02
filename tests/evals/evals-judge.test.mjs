import { test } from 'node:test';
import assert from 'node:assert';
import { JUDGE_AGENTS, SCHEMA, parseVerdict } from '../../evals/lib/judge.mjs';

test('the judge pins opus inside its definition and must return pass and reason', () => {
  assert.strictEqual(JSON.parse(JUDGE_AGENTS).judge.model, 'opus');
  assert.deepStrictEqual(JSON.parse(SCHEMA).required.sort(), ['pass', 'reason']);
});

test('parseVerdict reads strict JSON', () => {
  const v = parseVerdict('{"pass": true, "reason": "meets all conditions"}');
  assert.strictEqual(v.pass, true);
  assert.match(v.reason, /meets all/);
});

test('parseVerdict throws on garbage', () => {
  assert.throws(() => parseVerdict('not json'));
});
