#!/usr/bin/env node
import { writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { parseArgs, effectiveK } from './lib/args.mjs';
import { loadAgentFlagOrError, loadSkillFlagOrError } from './lib/load-agent.mjs';
import { loadRulesFlagOrError } from './lib/load-rules.mjs';
import { loadCases, envCaseDirs } from './lib/load-cases.mjs';
import { ambientInstructions, runAgent } from './lib/claude-cli.mjs';
import { checkAssertions } from './lib/assertions.mjs';
import { judge } from './lib/judge.mjs';
import { gradeFromParts } from './lib/grade.mjs';
import { aggregateCase, overallExitCode, formatReport, sweepCostUsd } from './lib/report.mjs';
import { createSpendCap } from './lib/spend-cap.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = join(HERE, '..');
const CASES_DIR = join(HERE, 'cases');
const CONCURRENCY = 3;
// Exit code for a sweep that --max-total-usd stopped before it ran every requested run.
// 1 is a FAIL/INCONCLUSIVE case and 2 is a usage error.
const EXIT_SPEND_CAP = 3;

async function gradeRun(caseDef, agentsFlagCache) {
  if (!agentsFlagCache[caseDef.agent]) {
    const r = caseDef.rules
      ? loadRulesFlagOrError(caseDef.rules, REPO_ROOT)
      : caseDef.skill
        ? loadSkillFlagOrError(caseDef.skill, REPO_ROOT)
        : loadAgentFlagOrError(caseDef.agent, REPO_ROOT);
    if (r.error) return gradeFromParts({ invocation: { status: 'infra_error', reason: r.error } });
    agentsFlagCache[caseDef.agent] = r.flag;
  }
  const invocation = await runAgent({ agentsJson: agentsFlagCache[caseDef.agent], name: caseDef.agent, input: caseDef.input });
  // Each run's costUsd covers the agent under test plus the judge, when one ran. capUsd is
  // what the --max-total-usd cap charges, which counts an unpriced call at its ceiling.
  const priced = (grade, judgeResult = { costUsd: 0, capUsd: 0 }) =>
    ({ ...grade, model: invocation.model, costUsd: invocation.costUsd + judgeResult.costUsd, capUsd: invocation.capUsd + judgeResult.capUsd });
  if (invocation.status !== 'ok') return priced(gradeFromParts({ invocation }));
  const assertion = checkAssertions(invocation.text, caseDef.assert);
  if (!assertion.pass) return priced(gradeFromParts({ invocation, assertion }));
  // A case with no `rubric` is fully regex-gradable (see grade.mjs's needsJudge) — skip
  // the live judge call entirely rather than spend an API call re-deciding what the
  // assertion already decided.
  if (!caseDef.rubric) return priced(gradeFromParts({ invocation, assertion, needsJudge: false }));
  const judgeResult = await judge({ rubric: caseDef.rubric, output: invocation.text });
  return priced(gradeFromParts({ invocation, assertion, judgeResult }), judgeResult);
}

async function pool(items, n, fn) {
  const out = []; let i = 0;
  const workers = Array.from({ length: n }, async () => {
    while (i < items.length) { const idx = i++; out[idx] = await fn(items[idx], idx); }
  });
  await Promise.all(workers);
  return out;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  let cases;
  try { cases = loadCases(opts, [CASES_DIR, ...envCaseDirs()]); }
  catch (e) { console.error(e.message); process.exit(2); }
  if (!cases.length) { console.error('no cases matched'); process.exit(2); }
  if (opts.maxTotalUsd !== undefined && !(opts.maxTotalUsd > 0)) {
    console.error('--max-total-usd needs a positive dollar amount'); process.exit(2);
  }
  const ambient = ambientInstructions();
  if (ambient) {
    console.error(`every agent would load ${ambient}; set TMPDIR to a folder outside it`); process.exit(2);
  }
  const cap = createSpendCap(opts.maxTotalUsd);
  // A capped sweep runs one call at a time. In parallel, every run already in flight when
  // the total crosses the cap would also finish and bill, so the overshoot would grow with
  // CONCURRENCY instead of stopping at one run.
  const concurrency = cap.limited ? 1 : CONCURRENCY;
  const agentsFlagCache = {};
  const reports = [];
  let started = 0;
  for (const c of cases) {
    if (!cap.allows()) break;
    started++;
    const k = effectiveK(c, opts);
    const runs = (await pool(Array.from({ length: k }), concurrency, async () => {
      if (!cap.allows()) return null;
      const run = await gradeRun(c, agentsFlagCache);
      cap.add(run.capUsd);
      return run;
    })).filter(Boolean);
    const report = aggregateCase({ ...c, k }, runs);
    // A case the cap cut short reports the runs it did make, against the k it asked for.
    if (runs.length < k) report.truncated = true;
    report._runs = runs;
    reports.push(report);
    console.log(`${report.status.padEnd(12)} ${c.id}  (${report.passes}/${report.healthy} pass, $${report.costUsd.toFixed(4)})`);
    for (const r of runs) {
      if (r.status === 'infra_error') console.log(`    infra: ${r.reason}`);
      else if (r.pass === false) console.log(`    fail:  ${r.failures ? r.failures.join('; ') : r.judgeReason}`);
    }
  }
  console.log('\n' + formatReport(reports));
  console.log(`\nsweep cost: $${sweepCostUsd(reports).toFixed(4)} (sum of each case's costUsd in --json)`);
  const models = new Set(reports.flatMap(r => r._runs.map(run => run.model)).filter(Boolean));
  console.log(`models under test: ${[...models].join(', ') || 'none answered'}`);
  if (opts.json) writeFileSync(opts.json, JSON.stringify(reports, null, 2));
  if (cap.stopped) {
    console.log(`stopped: spent $${cap.spent.toFixed(4)}, reaching the --max-total-usd cap of $${opts.maxTotalUsd}; ` +
      `${cases.length - started} case(s) not started`);
    process.exit(EXIT_SPEND_CAP);
  }
  process.exit(overallExitCode(reports));
}

main();
