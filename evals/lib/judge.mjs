import { buildAgentsFlag } from './load-agent.mjs';
import { classifyRun } from './classify.mjs';
import { runClaudeJson, sleep, buildHermeticAgentArgs, withAgentsFile } from './claude-cli.mjs';

const JUDGE_PROMPT =
  'You are a strict evaluation judge. You are given a RUBRIC and an agent OUTPUT. ' +
  'Decide whether the OUTPUT satisfies EVERY condition in the RUBRIC. ' +
  'Pass only if all conditions hold. Respond ONLY via the structured output schema.';

const SCHEMA = JSON.stringify({
  type: 'object',
  properties: { pass: { type: 'boolean' }, reason: { type: 'string' } },
  required: ['pass', 'reason'],
  additionalProperties: false,
});

export const JUDGE_AGENTS = buildAgentsFlag({ name: 'judge', description: 'eval judge', systemPrompt: JUDGE_PROMPT, model: 'opus' });

export function buildJudgeArgs({ agentsFile, maxBudgetUsd }) {
  return buildHermeticAgentArgs({ agentsFile, name: 'judge', maxBudgetUsd, extra: ['--json-schema', SCHEMA] });
}

export function parseVerdict(text) {
  const v = JSON.parse(text);
  if (typeof v.pass !== 'boolean') throw new Error('verdict missing boolean pass');
  return { pass: v.pass, reason: String(v.reason ?? '') };
}

export function judge({ rubric, output, maxBudgetUsd = 0.5, timeoutMs = 120000, retries = 2 }) {
  const input = `RUBRIC:\n${rubric}\n\n---\nAGENT OUTPUT:\n${output}`;
  return withAgentsFile(JUDGE_AGENTS, async (agentsFile) => {
    const args = buildJudgeArgs({ agentsFile, maxBudgetUsd });
    // costUsd and capUsd sum every attempt, like invokeAgent: a retried call is billed for each try.
    let last = { status: 'infra_error', verdict: null, reason: 'not run', costUsd: 0, capUsd: 0 };
    let costUsd = 0;
    let capUsd = 0;
    for (let attempt = 0; attempt <= retries; attempt++) {
      const raw = await runClaudeJson(args, { input, timeoutMs });
      const c = classifyRun(raw);
      costUsd += c.costUsd;
      capUsd += c.priced ? c.costUsd : maxBudgetUsd;
      if (c.status === 'ok') {
        try { return { status: 'ok', verdict: parseVerdict(c.text), reason: null, costUsd, capUsd }; }
        catch (e) { last = { status: 'infra_error', verdict: null, reason: `verdict parse failed: ${e.message}`, costUsd, capUsd }; }
      } else {
        last = { status: 'infra_error', verdict: null, reason: c.reason, costUsd, capUsd };
      }
      if (attempt < retries) await sleep(1000 * (attempt + 1));
    }
    return last;
  });
}
