// costUsd is the call's `total_cost_usd`, carried on every outcome — a failed call is
// still billed. It is 0 when the field is absent (an exec or parse failure never reached
// the API). The calls export no telemetry and keep no transcript, so this field is the only
// record of what a sweep cost.
//
// priced is false when the field is absent. A call killed at its timeout, or one whose
// output did not parse, lands here with costUsd 0 but may still have billed up to its
// --max-budget-usd, so the --max-total-usd cap charges such a call that ceiling instead.
//
// model is the one that billed the most, because a call can also bill a small helper model.
export function classifyRun(j) {
  if (!j || typeof j !== 'object') {
    return { status: 'infra_error', text: null, reason: 'no result JSON', costUsd: 0, priced: false, model: null };
  }
  const priced = Number.isFinite(j.total_cost_usd);
  const costUsd = priced ? j.total_cost_usd : 0;
  const model = Object.entries(j.modelUsage ?? {})
    .sort(([, a], [, b]) => b.costUSD - a.costUSD)[0]?.[0] ?? null;
  if (j.is_error === false && j.subtype === 'success' && typeof j.result === 'string') {
    return { status: 'ok', text: j.result, reason: null, costUsd, priced, model };
  }
  const reason = j.is_error
    ? `${j.subtype ?? 'no subtype'}: ${JSON.stringify(j.result ?? j.api_error_status ?? 'no message')}`
    : `subtype: ${j.subtype ?? 'missing'}`;
  return { status: 'infra_error', text: null, reason, costUsd, priced, model };
}
