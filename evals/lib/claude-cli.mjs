import { execFile } from 'node:child_process';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// Shared plumbing for shelling out to the `claude` CLI. Previously the execFile
// wrapper, the arg skeleton, and sleep() were copy-pasted across invoke-agent.mjs,
// judge.mjs, and run-live.mjs — and had drifted (two copies mislabelled every exec
// failure as a 'timeout'). This is the single source of truth.

// Run `claude` with argv, write `input` to its stdin, and resolve to the parsed JSON
// result, or a claude-shaped error object ({is_error, subtype, result}) that
// classifyRun() understands. The prompt travels on stdin because Linux caps a single
// argv entry at 128 KiB (MAX_ARG_STRLEN), and spawn fails with E2BIG past it.
export function runClaudeJson(args, { input = '', cwd, timeoutMs, maxBuffer = 32 * 1024 * 1024 } = {}) {
  return new Promise((resolve) => {
    const child = execFile('claude', args, { cwd, timeout: timeoutMs, maxBuffer, encoding: 'utf8' },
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

export const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// Write the `--agents` JSON to a temp file, call fn(path), and remove the file after.
// `claude --print --agents <path>` reads the definitions from the file, which keeps a
// primed agent's definition out of argv.
export async function withAgentsFile(agentsJson, fn) {
  const dir = mkdtempSync(join(tmpdir(), 'evals-agents-'));
  const path = join(dir, 'agents.json');
  writeFileSync(path, agentsJson);
  try { return await fn(path); }
  finally { rmSync(dir, { recursive: true, force: true }); }
}

// Build the hermetic `claude -p` flag skeleton shared by the agent-under-test and the
// judge. The prompt goes on stdin (runClaudeJson's `input`), not in argv. `extra` is
// spliced in after --output-format (the judge passes --json-schema). --tools "" is the
// side-effect guard; --bare is added only with an API key present.
export function buildHermeticAgentArgs({ agentsFile, name, maxBudgetUsd, extra = [] }) {
  const args = [
    '-p',
    '--agents', agentsFile,
    '--agent', name,
    '--output-format', 'json',
    ...extra,
    '--tools', '',
    '--max-budget-usd', String(maxBudgetUsd),
    '--setting-sources', 'project',
    '--strict-mcp-config',
  ];
  if (process.env.ANTHROPIC_API_KEY) args.push('--bare');
  return args;
}
