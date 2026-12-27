// Regression guard for home/dot_local/bin/executable_otelq.
// Drives the ACTUAL script. The confinement suite is the point of this file:
// otelq is meant to carry a blanket `Bash(otelq:*)` allow rule, and that rule is
// only defensible while the host stays un-settable and the method stays GET. A
// --host flag added later would turn this into the arbitrary-fetch primitive
// that `Bash(curl:*)` is ask-listed for being.
// Hermetic: no network needed except the one explicitly-skipped live test.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');
const { run } = require('./lib/run');

const OTELQ = srcPath('dot_local', 'bin', 'executable_otelq');

const python = 'python3';
let skip = false;
try {
  execFileSync(python, ['--version'], { stdio: 'ignore' });
} catch {
  skip = 'python3 unavailable';
}

const DIR = scratch(os.tmpdir(), 'otelq-');
// Loads the script as a module so the pure helpers can be exercised without a
// backend. The __main__ guard keeps exec_module from running the CLI.
const DRIVER = path.join(DIR, 'driver.py');
// otelq has no .py suffix, so importlib cannot infer a loader — name one.
fs.writeFileSync(DRIVER, `import importlib.util, json, sys
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("otelq", ${JSON.stringify(OTELQ)})
spec = importlib.util.spec_from_loader("otelq", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
verb = sys.argv[1]
if verb == "dur":
    try:
        print(m.parse_duration(sys.argv[2]))
    except m.OtelqError as e:
        print("ERR: %s" % e)
elif verb == "rows":
    print(m._rows(json.loads(sys.stdin.read())))
elif verb == "bases":
    print(json.dumps([m.LOKI, m.PROM, m.TEMPO]))
elif verb == "candidates":
    print(json.dumps([list(m.LOKI_BASES), list(m.PROM_BASES), list(m.TEMPO_BASES)]))
elif verb == "resolve":
    # Which candidates "accept" is the whole input; no socket is ever opened.
    reachable = set(json.loads(sys.argv[2]))
    m._accepts = lambda base, timeout: base in reachable
    print(json.dumps(m.resolve_bases()))
elif verb == "scope":
    # The resolved Loki base and the addresses that "accept" are the whole input.
    m.LOKI = sys.argv[2]
    reachable = set(json.loads(sys.argv[3]))
    m._accepts = lambda base, timeout: base in reachable
    print(m.loki_scope())
elif verb == "wired":
    # cmd_savings end to end, with only the network stubbed: does each Loki-backed
    # report carry the scope loki_scope() derives from what accepts a connection?
    import argparse
    m.LOKI = m.LOKI_BASES[0]
    reachable = set(json.loads(sys.argv[2]))
    m._accepts = lambda base, timeout: base in reachable
    m._savings_fetch = lambda *a, **k: ([], False)
    m._count_by = lambda *a, **k: {}
    m._bytes_by_tool = lambda *a, **k: {}
    m._count_matching = lambda *a, **k: 0
    out = {}
    for report in ("prompts", "bytes", "failures", "subst", "all"):
        ns = argparse.Namespace(report=report, since="1d", timeout=1)
        out[report] = m.cmd_savings(ns, 1700000000)["scope"]
    print(json.dumps(out))
elif verb == "savings":
    # cmd_savings with only _get stubbed. The fake Loki holds "events" per second offset
    # from the window start, includes the start bound, excludes the end bound, and returns
    # at most "limit" of them. Like Loki, it drops the fields a keep stage does not name and
    # then returns once any entries sharing a timestamp and every remaining field.
    import argparse, datetime
    a = json.loads(sys.stdin.read())
    now = 1700000000
    held = [(now - 86400 + int(at), "%s:%d" % (at, i))
            for at, n in a.get("events", {}).items() for i in range(n)]
    requests = []
    def fake(base, path, params, timeout):
        query = params["query"]
        if path.endswith("query_range"):
            limit = int(params["limit"])
            hit = [e for e in held if int(params["start"]) <= e[0] < int(params["end"])][:limit]
            requests.append(limit)
            kept = query.split("| keep ")[1].split(", ") if "| keep " in query else None
            streams = {}
            for at, name in hit:
                command = "git push" if a.get("same") else "cmd-" + name
                labels = {"tool_name": "Bash", "session_id": "s",
                          "event_sequence": name.replace(":", ""), "event_name": "tool_decision",
                          "event_timestamp": datetime.datetime.fromtimestamp(
                              at, datetime.timezone.utc).isoformat(),
                          "source": a.get("source", "user_temporary"),
                          "app_entrypoint": a.get("entrypoint", "cli"),
                          "tool_parameters": json.dumps({"full_command": command})}
                if kept:
                    labels = {k: v for k, v in labels.items() if k in kept}
                streams[(at, json.dumps(labels, sort_keys=True))] = (at, labels)
            return {"data": {"result": [
                {"stream": labels, "values": [[str(at * 10**9), "x"]]}
                for at, labels in streams.values()]}}
        for part, series in a.get("counts", {}).items():
            if part in query and query.startswith("sum by (%s)" % series["label"]):
                return {"data": {"result": [
                    {"metric": {series["label"]: k}, "value": [now, str(v)]}
                    for k, v in series["by"].items()]}}
        return {"data": {"result": []}}
    m._get = fake
    m._accepts = lambda base, timeout: False
    ns = argparse.Namespace(report=a["report"], since="1d", timeout=1)
    out = m.cmd_savings(ns, now)
    print(json.dumps({"out": out, "requests": requests, "page": m.SAVINGS_PAGE}))
elif verb == "win":
    until = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
    print(json.dumps(list(m._window(sys.argv[2], float(sys.argv[3]), until))))
elif verb == "logslimit":
    # cmd_logs --stream with only _get stubbed: Loki returns ENTRIES entries in two streams.
    import argparse, contextlib, io
    entries, limit = int(sys.argv[2]), int(sys.argv[3])
    half = entries // 2
    values = lambda n: [[str(i), "x"] for i in range(n)]
    result = {"data": {"result": [{"values": values(half)}, {"values": values(entries - half)}]}}
    m._get = lambda *a, **k: result
    ns = argparse.Namespace(stream=True, since="1h", until=None, query="q", limit=limit,
                            direction="backward", timeout=1)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        m.cmd_logs(ns, 1700000000)
    print(err.getvalue(), end="")
elif verb == "metricspan":
    # cmd_metric with only _get stubbed: Prometheus holds HELD seconds, or cannot say.
    import argparse, contextlib, io
    held, query, since = sys.argv[2], sys.argv[3], sys.argv[4]
    def fake(base, path, params, timeout):
        if params["query"] != m.SPAN_PROMQL:
            return {"data": {"result": []}}
        if held == "unreadable":
            raise m.OtelqError("no answer")
        return {"data": {"result": [{"value": [0, held]}]}}
    m._get = fake
    ns = argparse.Namespace(stream=since != "-", since=since, query=query, step="60", timeout=1)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        m.cmd_metric(ns, 1700000000)
    print(err.getvalue(), end="")
elif verb == "logsinstant":
    import argparse
    seen = {}
    m._get = lambda base, path, params, timeout: seen.update(params) or {}
    ns = argparse.Namespace(stream=False, since="1h", until=sys.argv[2] if sys.argv[2] != "-" else None,
                            query="q", timeout=1)
    m.cmd_logs(ns, 1700000000)
    print(seen["time"])
elif verb == "prog":
    print(m.program_of(sys.argv[2]))
elif verb == "prompts":
    hooks = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(m.report_prompts({"prompted": json.loads(sys.stdin.read())}, hooks, "7d", m.SCOPE_LOCAL)))
elif verb == "outcomes":
    print(json.dumps(sorted([k[1], v] for k, v in m._decision_outcomes(json.loads(sys.stdin.read())).items())))
elif verb == "srows":
    print(m._savings_rows(json.loads(sys.stdin.read())))
elif verb == "trend":
    print(json.dumps(m.report_trend(json.loads(sys.stdin.read()), "7d")))
elif verb == "subst":
    raw = json.loads(sys.stdin.read())
    print(json.dumps(m.report_subst({k: tuple(v) for k, v in raw.items()}, "7d", m.SCOPE_LOCAL)))
elif verb == "failures":
    print(json.dumps(m.report_failures(json.loads(sys.stdin.read()), "7d", m.SCOPE_LOCAL)))
elif verb == "bytesrep":
    payload = json.loads(sys.stdin.read())
    print(json.dumps(m.report_bytes(payload["totals"], payload["big"], "7d", 20000, m.SCOPE_LOCAL)))
elif verb == "reduction":
    print(json.dumps(m.report_reduction(json.loads(sys.stdin.read()), "7d")))
elif verb == "all":
    a = json.loads(sys.stdin.read())
    reduction = m.report_reduction(a["filters"], "1d")
    reduction["truncated"] = a.get("rotated", False)
    payload = m.report_all(
        1700000000, "1d", m.SCOPE_LOCAL, a["prompts_fired"], a["hooks"], a["failures"],
        a["totals"], a["big_calls"],
        m.report_subst({k: tuple(v) for k, v in a["subst"].items()}, "1d", m.SCOPE_LOCAL),
        reduction)
    # Serialized exactly as the CLI does, since the rollup matches on the text.
    print(json.dumps(payload, indent=None, ensure_ascii=False))
elif verb == "subagents":
    a = json.loads(sys.stdin.read())
    print(json.dumps(m.report_subagents(a["responses"], m.subagent_queries("7d"), a["now"], "7d")))
elif verb == "squeries":
    print(json.dumps(m.subagent_queries(sys.argv[2])))
elif verb == "rotated":
    print(json.dumps(m._rotated_into_window(sys.argv[2], float(sys.argv[3]))))
elif verb == "readrecs":
    end = float(sys.argv[5]) if len(sys.argv) > 5 else float("inf")
    print(json.dumps(m._read_jsonl(sys.argv[2], sys.argv[4], int(sys.argv[3]), end)))
elif verb == "until":
    # "savings all" ending --until ago, with only the network stubbed: every query and
    # the record stamp must see the same shifted now.
    import argparse
    m._accepts = lambda base, timeout: False
    seen = set()
    def fake(result, at):
        def call(*args, **kwargs):
            seen.add(args[at])
            return result
        return call
    m._savings_fetch = fake(([], False), 2)
    m._count_by = fake({}, 3)
    m._bytes_by_tool = fake({}, 1)
    m._count_matching = fake(0, 2)
    for report in ("prompts", "bytes", "failures", "all"):
        ns = argparse.Namespace(report=report, since="1d", until=sys.argv[2], timeout=1)
        out = m.cmd_savings_until(ns, 1700000000)
    print(json.dumps({"seen": sorted(seen), "generated_at": out["generated_at"]}))
elif verb == "hangup":
    # A listener that reads each request and closes without answering, which is what
    # Docker's port proxy does while the container behind it is down.
    import socket, threading, types
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    def serve():
        while True:
            conn, _ = srv.accept()
            conn.recv(4096)
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.getsockname()[1]
    m.LOKI = m.PROM = m.TEMPO = base
    ready = m.cmd_ready(types.SimpleNamespace(timeout=2), 0)
    try:
        m._get(base, "/loki/api/v1/labels", {}, 2)
        got = "returned"
    except m.OtelqError as e:
        got = str(e)
    print(json.dumps({"ready": ready, "get": got}))
`);

