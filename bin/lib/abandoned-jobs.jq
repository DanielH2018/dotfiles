# Input: one run attempt's jobs, as GET repos/{owner}/{repo}/actions/runs/R/attempts/N/jobs
# returns them. abandoned($gate) is true when the gate job $gate failed only because every
# other job that did not succeed was cancelled before any runner picked it up: GitHub gives
# up on a job queued too long for a runner, and that is no verdict on the commit.
# The caller appends the call, e.g. `abandoned(143819861222)`.
def abandoned($gate):
  [.jobs[] | select(.id != $gate and .conclusion != "success")]
  | length > 0 and all(.conclusion == "cancelled" and (.runner_name // "") == "");
