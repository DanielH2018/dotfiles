import { test } from 'node:test';
import assert from 'node:assert';
import { mkdirSync, writeFileSync, readFileSync, chmodSync } from 'node:fs';
import os from 'node:os';
import { join } from 'node:path';
import { scratch } from '../lib/tmp.js';
import { ambientInstructions, buildAgentArgs, runAgent } from '../../evals/lib/claude-cli.mjs';
import { judge } from '../../evals/lib/judge.mjs';

const MAX_ARG_STRLEN = 131072;

test('buildAgentArgs uses -p, --agents/--agent, --tools "" and no --model/--permission-mode', () => {
  const args = buildAgentArgs({ agentsFile: '/tmp/a.json', name: 'x', maxBudgetUsd: 0.5 });
  assert.strictEqual(args[0], '-p');
  assert.strictEqual(args[args.indexOf('--agent') + 1], 'x');
  assert.strictEqual(args[args.indexOf('--agents') + 1], '/tmp/a.json');
  assert.strictEqual(args[args.indexOf('--output-format') + 1], 'json');
  // side-effect guard is empty --tools, not plan mode:
  assert.strictEqual(args[args.indexOf('--tools') + 1], '');
  assert.ok(!args.includes('--model'));
  assert.ok(!args.includes('--permission-mode'));
  assert.strictEqual(args[args.indexOf('--max-budget-usd') + 1], '0.5');
});

// Puts a stub `claude` first on PATH. Each call records its longest argv entry, its stdin,
// the --agents file it was handed, its folder's contents and its environment, then prints a successful result whose text is the
// judge-shaped verdict JSON, so both runAgent and judge accept it.
function stubClaude(t) {
  const dir = scratch(os.tmpdir(), 'eval-argv-', t);
  const log = join(dir, 'calls.jsonl');
  writeFileSync(join(dir, 'claude'), `#!/usr/bin/env node
const fs = require('node:fs');
const argv = process.argv.slice(2);
const agentsFile = argv[argv.indexOf('--agents') + 1];
fs.appendFileSync(${JSON.stringify(log)}, JSON.stringify({
  maxArgBytes: Math.max(...argv.map(a => Buffer.byteLength(a))),
  stdin: fs.readFileSync(0, 'utf8'),
  agents: fs.readFileSync(agentsFile, 'utf8'),
  files: fs.readdirSync('.'),
  env: Object.keys(process.env),
}) + '\\n');
process.stdout.write(JSON.stringify({ is_error: false, subtype: 'success', total_cost_usd: 0,
  result: JSON.stringify({ pass: true, reason: 'ok' }) }));
`);
  chmodSync(join(dir, 'claude'), 0o755);
  const prevPath = process.env.PATH;
  process.env.PATH = `${dir}:${prevPath}`;
  t.after(() => { process.env.PATH = prevPath; });
  return () => readFileSync(log, 'utf8').trim().split('\n').map(l => JSON.parse(l));
}

test('runAgent and judge keep a definition and input past 128 KiB out of argv', async (t) => {
  const calls = stubClaude(t);
  for (const size of [MAX_ARG_STRLEN - 1, MAX_ARG_STRLEN, 120_000 + MAX_ARG_STRLEN, 4 * MAX_ARG_STRLEN]) {
    const prompt = 'p'.repeat(size);
    const input = 'i'.repeat(size);
    const agentsJson = JSON.stringify({ big: { description: 'd', prompt } });
    const run = await runAgent({ agentsJson, name: 'big', input, retries: 0 });
    assert.strictEqual(run.status, 'ok', `size ${size}: ${run.reason}`);
    const verdict = await judge({ rubric: 'r', output: input, retries: 0 });
    assert.strictEqual(verdict.status, 'ok', `size ${size}: ${verdict.reason}`);
  }
  const seen = calls();
  assert.strictEqual(seen.length, 8);
  for (const c of seen) assert.ok(c.maxArgBytes < MAX_ARG_STRLEN, `argv entry of ${c.maxArgBytes} bytes`);
  const agentCall = seen[4];
  assert.strictEqual(JSON.parse(agentCall.agents).big.prompt.length, 120_000 + MAX_ARG_STRLEN);
  assert.strictEqual(agentCall.stdin.length, 120_000 + MAX_ARG_STRLEN);
  assert.ok(seen[7].stdin.endsWith('i'.repeat(4 * MAX_ARG_STRLEN)));
});

test('runAgent starts the CLI in a folder of its own with a bare environment', async (t) => {
  const calls = stubClaude(t);
  process.env.CLAUDE_EVAL_PROBE = 'x';
  process.env.ANTHROPIC_API_KEY ??= 'not-a-key';
  t.after(() => {
    delete process.env.CLAUDE_EVAL_PROBE;
    if (process.env.ANTHROPIC_API_KEY === 'not-a-key') delete process.env.ANTHROPIC_API_KEY;
  });
  await runAgent({ agentsJson: '{}', name: 'x', input: 'i', retries: 0 });
  const [call] = calls();
  assert.deepStrictEqual(call.files, ['agents.json']);
  assert.ok(call.env.includes('HOME'));
  assert.deepStrictEqual(call.env.filter(k => /^(CLAUDE|ANTHROPIC)_/.test(k)), []);
});

test('ambientInstructions finds the file a parent folder would load, and nothing in a clean tree', (t) => {
  const root = scratch(os.tmpdir(), 'eval-ambient-', t);
  const inner = join(root, 'a', 'b');
  mkdirSync(inner, { recursive: true });
  assert.strictEqual(ambientInstructions(inner), null);
  mkdirSync(join(root, '.claude'));
  writeFileSync(join(root, '.claude', 'CLAUDE.md'), 'x');
  assert.strictEqual(ambientInstructions(inner), join(root, '.claude', 'CLAUDE.md'));
});