function otelq(args, input, env) {
  const r = run(python, [OTELQ, ...args], { input, env: Object.assign({}, process.env, env) });
  return { code: r.code ?? 1, out: r.stdout.trim(), err: r.stderr.trim() };
}

function drive(args, input) {
  return execFileSync(python, [DRIVER, ...args], {
    encoding: 'utf8', input, stdio: ['pipe', 'pipe', 'pipe'],
  }).trim();
}

const SRC = fs.readFileSync(OTELQ, 'utf8');

// Loopback stays the default and the first candidate tried, so an unresolved
// import behaves exactly as it did before the fallback existed.
test('defaults to loopback, on the three telemetry ports', { skip }, () => {
  const bases = JSON.parse(drive(['bases']));
  assert.deepStrictEqual(bases,
    ['http://127.0.0.1:3100', 'http://127.0.0.1:9090', 'http://127.0.0.1:3200']);
});

// The grant rests on the destination set being fixed and private. Two candidates
// per backend does not widen it; a hostname or a public address would.
test('every candidate is a fixed private literal, never a hostname', { skip }, () => {
  const groups = JSON.parse(drive(['candidates']));
  assert.strictEqual(groups.length, 3);
  for (const group of groups) {
    assert.strictEqual(group.length, 2, 'loopback plus exactly one cluster address');
    assert.match(group[0], /^http:\/\/127\.0\.0\.1:\d+$/, 'loopback must be tried first');
    assert.match(group[1], /^http:\/\/(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.)[\d.]+:\d+$/,
      'the fallback must be an RFC1918 literal');
  }
});

test('prefers loopback, and falls back per backend independently', { skip }, () => {
  const [loki, prom, tempo] = JSON.parse(drive(['candidates']));

  // Everything local: nothing changes.
  assert.deepStrictEqual(
    JSON.parse(drive(['resolve', JSON.stringify([loki[0], prom[0], tempo[0]])])),
    { LOKI: loki[0], PROM: prom[0], TEMPO: tempo[0] });

  // Nothing local — the 2026-08-23 case, all three rescheduled to the other node.
  assert.deepStrictEqual(
    JSON.parse(drive(['resolve', JSON.stringify([loki[1], prom[1], tempo[1]])])),
    { LOKI: loki[1], PROM: prom[1], TEMPO: tempo[1] });

  // Split: Loki moved, Prometheus did not. These are separate Deployments and
  // nothing schedules them together, so resolving them as a set would be wrong.
  assert.deepStrictEqual(
    JSON.parse(drive(['resolve', JSON.stringify([loki[1], prom[0], tempo[1]])])),
    { LOKI: loki[1], PROM: prom[0], TEMPO: tempo[1] });
});

