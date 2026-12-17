// Property test for bin/lib/abandoned-jobs.jq, the filter bin/land uses to decide whether a
// failed gate is worth one re-run. Every run of up to three jobs beside the gate, each in one of
// the states a job can end in, goes through jq in one stream and is checked against the rule:
// re-run only when at least one job did not pass and every such job ended cancelled with no
// runner. The space is small enough to enumerate, so nothing is sampled.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { repoPath } = require('../lib/paths');

const FILTER = fs.readFileSync(repoPath('bin', 'lib', 'abandoned-jobs.jq'), 'utf8');
const GATE = 99;

const STATES = [
  { conclusion: 'success', runner_name: 'GitHub Actions 1' },
  { conclusion: 'failure', runner_name: 'GitHub Actions 2' },
  { conclusion: 'skipped', runner_name: '' },
  { conclusion: 'cancelled', runner_name: 'GitHub Actions 3' },
  { conclusion: 'cancelled', runner_name: '' },
  { conclusion: 'cancelled', runner_name: null },
];

function* runs(maxJobs) {
  for (let n = 0; n <= maxJobs; n += 1) {
    for (let i = 0; i < STATES.length ** n; i += 1) {
      const jobs = [];
      for (let k = 0, rest = i; k < n; k += 1, rest = Math.floor(rest / STATES.length)) {
        jobs.push({ id: k + 1, ...STATES[rest % STATES.length] });
      }
      yield jobs;
    }
  }
}

const abandonedByRule = (jobs) => {
  const notPassed = jobs.filter((j) => j.conclusion !== 'success');
  return notPassed.length > 0 && notPassed.every((j) => j.conclusion === 'cancelled' && !j.runner_name);
};

test('re-runs exactly the runs whose only non-passing jobs never reached a runner', { skip: skipUnless('jq') }, () => {
  const cases = [...runs(3)];
  const input = cases
    .map((jobs) => JSON.stringify({ jobs: [{ id: GATE, conclusion: 'failure', runner_name: 'GitHub Actions 9' }, ...jobs] }))
    .join('\n');
  const out = execFileSync('jq', ['-c', `${FILTER} abandoned(${GATE})`], { input, encoding: 'utf8' })
    .trim().split('\n');
  assert.strictEqual(out.length, cases.length);
  cases.forEach((jobs, i) => {
    assert.strictEqual(out[i], String(abandonedByRule(jobs)), JSON.stringify(jobs));
  });
});
