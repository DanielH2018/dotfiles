import { classifyRun } from './classify.mjs';
import { runClaudeJson, sleep, buildHermeticAgentArgs, withAgentsFile } from './claude-cli.mjs';

export function invokeAgent({ agentsFlag, name, input, maxBudgetUsd = 0.75, timeoutMs = 180000, retries = 2 }) {
  return withAgentsFile(agentsFlag, async (agentsFile) => {
    const args = buildHermeticAgentArgs({ agentsFile, name, maxBudgetUsd });
    // costUsd sums every attempt: a retried call is billed for each try. capUsd is the same
    // sum with an unpriced attempt counted at its --max-budget-usd ceiling (see classifyRun).
    let last;
    let costUsd = 0;
    let capUsd = 0;
    for (let attempt = 0; attempt <= retries; attempt++) {
      const raw = await runClaudeJson(args, { input, timeoutMs });
      const c = classifyRun(raw);
      costUsd += c.costUsd;
      capUsd += c.priced ? c.costUsd : maxBudgetUsd;
      last = { ...c, raw, costUsd, capUsd };
      if (c.status === 'ok') return last;
      if (attempt < retries) await sleep(1000 * (attempt + 1));
    }
    return last;
  });
}
