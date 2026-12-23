'use strict';
// mac-job — read ci.yml's macOS job out of one run attempt, through `gh api`.
//
// `macJob(run, attempt)` returns the job as the jobs API gives it. It throws unless GitHub
// answers with exactly one macOS job, so a caller cannot mistake an unreadable answer for a
// job that never ran.
//
// `neverRan(job)` is true for a job that was cancelled before any runner took it. That is what
// GitHub leaves when it finds no Mac, and also what a newer push or a person leaves when they
// cancel a queued job. `needs.<job>.result` tells those apart: it reads `abandoned` only when
// GitHub gave up on finding a runner.
const { execFileSync } = require('node:child_process');

const gh = (...args) => execFileSync('gh', ['api', ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] });

function macJob(run, attempt) {
  const { jobs } = JSON.parse(gh(`repos/{owner}/{repo}/actions/runs/${run}/attempts/${attempt}/jobs?per_page=100`));
  const macs = jobs.filter((job) => job.labels.some((label) => label.startsWith('macos-')));
  if (macs.length !== 1) throw new Error(`run ${run} attempt ${attempt} has ${macs.length} macOS jobs, expected 1`);
  return macs[0];
}

const neverRan = (job) =>
  job.status === 'completed' && job.conclusion === 'cancelled' && job.runner_id === 0 && job.steps.length === 0;

module.exports = { gh, macJob, neverRan };