// A stack that is wholly down must report "unreachable" the way it always did,
// rather than a novel error about resolution.
test('falls back to the first candidate when nothing answers', { skip }, () => {
  const [loki, prom, tempo] = JSON.parse(drive(['candidates']));
  assert.deepStrictEqual(JSON.parse(drive(['resolve', '[]'])),
    { LOKI: loki[0], PROM: prom[0], TEMPO: tempo[0] });
});

test('exposes no flag that could redirect or persist the response', { skip }, () => {
  const help = otelq(['--help']).out + otelq(['logs', '--help']).out;
  for (const flag of ['--host', '--url', '--base', '--output', '-o', '--insecure']) {
    assert.ok(!help.includes(flag), `${flag} must not exist — it would break the allow rule`);
  }
});

test('issues GET only, and never sends a request body', { skip }, () => {
  assert.ok(!/method\s*=\s*["'](?!GET)/.test(SRC), 'only GET requests may be constructed');
  assert.ok(!/urlopen\([^)]*\bdata\s*=/.test(SRC), 'urlopen must not be handed a body');
});

test('parses durations and rejects anything else', { skip }, () => {
  assert.strictEqual(drive(['dur', '19h']), '68400');
  assert.strictEqual(drive(['dur', '90s']), '90');
  assert.strictEqual(drive(['dur', '7d']), '604800');
  for (const bad of ['19', 'h', '19x', '-5h', '1h;ls', '../etc']) {
    assert.match(drive(['dur', bad]), /^ERR:/, `${bad} should be refused`);
  }
});

test('--rows renders vector results, largest first', { skip }, () => {
  const payload = JSON.stringify({
    data: {
      resultType: 'vector',
      result: [
        { metric: { event_name: 'api_request' }, value: [1, '12'] },
        { metric: { event_name: 'tool_result' }, value: [1, '340'] },
      ],
    },
  });
  const out = drive(['rows'], payload);
  assert.strictEqual(out.split('\n')[0], '340\tevent_name=tool_result');
  assert.strictEqual(out.split('\n')[1], '12\tevent_name=api_request');
});

test('--rows handles Loki streams and matrix values', { skip }, () => {
  const payload = JSON.stringify({
    data: { result: [{ stream: { level: 'err' }, values: [['1', '5'], ['2', '9']] }] },
  });
  const out = drive(['rows'], payload);
  assert.strictEqual(out, '9\tlevel=err\n5\tlevel=err');
});

test('--until moves the window back without changing its width', { skip }, () => {
  // Loki refuses limit > 5000 outright, so a window holding more entries than that has to
  // be walked in slices -- and --since alone can only ask for a window ending now, which
  // leaves the middle of a day unreachable.
  const [s0, e0] = JSON.parse(drive(['win', '1h', '10000', '-']));
  assert.deepStrictEqual([s0, e0], [10000 - 3600, 10000], 'no --until still ends at now');
  const [s1, e1] = JSON.parse(drive(['win', '1h', '10000', '2h']));
  assert.strictEqual(e1, 10000 - 7200, 'the end moves back by --until');
  assert.strictEqual(e1 - s1, e0 - s0, 'and the width is still --since');
});

test('an instant logs query is evaluated at now minus --until', { skip }, () => {
  assert.strictEqual(drive(['logsinstant', '-']), '1700000000');
  assert.strictEqual(drive(['logsinstant', '24h']), String(1700000000 - 86400));
});

// Loki stops at --limit without saying so, and a 250-entry query once read as the whole week.
test('a range query that fills --limit warns that the window may hold more', { skip }, () => {
  assert.match(drive(['logslimit', '250', '250']), /returned 250 entries, the --limit; .*narrow the query first.*--until/);
});

test('a range query below --limit prints no warning', { skip }, () => {
  assert.strictEqual(drive(['logslimit', '249', '250']), '');
});

test('a metric query that looks back past what Prometheus holds says so', { skip }, () => {
  const tenDays = String(10 * 86400);
  const warns = /holds 10\.0d and this query looks back 30\.0d/;
  assert.match(drive(['metricspan', tenDays, 'increase(x[30d])', '-']), warns);
  assert.match(drive(['metricspan', tenDays, 'x', '30d']), warns);
});

test('a metric query Prometheus covers, or cannot date, prints no warning', { skip }, () => {
  const tenDays = String(10 * 86400);
  assert.strictEqual(drive(['metricspan', tenDays, 'increase(x[1d12h])', '-']), '');
  assert.strictEqual(drive(['metricspan', 'unreadable', 'increase(x[30d])', '-']), '');
});

test('consecutive slices abut without gap or overlap', { skip }, () => {
  // The rejecting half. A slicer that overlapped would double-report, and one that gapped
  // would skip entries silently -- the under-reporting this whole arm exists to prevent.
  const [, endOfOlder] = JSON.parse(drive(['win', '1h', '10000', '2h']));
  const [startOfNewer] = JSON.parse(drive(['win', '1h', '10000', '1h']));
  assert.strictEqual(endOfOlder, startOfNewer,
    'slice N ends exactly where slice N-1 begins');
});

test('savings --until ends every query and the record stamp at one shifted time', { skip }, () => {
  const got = JSON.parse(drive(['until', '1h']));
  assert.deepStrictEqual(got, { seen: [1700000000 - 3600], generated_at: 1700000000 - 3600 });
});

test('--rows renders the labels endpoint, whose data is a bare list', { skip }, () => {
  // `labels` returns data as a list of names; every other endpoint returns an
  // object holding `result`. _rows assumed the object shape and raised
  // AttributeError, so --rows was unusable for both label forms until 2026-08-31.
  assert.strictEqual(
    drive(['rows'], JSON.stringify({ status: 'success', data: ['service_name'] })),
    'service_name',
  );
  // `labels --name <n>` returns one label's values through the same branch.
  assert.strictEqual(
    drive(['rows'], JSON.stringify({ status: 'success', data: ['claude-code', 'other'] })),
    'claude-code\nother',
  );
});

test('the list branch does not swallow the ordinary result shape', { skip }, () => {
  // The rejecting half. A branch that caught every payload would "fix" the crash
  // by rendering nothing useful anywhere else, and every test above would still
  // pass on its own inputs -- so assert the object shape is untouched.
  const payload = JSON.stringify({
    data: { resultType: 'vector', result: [{ metric: { a: '1' }, value: [1, '7'] }] },
  });
  assert.strictEqual(drive(['rows'], payload), '7\ta=1');
});

test('--rows survives a non-numeric value without throwing', { skip }, () => {
  const payload = JSON.stringify({ data: { result: [{ metric: { a: '1' }, value: [1, 'NaN'] }] } });
  assert.match(drive(['rows'], payload), /NaN\ta=1/);
});

test('--rows on an empty result set is empty, not an error', { skip }, () => {
  assert.strictEqual(drive(['rows'], JSON.stringify({ data: { result: [] } })), '');
});

test('reports a bad duration as exit 2 without a traceback', { skip }, () => {
  const r = otelq(['logs', '{a="b"}', '--stream', '--since', 'nope']);
  assert.strictEqual(r.code, 2);
  assert.match(r.err, /bad duration/);
  assert.doesNotMatch(r.err, /Traceback/);
});

test('requires a subcommand and rejects an unknown one', { skip }, () => {
  assert.notStrictEqual(otelq([]).code, 0);
  assert.notStrictEqual(otelq(['fetch', 'http://example.com']).code, 0);
});

test('accepts --rows after the subcommand, not just before it', { skip }, () => {
  // Regression: declaring the shared flags only at the top level made the
  // natural trailing form an "unrecognized arguments" error.
  for (const args of [['logs', '--help'], ['metric', '--help'], ['labels', '--help']]) {
    const r = otelq(args);
    assert.strictEqual(r.code, 0);
    assert.match(r.out, /--rows/, `${args[0]} should accept --rows in trailing position`);
    assert.match(r.out, /--indent/);
  }
});

// The only test that touches the network. Skipped unless the stack is actually
// listening, so a stopped stack is not a red suite. Probed synchronously —
// node:test collects tests before any await would resolve.
let lokiUp = false;
try {
  execFileSync(python, ['-c',
    'import socket; socket.create_connection(("127.0.0.1", 3100), 0.7).close()'],
  { stdio: 'ignore' });
  lokiUp = true;
} catch {
  lokiUp = false;
}

test('ready reports every backend against the live stack', { skip: skip || !lokiUp }, () => {
  const r = otelq(['ready']);
  assert.strictEqual(r.code, 0);
  const out = JSON.parse(r.out);
  assert.ok('loki' in out && 'prometheus' in out && 'tempo' in out);
  assert.ok(typeof out.loki.code === 'number' || out.loki.code === null);
});

test('reports an unreachable backend as a refusal, not a crash', { skip }, () => {
  // Ports are fixed, so this asserts the error path's shape via the message the
  // URLError branch produces; a live stack makes it a no-op.
  assert.match(SRC, /UNREACHABLE_HINT = \([\s\S]*?dockq ps/, 'unreachable path should hint at the stack');
  assert.match(SRC, /unreachable \(\{exc[.a-z]*\}\) \{UNREACHABLE_HINT\}/);
});

// Docker's port proxy accepts the connection while the container behind it is down, then
// closes it unanswered. urllib raises that as http.client.RemoteDisconnected, which is not
// a URLError, so it escaped both handlers as a traceback.
test('a backend that hangs up is reported as unreachable, not a traceback', { skip }, () => {
  const out = JSON.parse(drive(['hangup']));
  for (const name of ['loki', 'prometheus', 'tempo']) {
    assert.strictEqual(out.ready[name].code, null, `${name} should have no HTTP status`);
    assert.match(out.ready[name].body, /^unreachable: /, name);
  }
  assert.match(out.get, /unreachable .*dockq ps/);
  // The work Mac has no stack at all, so the hint has to name the record that exists there.
  assert.match(out.get, /work Mac has no stack: read the transcripts under ~\/\.claude\/projects/);
});

// ---------------------------------------------------------------------------
// savings — the digest built from tool-call events.
//
// The aggregation runs in Python rather than LogQL precisely so it can be tested
// without a backend, so these drive the pure functions over synthetic events.
// `program_of` carries most of the risk: rank by the wrong token and the ledger
// blames a directory change for work it did not do.

const decision = (over) => Object.assign({
  tool_name: 'Bash', source: 'user_temporary', decision: 'accept',
  tool_parameters: JSON.stringify({ bash_command: 'x', full_command: 'x' }),
}, over);

const bash = (cmd, over) => decision(Object.assign({
  tool_parameters: JSON.stringify({ bash_command: cmd.split(' ')[0], full_command: cmd }),
}, over));

test('program_of names the program that runs, not the first token', { skip }, () => {
  const cases = [
    ['grep -n foo bar.txt', 'grep'],
    ['cd /tmp && grep x y', 'grep'],
    ['cd /tmp; ls -la', 'ls'],
    ['PATH=/x:$PATH node t.js', 'node'],
    ['sudo dnf install x', 'dnf'],
    ['command -v magick', 'magick'],
    ['/home/daniel/.local/bin/otelq ready', 'otelq'],
    ['echo hi | grep h', 'echo'],
    ['timeout 30 ssh host uptime', 'timeout'],
  ];
  for (const [cmd, want] of cases) {
    assert.strictEqual(drive(['prog', cmd]), want, `program_of(${cmd})`);
  }
});

test('program_of yields "?" when nothing names a program', { skip }, () => {
  for (const cmd of ['', 'cd /tmp', 'export A=1', '   ']) {
    assert.strictEqual(drive(['prog', cmd]), '?', `program_of(${JSON.stringify(cmd)})`);
  }
});

test('prompts keeps hook decisions out of the count of prompts', { skip }, () => {
  const events = [
    bash('git push'),
    bash('git push'),
    bash('rsync -a src dst', { source: 'user_permanent' }),
  ];
  const out = JSON.parse(drive(['prompts', '{"reject": 1}'], JSON.stringify(events)));
  assert.strictEqual(out.prompts_fired, 3, 'config-approved calls are not interruptions');
  assert.deepStrictEqual(out.by_program.map((r) => [r.program, r.count]),
    [['git', 2], ['rsync', 1]], 'ranked by count, descending');
  assert.deepStrictEqual(out.hook_decisions, [{ decision: 'reject', count: 1 }]);
});

test('prompts ranks non-Bash tools under their tool name', { skip }, () => {
  const events = [
    decision({ tool_name: 'AskUserQuestion', tool_parameters: '' }),
    decision({ tool_name: 'AskUserQuestion', tool_parameters: '' }),
    bash('git push'),
  ];
  const out = JSON.parse(drive(['prompts'], JSON.stringify(events)));
  assert.deepStrictEqual(out.by_program.map((r) => r.program), ['AskUserQuestion', 'git']);
  assert.deepStrictEqual(out.by_tool.map((r) => [r.tool, r.count]),
    [['AskUserQuestion', 2], ['Bash', 1]]);
});

test('prompts survives tool_parameters that is absent or not JSON', { skip }, () => {
  const events = [
    decision({ tool_parameters: '{not json' }),
    decision({ tool_parameters: '' }),
    decision({ tool_parameters: '["a list, not an object"]' }),
  ];
  const out = JSON.parse(drive(['prompts'], JSON.stringify(events)));
  assert.strictEqual(out.prompts_fired, 3, 'a malformed payload must not drop the event');
  assert.deepStrictEqual(out.by_program.map((r) => r.program), ['?']);
});

test('a program row gives its example the command\'s own count, not the program total', { skip }, () => {
  // The row count covers every git command; the example must not read as having it all.
  const events = [bash('git checkout -B x'), bash('git push'), bash('git push')];
  const out = JSON.parse(drive(['prompts'], JSON.stringify(events)));
  const row = out.by_program[0];
  assert.deepStrictEqual([row.count, row.example, row.example_count, row.commands],
    [3, 'git push', 2, 2], 'the most frequent command is the example, with its own count');
  assert.deepStrictEqual(out.by_command.map((r) => [r.command, r.count]),
    [['git push', 2], ['git checkout -B x', 1]]);
  assert.match(drive(['srows'], JSON.stringify(out)),
    /^3\tgit\t2x, 1 of 2 commands\tgit push$/m);
  assert.match(drive(['srows'], JSON.stringify(out)), /^1\tcommand\tgit checkout -B x$/m,
    'a command that is not its program\'s example still shows its own count');
});

test('a command run bare and behind cd counts as one command', { skip }, () => {
  const events = [bash('git push'), bash('cd /w && git push'), bash('cd /w; export A=1; git push')];
  const out = JSON.parse(drive(['prompts'], JSON.stringify(events)));
  assert.deepStrictEqual(out.by_command, [{ command: 'git push', count: 3 }]);
});

test('prompts caps the example so one long command cannot flood the digest', { skip }, () => {
  const out = JSON.parse(drive(['prompts'], JSON.stringify([bash(`git ${'x'.repeat(400)}`)])));
  assert.strictEqual(out.by_program[0].example.length, 120);
});

test('savings --rows flags a truncated fetch instead of under-reporting', { skip }, () => {
  const base = JSON.parse(drive(['prompts'], JSON.stringify([bash('git push')])));
  assert.ok(!drive(['srows'], JSON.stringify(base)).includes('truncated'));
  const rendered = drive(['srows'], JSON.stringify(Object.assign({}, base, { truncated: true })));
  assert.match(rendered, /truncated: more than \d+ events in one second/,
    'a silently partial count reads as a real one — it has to say so');
});

// Both cluster nodes forward into one Loki, so a count read through the ClusterIP
// includes the other node's sessions. The label has to say so, or a reader treats a
// two-machine total as one machine's.
test('savings scope is the cluster when the Loki ClusterIP answers', { skip }, () => {
  const [[loopback, clusterIp]] = JSON.parse(drive(['candidates']));
  // The node holding the Loki pod resolves to loopback and still reads the cluster store.
  assert.strictEqual(drive(['scope', loopback, JSON.stringify([loopback, clusterIp])]),
    'cluster (daniel-box + daniel-server)');
  // The other node already resolved to the ClusterIP, so no second probe is needed.
  assert.strictEqual(drive(['scope', clusterIp, '[]']),
    'cluster (daniel-box + daniel-server)');
});

test('savings scope is this machine when only a local stack answers', { skip }, () => {
  const [[loopback]] = JSON.parse(drive(['candidates']));
  assert.strictEqual(drive(['scope', loopback, JSON.stringify([loopback])]),
    '127.0.0.1 (this machine only)');
});

test('cmd_savings labels every Loki-backed report with the derived scope', { skip }, () => {
  const [[loopback, clusterIp]] = JSON.parse(drive(['candidates']));
  const reports = ['prompts', 'bytes', 'failures', 'subst', 'all'];
  const onCluster = JSON.parse(drive(['wired', JSON.stringify([loopback, clusterIp])]));
  const local = JSON.parse(drive(['wired', JSON.stringify([loopback])]));
  for (const r of reports) {
    assert.strictEqual(onCluster[r], 'cluster (daniel-box + daniel-server)', r);
    assert.strictEqual(local[r], '127.0.0.1 (this machine only)', r);
  }
});

test('savings exposes no flag that could redirect the response', { skip }, () => {
  const help = otelq(['savings', '--help']).out;
  for (const flag of ['--host', '--url', '--base', '--output', '-o', '--insecure']) {
    assert.ok(!help.includes(flag), `${flag} must not exist — it would break the allow rule`);
  }
});

test('trend orders the rollup oldest first', { skip }, () => {
  const out = JSON.parse(drive(['trend'], JSON.stringify([
    { generated_at: 300, prompts_fired: 3 },
    { generated_at: 100, prompts_fired: 1 },
    { generated_at: 200, prompts_fired: 2 },
  ])));
  assert.deepStrictEqual(out.series.map((d) => d.prompts_fired), [1, 2, 3]);
});

// A missing day and an improved number look identical on a chart. days_found is
// what tells them apart, so it counts records rather than assuming the timer ran.
test('trend counts the days it actually found', { skip }, () => {
  const out = JSON.parse(drive(['trend'], JSON.stringify([
    { generated_at: 100 }, { generated_at: 200 },
  ])));
  assert.strictEqual(out.days_found, 2);
  assert.strictEqual(JSON.parse(drive(['trend'], '[]')).days_found, 0);
});

test('trend --rows says where to look when the rollup never ran', { skip }, () => {
  const empty = JSON.parse(drive(['trend'], '[]'));
  assert.match(drive(['srows'], JSON.stringify(empty)), /otel-savings-rollup\.timer/,
    'an empty series is far more often a stopped timer than a quiet week');
});

test('subst reports adoption and names the tool being replaced', { skip }, () => {
  const out = JSON.parse(drive(['subst'], JSON.stringify({ jsonq: [30, 10] })));
  const byName = Object.fromEntries(out.pairs.map((p) => [p.preferred, p]));
  assert.strictEqual(byName.jsonq.adoption, 0.75);
  assert.strictEqual(byName.jsonq.replaces, 'python3 -c',
    'the report must name the tool, not the regex that finds it');
  for (const p of out.pairs) {
    assert.ok(!/\\b/.test(p.replaces), 'a raw RE2 pattern must not reach the output');
  }
});

test('no calls either way is unknown, not 0% adoption', { skip }, () => {
  // A pair nobody exercised has no ratio. Reporting 0.0 would read as "the rule is being
  // ignored" when the truth is "neither tool was reached for at all".
  const out = JSON.parse(drive(['subst'], JSON.stringify({})));
  assert.strictEqual(out.pairs[0].adoption, null);
});

test('every substitution pair scores a rule that is actually written down', { skip }, () => {
  // Two pairs were retired on 2026-08-31 for scoring behaviour no rule asks for: rg/grep,
  // where no rule prefers rg at all, and gron/jq, which inverted its own rule -- CLAUDE.md
  // prescribes gron only for JSON of unknown shape, so a low ratio was compliance being
  // reported as failure. Both sat at ~0 permanently, which is how a rollup gets skipped.
  // Adding one back means quoting the rule text it scores.
  const out = JSON.parse(drive(['subst'], JSON.stringify({})));
  const names = out.pairs.map((p) => p.preferred).sort();
  assert.deepStrictEqual(names, ['jsonq'],
    'a new pair needs a written rule behind it, not just a measurable ratio');
});

test('subst calls itself adoption and warns that the pairs overlap', { skip }, () => {
  const out = JSON.parse(drive(['subst'], JSON.stringify({ jsonq: [1, 1] })));
  assert.match(out.measures, /not a savings claim/);
  assert.match(out.note, /counts for both/,
    'a command running both tools is counted twice — read as a partition it misleads');
});

test('failures ranks the programs that keep costing a turn', { skip }, () => {
  const out = JSON.parse(drive(['failures'], JSON.stringify([
    bash('git push'), bash('git status'), bash('ls /nope'),
  ])));
  assert.strictEqual(out.failures, 3);
  assert.deepStrictEqual(out.by_program.map((r) => [r.program, r.count]),
    [['git', 2], ['ls', 1]]);
  assert.ok(out.by_program[0].example.startsWith('git '));
});

test('failures calls itself an upper bound, not a count of wasted turns', { skip }, () => {
  // It counts success=false, which for Bash is a non-zero exit -- and a grep that
  // matches nothing exits 1 having worked. Nothing in the telemetry separates the
  // two: there is no exit code, no output, and error_type appears on ordinary
  // accepted commands either way. So the headline must not claim more than it knows.
  const out = JSON.parse(drive(['failures'], JSON.stringify([bash('grep nope file')])));
  assert.match(out.measures, /UPPER BOUND/,
    'the headline must not present non-zero exits as wasted turns');
  assert.match(out.note, /not always a failure/);
});

test('the caveat and the error split reach --rows, not just the JSON', { skip }, () => {
  // A reader who stops at the headline is the one who needs the caveat, so it has
  // to sit with the number rather than only in the payload.
  const payload = JSON.parse(drive(['failures'], JSON.stringify([
    bash('grep nope file'), bash('ls /nope'),
  ])));
  const rows = drive(['srows'], JSON.stringify(payload));
  assert.match(rows.split('\n')[0], /non-zero exits over/,
    'the headline names the measure, not "failed calls"');
  assert.match(rows, /not always a failure/, 'the caveat rides with the number');
  assert.match(rows, /error_type=/, 'and the composition is visible');
});

test('bytes totals every tool and orders by volume', { skip }, () => {
  const out = JSON.parse(drive(['bytesrep'], JSON.stringify({
    totals: { Bash: 100, Read: 900, Edit: 5 }, big: [bash('cat huge.log')],
  })));
  assert.strictEqual(out.bytes_total, 1005);
  assert.deepStrictEqual(out.bytes_by_tool.map((r) => r.tool), ['Read', 'Bash', 'Edit']);
  assert.strictEqual(out.big_calls, 1);
  assert.strictEqual(out.big_calls_by_program[0].program, 'cat');
});

test('bytes reports an empty stack as zero rather than crashing', { skip }, () => {
  const out = JSON.parse(drive(['bytesrep'], JSON.stringify({ totals: {}, big: [] })));
  assert.strictEqual(out.bytes_total, 0);
  assert.deepStrictEqual(out.bytes_by_tool, []);
});

// --since reaches LogQL as a range literal rather than a urlencoded parameter —
// the one place in this tool where caller text lands inside a query. It is
// validated before interpolation, and this is what proves the validation runs.
test('a window that is not a duration never reaches the query', { skip }, () => {
  for (const bad of ['7d] | drop __error__ [1h', '1h;ls', '../etc', '5', 'd']) {
    for (const report of ['bytes', 'subagents']) {
      const r = otelq(['savings', report, '--since', bad]);
      assert.strictEqual(r.code, 2, `savings ${report} --since ${bad} must be refused`);
      assert.match(r.err, /bad duration/);
      assert.ok(!r.err.includes('Traceback'), 'a refusal, not a crash');
    }
  }
});

// ---------------------------------------------------------------------------
// savings subagents — the rows tests/fixtures/subagent-cost.json snapshots.

const vector = (label, rows, at = 1790197590) => ({
  data: { result: Object.entries(rows).map(([k, v]) => ({ metric: label ? { [label]: k } : {}, value: [at, v] })) },
});

test('subagents keys rows by label and keeps the strings Loki returned', { skip }, () => {
  const responses = {
    cost_usd_by_query_source: vector('query_source', { sdk: '1.5', agent_summary: '0.10000000000000001' }),
    requests_by_query_source: vector('query_source', { agent_summary: '12' }),
    subagent_completed_by_is_async: vector('is_async', { true: '3' }),
    agent_summary_input_tokens: vector(null, { all: '100' }),
    agent_summary_cache_read_tokens: vector(null, { all: '9000' }),
    agent_summary_output_tokens: vector(null, { all: '7' }),
  };
  const out = JSON.parse(drive(['subagents'], JSON.stringify({ responses, now: 1 })));
  assert.deepStrictEqual(Object.keys(out.cost_usd_by_query_source), ['agent_summary', 'sdk']);
  assert.strictEqual(out.cost_usd_by_query_source.agent_summary, '0.10000000000000001');
  assert.deepStrictEqual(out.subagent_completed_by_is_async, { true: '3' });
  assert.deepStrictEqual(out.agent_summary_tokens, { input: '100', cache_read: '9000', output: '7' });
  // The window end is Loki's evaluation time, and the date is taken in UTC as jq's was.
  assert.strictEqual(out.window_end_epoch, 1790197590);
  assert.strictEqual(out.measured, '2026-09-23');
});

test('subagents reports an empty window as nulls, not a crash', { skip }, () => {
  const out = JSON.parse(drive(['subagents'], JSON.stringify({ responses: {}, now: 1790197590 })));
  assert.deepStrictEqual(out.cost_usd_by_query_source, {});
  assert.deepStrictEqual(out.agent_summary_tokens, { input: null, cache_read: null, output: null });
  assert.strictEqual(out.window_end_epoch, 1790197590);
  const rendered = drive(['srows'], JSON.stringify(out));
  assert.match(rendered, /subagent cost rows over 7d/, '--rows needs its own branch');
});

// ---------------------------------------------------------------------------
// savings reduction — the half that reads jsonq's counter file rather than Loki.

const rec = (over) => Object.assign({ t: 2000, tool: 'jsonq', in: 1000, out: 10 }, over);

test('reduction counts stdin calls but keeps them out of the ratio', { skip }, () => {
  const out = JSON.parse(drive(['reduction'], JSON.stringify([
    rec({ in: 1000, out: 10 }),
    rec({ in: null }), // stdin: size unknowable
  ])));
  assert.strictEqual(out.calls, 2);
  assert.strictEqual(out.calls_measured, 1);
  assert.strictEqual(out.calls_from_stdin, 1);
  assert.strictEqual(out.reduction_ratio, 100,
    'folding an unmeasurable call in at zero would drag every ratio toward 1');
});

test('reduction survives a call that printed nothing', { skip }, () => {
  const out = JSON.parse(drive(['reduction'], JSON.stringify([rec({ in: 500, out: 0 })])));
  assert.strictEqual(out.median_call_ratio, 500, 'no division by zero');
});

// ---------------------------------------------------------------------------
// A raw pull is what fills Loki's memory, so no request may ask for more than a page,
// and a smaller request must not turn a total into an undercount.
const savings = (input) => JSON.parse(drive(['savings'], JSON.stringify(input)));

test('a ranking over more than a page reads every event once, a page at a time', { skip }, () => {
  // 1400 events: a burst across two adjacent seconds, and the rest spread out.
  const events = { 100: 450, 101: 450, 40000: 300, 86399: 200 };
  const { out, requests, page } = savings({ report: 'failures', events });
  assert.strictEqual(out.failures, 1400);
  assert.strictEqual(out.by_program.length, 1400, 'no event read twice or skipped');
  assert.strictEqual(out.truncated, false);
  assert.ok(page <= 500 && requests.every((limit) => limit === page), `limits ${requests}`);
});

test('identical parallel calls are each counted', { skip }, () => {
  const { out } = savings({ report: 'failures', events: { 100: 3 }, same: true });
  assert.strictEqual(out.failures, 3);
});

test('a second holding more than a page is reported as truncated', { skip }, () => {
  const { out } = savings({ report: 'failures', events: { 100: 600 } });
  assert.strictEqual(out.truncated, true);
});

const COUNTS = {
  'source=~"user_.*"': { label: 'tool_name', by: { Bash: 7000 } },
  'source="hook"': { label: 'decision', by: { reject: 3, accept: 26000 } },
  'success="false"': { label: 'tool_name', by: { Bash: 6000, Read: 1 } },
  'tool_result_size_bytes >': { label: 'tool_name', by: { Read: 5500 } },
};

test('savings all reads no events and reports totals past any page', { skip }, () => {
  const { out, requests } = savings({ report: 'all', counts: COUNTS });
  assert.deepStrictEqual(requests, []);
  assert.deepStrictEqual(
    [out.prompts_fired, out.failures, out.big_calls, out.hook_decisions, out.truncated],
    [7000, 6001, 5500, { accept: 26000, reject: 3 }, false]);
});

test('savings prompts takes its hook decisions from a count, not from events', { skip }, () => {
  const { out } = savings({ report: 'prompts', events: { 5: 1, 500: 1 }, counts: COUNTS });
  assert.strictEqual(out.prompts_fired, 2);
  assert.deepStrictEqual(out.hook_decisions,
    [{ decision: 'accept', count: 26000 }, { decision: 'reject', count: 3 }]);
});

test('savings prompts leaves a settings rule in an SDK session out of the prompts', { skip }, () => {
  const { out } = savings({
    report: 'prompts', events: { 5: 1, 500: 1 }, source: 'user_permanent', entrypoint: 'claude-desktop',
  });
  assert.strictEqual(out.prompts_fired, 0);
  assert.deepStrictEqual(out.other_decisions, [{ outcome: 'unresolved', tool: 'Bash', count: 2 }]);
  assert.match(drive(['srows'], JSON.stringify(out)), /^2\tunresolved:Bash\t\(rule or unrecorded dialog\)$/m);
});

// Each event is [seconds, sequence, fields]; a dialog is a PermissionRequest hook run.
const outcomes = (events) => Object.fromEntries(JSON.parse(drive(['outcomes'],
  JSON.stringify(events.map(([at, seq, over]) => Object.assign({
    event_name: 'tool_decision', session_id: 's', event_sequence: String(seq),
    event_timestamp: new Date(1700000000000 + at * 1000).toISOString(),
    source: 'user_temporary', app_entrypoint: 'claude-desktop',
  }, over))))));
const DIALOG = { event_name: 'hook_execution_start', source: undefined };

test('a dialog is a prompt only when the answer took a person\'s time', { skip }, () => {
  assert.deepStrictEqual(outcomes([
    [0, 1, DIALOG], [0.999, 2], [100, 3, DIALOG], [101, 4],
  ]), { 2: 'machine', 4: 'prompted' });
});

test('a dialog pairs only with the next decision of its own session', { skip }, () => {
  assert.deepStrictEqual(outcomes([
    [0, 1, DIALOG], [10, 2, { session_id: 'other' }], [20, 3, { source: 'config' }], [30, 4],
  ]), { 2: 'unresolved', 4: 'unresolved' });
});

test('a decision with no dialog is a reused grant, a cli prompt, or unresolved', { skip }, () => {
  assert.deepStrictEqual(outcomes([
    [0, 1, { source: 'config' }], [3, 2], [6.001, 3],
    [7, 4, { source: 'user_permanent' }], [20, 5, { app_entrypoint: 'cli' }],
  ]), { 2: 'remembered', 3: 'unresolved', 4: 'unresolved', 5: 'prompted' });
});

// ---------------------------------------------------------------------------
// savings all — the one shape the rollup writes down and keeps.

const ROLLUP = srcPath('dot_local', 'bin',
  'executable_otel-savings-rollup');

const allInput = (over) => Object.assign({
  prompts_fired: 1,
  hooks: { reject: 2 },
  totals: { Bash: 100 },
  big_calls: 0,
  failures: 1,
  subst: { jsonq: [1, 1] },
  filters: [{ t: 2000, tool: 'jsonq', in: 1000, out: 10 }],
}, over);

test('the rollup guard accepts what savings all actually emits', { skip }, () => {
  // The guard is a literal prefix match, so it depends on `report` being the
  // first key and on json.dumps' default separators. Nothing else connects the
  // two files: reorder the dict and the rollup rejects every day in silence,
  // which then reads as a disabled timer.
  const line = drive(['all'], JSON.stringify(allInput()));
  const guard = fs.readFileSync(ROLLUP, 'utf8').match(/^\s*'(\{"report".*?)'\*\)/m);
  assert.ok(guard, 'the rollup must still gate on a literal prefix');
  assert.ok(line.startsWith(guard[1]),
    `guard ${JSON.stringify(guard[1])} rejects ${JSON.stringify(line.slice(0, 40))}`);
});

test('savings all carries a rotated counter file into the record it keeps', { skip }, () => {
  const clean = JSON.parse(drive(['all'], JSON.stringify(allInput())));
  assert.strictEqual(clean.truncated, false);
  const out = JSON.parse(drive(['all'], JSON.stringify(allInput({ rotated: true }))));
  assert.strictEqual(out.truncated, true,
    'a rotated counter file must not be written down as a whole count');
});

test('reduction flags a rotation that took part of the window with it', { skip }, () => {
  // jsonq keeps one generation at .1 and the reader opens only the live file,
  // so without this the missing half reads as a whole count.
  const live = path.join(DIR, 'filters.jsonl');
  fs.writeFileSync(live, '');
  assert.strictEqual(drive(['rotated', live, '1000']), 'false', 'no .1 yet');

  fs.writeFileSync(live + '.1', '');
  fs.utimesSync(live + '.1', 500, 500);
  assert.strictEqual(drive(['rotated', live, '1000']), 'false',
    'a rotation older than the window costs it nothing');

  fs.utimesSync(live + '.1', 2000, 2000);
  assert.strictEqual(drive(['rotated', live, '1000']), 'true');
});

test('reduction reports nulls rather than zero when there is nothing to measure', { skip }, () => {
  const out = JSON.parse(drive(['reduction'], JSON.stringify([])));
  assert.strictEqual(out.reduction_ratio, null);
  assert.strictEqual(out.median_call_ratio, null);
  assert.strictEqual(out.calls, 0);
});

test('reduction labels itself a ratio, not a savings claim', { skip }, () => {
  const out = JSON.parse(drive(['reduction'], JSON.stringify([rec({})])));
  assert.match(out.measures, /not a savings claim/,
    'the counterfactual is unobservable — the wording is the guard against implying it');
});

test('the counter file reader skips junk lines and honours the cutoff', { skip }, () => {
  const f = path.join(DIR, 'filters.jsonl');
  fs.writeFileSync(f, [
    JSON.stringify(rec({ t: 100 })),      // too old
    JSON.stringify(rec({ t: 3000 })),
    '{"partial": ',                        // a half-written append
    '',
    '"not an object"',
    JSON.stringify(rec({ t: 4000 })),
  ].join('\n'));
  const got = JSON.parse(drive(['readrecs', f, '1000', 't']));
  assert.deepStrictEqual(got.map((r) => r.t), [3000, 4000]);
  const bounded = JSON.parse(drive(['readrecs', f, '1000', 't', '3500']));
  assert.deepStrictEqual(bounded.map((r) => r.t), [3000], 'nothing after the window ends');
});

test('a missing counter file reads as empty, not as an error', { skip }, () => {
  assert.deepStrictEqual(JSON.parse(drive(['readrecs', path.join(DIR, 'nope'), '0', 't'])), []);
});

// jsonq writes this file and otelq reads it, with no shared constant between
// them. Drifting the two paths apart yields a reduction report that is
// permanently empty while each side looks correct on its own, so the only
// assertion worth making runs both tools against one XDG_DATA_HOME.
test('otelq reads the counter file jsonq actually writes', { skip }, () => {
  const home = scratch(os.tmpdir(), 'otelq-xdg-');
  const doc = path.join(home, 'doc.json');
  fs.writeFileSync(doc, JSON.stringify({ a: [1, 2, 3] }));
  const JSONQ = srcPath('dot_local', 'bin', 'executable_jsonq');

  execFileSync(python, [JSONQ, 'len(d["a"])', doc], {
    encoding: 'utf8', env: Object.assign({}, process.env, { XDG_DATA_HOME: home }),
  });

  const out = JSON.parse(otelq(['savings', 'reduction'], undefined,
    { XDG_DATA_HOME: home }).out);
  assert.strictEqual(out.calls, 1, 'otelq must find the record jsonq just wrote');
  assert.strictEqual(out.calls_measured, 1);
  assert.strictEqual(out.bytes_in, fs.statSync(doc).size);
  assert.ok(out.reduction_ratio > 1, 'a filtered query reads more than it prints');
});

// otelq hardcodes its backend ports and claude-otel/docker-compose.yml publishes them, with
// no shared source between them. Rather than template one from the other, pin them together:
// a port changed on either side fails here instead of surfacing as a stack that reports
// unreachable. Tempo is in this list because `ready` probes it while nothing queries it —
// that asymmetry is exactly the kind that rots unwatched.
test('every otelq backend port is published by the compose stack', () => {
  const compose = fs.readFileSync(
    srcPath('claude-otel', 'docker-compose.yml'), 'utf8');
  // Read the loopback candidate of each backend. It stays first in the tuple
  // because that is the one the PC's compose stack publishes; the second is the
  // cluster address, which no compose file knows about.
  const consts = Object.fromEntries(
    [...SRC.matchAll(/^(LOKI|PROM|TEMPO)_BASES = \("http:\/\/127\.0\.0\.1:(\d+)"/gm)]
      .map((m) => [m[1], m[2]]));
  assert.deepStrictEqual(Object.keys(consts).sort(), ['LOKI', 'PROM', 'TEMPO'],
    'otelq should define exactly the three backend constants this test knows about');
  for (const [name, port] of Object.entries(consts)) {
    assert.ok(compose.includes(`"127.0.0.1:${port}:${port}"`),
      `${name} uses port ${port}, which docker-compose.yml does not publish on 127.0.0.1`);
  }
});

// C10: otel-sweep's comment claims its cluster IPs "match otelq's own list", but
// nothing checked that -- the two are hardcoded independently, three IPs apiece, with
// no shared constant between them. otel-sweep's own probe is piped to a remote
// `python3 -` and cannot import otelq as a module, so this pins them by parsing both
// sources' literals rather than merging the two clients.
test("otel-sweep's cluster IPs match otelq's own list", () => {
  const sweepSrc = fs.readFileSync(
    srcPath('dot_local', 'bin', 'executable_otel-sweep'), 'utf8');

  const otelqIps = Object.fromEntries(
    [...SRC.matchAll(
      /^(LOKI|PROM|TEMPO)_BASES = \("http:\/\/127\.0\.0\.1:\d+", "http:\/\/(\d+\.\d+\.\d+\.\d+):\d+"\)/gm,
    )].map((m) => [{ LOKI: 'loki', PROM: 'prometheus', TEMPO: 'tempo' }[m[1]], m[2]]),
  );
  assert.deepStrictEqual(Object.keys(otelqIps).sort(), ['loki', 'prometheus', 'tempo'],
    'otelq should define exactly the three cluster IPs this test knows about');

  const sweepIps = Object.fromEntries(
    [...sweepSrc.matchAll(/^\s*"(loki|prometheus|tempo)":\s*"(\d+\.\d+\.\d+\.\d+)"/gm)]
      .map((m) => [m[1], m[2]]));
  assert.deepStrictEqual(Object.keys(sweepIps).sort(), ['loki', 'prometheus', 'tempo'],
    'otel-sweep should define exactly the three cluster IPs this test knows about');

  assert.deepStrictEqual(sweepIps, otelqIps,
    'otel-sweep\'s CLUSTER_IP table has drifted from otelq\'s own PROM/LOKI/TEMPO_BASES');
});

