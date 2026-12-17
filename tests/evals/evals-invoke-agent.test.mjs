import { test } from 'node:test';
import assert from 'node:assert';
import { writeFileSync, readFileSync, chmodSync } from 'node:fs';
import os from 'node:os';
import { join } from 'node:path';
import { scratch } from '../lib/tmp.js';
import { buildHermeticAgentArgs } from '../../evals/lib/claude-cli.mjs';
import { invokeAgent } from '../../evals/lib/invoke-agent.mjs';
import { judge } from '../../evals/lib/judge.mjs';

const MAX_ARG_STRLEN = 131072;

test('buildHermeticAgentArgs uses -p, --agents/--agent, --tools "" and no --model/--permission-mode', () => {
  const args = buildHermeticAgentArgs({ agentsFile: '/tmp/a.json', name: 'x', maxBudgetUsd: 0.5 });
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

test('buildHermeticAgentArgs adds --bare only when ANTHROPIC_API_KEY is set', () => {
  const prev = process.env.ANTHROPIC_API_KEY;
  delete process.env.ANTHROPIC_API_KEY;
  assert.ok(!buildHermeticAgentArgs({ agentsFile: 'f', name: 'x', maxBudgetUsd: 1 }).includes('--bare'));
  process.env.ANTHROPIC_API_KEY = 'test-key';
  assert.ok(buildHermeticAgentArgs({ agentsFile: 'f', name: 'x', maxBudgetUsd: 1 }).includes('--bare'));
  if (prev === undefined) delete process.env.ANTHROPIC_API_KEY; else process.env.ANTHROPIC_API_KEY = prev;
});

// Puts a stub `claude` first on PATH. Each call records its longest argv entry, its stdin
// and the --agents file it was handed, then prints a successful result whose text is the
// judge-shaped verdict JSON, so both invokeAgent and judge accept it.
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

test('invokeAgent and judge keep a definition and input past 128 KiB out of argv', async (t) => {
  const calls = stubClaude(t);
  for (const size of [MAX_ARG_STRLEN - 1, MAX_ARG_STRLEN, 120_000 + MAX_ARG_STRLEN, 4 * MAX_ARG_STRLEN]) {
    const prompt = 'p'.repeat(size);
    const input = 'i'.repeat(size);
    const agentsFlag = JSON.stringify({ big: { description: 'd', prompt } });
    const run = await invokeAgent({ agentsFlag, name: 'big', input, retries: 0 });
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
