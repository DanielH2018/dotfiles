import { buildAgentsFlag } from './load-agent.mjs';
import { runAgent } from './claude-cli.mjs';

const JUDGE_PROMPT =
  'You are a strict evaluation judge. You are given a RUBRIC and an agent OUTPUT. ' +
  'Decide whether the OUTPUT satisfies EVERY condition in the RUBRIC. ' +
  'Pass only if all conditions hold. Respond ONLY via the structured output schema.';

export const SCHEMA = JSON.stringify({
  type: 'object',
  properties: { pass: { type: 'boolean' }, reason: { type: 'string' } },
  required: ['pass', 'reason'],
  additionalProperties: false,
});

export const JUDGE_AGENTS = buildAgentsFlag({ name: 'judge', description: 'eval judge', systemPrompt: JUDGE_PROMPT, model: 'opus' });

export function parseVerdict(text) {
  const v = JSON.parse(text);
  if (typeof v.pass !== 'boolean') throw new Error('verdict missing boolean pass');
  return { pass: v.pass, reason: String(v.reason ?? '') };
}

export async function judge({ rubric, output, retries }) {
  const { value, ...run } = await runAgent({
    agentsJson: JUDGE_AGENTS,
    name: 'judge',
    input: `RUBRIC:\n${rubric}\n\n---\nAGENT OUTPUT:\n${output}`,
    extra: ['--json-schema', SCHEMA],
    parse: parseVerdict,
    maxBudgetUsd: 0.5,
    timeoutMs: 120000,
    retries,
  });
  return { ...run, verdict: value ?? null };
}
