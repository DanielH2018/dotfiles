import { execFile } from 'node:child_process';
import { existsSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { classifyRun } from './classify.mjs';

// The one place that runs `claude`. runAgent() gives each call a clean room: an empty
// folder, a bare environment, no tools, no settings, no MCP servers and no transcript.
// The evals README, "Isolation", says what each part keeps out.

// What a call needs to find the CLI and its login. Everything else a session exports
// (CLAUDE_*, ANTHROPIC_*) would change how the nested `claude` behaves.
const ENV_KEPT = ['HOME', 'PATH', 'USER', 'LANG'];
const cleanEnv = () => Object.fromEntries(ENV_KEPT.filter(k => process.env[k]).map(k => [k, process.env[k]]));

// Claude Code reads instructions from its working folder and every parent of it, so a temp
// folder below $HOME would hand each agent the user's own ~/.claude/CLAUDE.md.
const INSTRUCTIONS = ['CLAUDE.md', 'CLAUDE.local.md', '.claude/CLAUDE.md', '.claude/rules'];

// The first instruction file a call started under `dir` would load, or null when there is none.
export function ambientInstructions(dir = tmpdir()) {
  for (let d = dir; ; d = dirname(d)) {
    const found = INSTRUCTIONS.map(f => join(d, f)).find(existsSync);
    if (found) return found;
    if (d === dirname(d)) return null;
  }
}

// The prompt travels on stdin and the agent definitions in a file because Linux caps one argv
// entry at 128 KiB (MAX_ARG_STRLEN), and spawn fails with E2BIG past it.
export function buildAgentArgs({ agentsFile, name, maxBudgetUsd, extra = [] }) {
  return [
    '-p',
    '--agents', agentsFile,
    '--agent', name,
    '--output-format', 'json',
    ...extra,
    '--tools', '',
    '--max-budget-usd', String(maxBudgetUsd),
    '--setting-sources', 'project',
    '--strict-mcp-config',
    '--no-session-persistence',
  ];
}

// Resolves to the CLI's result JSON, or to an error object of the same shape.
function spawnClaude(args, { input, cwd, timeoutMs }) {
  return new Promise((resolve) => {
    const child = execFile('claude', args,
      { cwd, env: cleanEnv(), timeout: timeoutMs, maxBuffer: 32 * 1024 * 1024, encoding: 'utf8' },
      (err, stdout) => {
        if (err && !stdout) {
          resolve({ is_error: true, subtype: err.killed ? 'timeout' : 'exec_error', result: String(err.message || err) });
          return;
        }
        try { resolve(JSON.parse(stdout)); }
        catch { resolve({ is_error: true, subtype: 'parse_error', result: (stdout || '').slice(0, 500) }); }
      });
    // A child that exits before reading stdin raises EPIPE here; the exit callback reports it.
    child.stdin.on('error', () => {});
    child.stdin.end(input);
  });
}

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// Runs agent `name` from the `--agents` JSON on `input`, retrying an infrastructure error.
// Resolves to classifyRun()'s fields. `parse` turns the reply text into `value`; a throw from
// it counts as an infrastructure error.
//
// costUsd sums every attempt, because a retried call is billed for each try. capUsd is the same
// sum with an unpriced attempt counted at its --max-budget-usd ceiling (see classifyRun).
export async function runAgent({
  agentsJson, name, input, extra, parse,
  maxBudgetUsd = 0.75, timeoutMs = 180000, retries = 2,
}) {
  const cwd = mkdtempSync(join(tmpdir(), 'evals-'));
  const agentsFile = join(cwd, 'agents.json');
  writeFileSync(agentsFile, agentsJson);
  const args = buildAgentArgs({ agentsFile, name, maxBudgetUsd, extra });
  let costUsd = 0;
  let capUsd = 0;
  try {
    for (let attempt = 0; ; attempt++) {
      const c = classifyRun(await spawnClaude(args, { input, cwd, timeoutMs }));
      costUsd += c.costUsd;
      capUsd += c.priced ? c.costUsd : maxBudgetUsd;
      if (c.status === 'ok' && parse) {
        try { c.value = parse(c.text); }
        catch (e) { c.status = 'infra_error'; c.reason = `unreadable reply: ${e.message}`; }
      }
      if (c.status === 'ok' || attempt >= retries) return { ...c, costUsd, capUsd };
      await sleep(1000 * (attempt + 1));
    }
  } finally { rmSync(cwd, { recursive: true, force: true }); }
}
