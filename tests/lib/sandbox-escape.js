// A test may not write outside its own scratch directory. This finds the ones that do.
//
// Three incidents, one shape, each found only by accident:
//
//   1. A harness exported BIN_DIR/VER_DIR/APP_DIR at a temp dir; the module it sourced
//      overwrote them with plain assignments, so the fixtures landed in the real
//      ~/.local/bin and replaced the live `yazi` and `ya` with 27-byte stubs. Nothing
//      failed — the harness reported success.
//   2. apt_repo_add wrote /etc/apt/... inline, so the apt half of the repo helpers could
//      only be tested by stubbing sudo and asserting on a command string.
//   3. a test of the deployed-tests check planted a probe file inside this checkout's own
//      `home/` to prove its guard worked. Two dozen other files render
//      `--source <this tree>` and node --test runs files in parallel, so a walk could
//      readdir the intruder and lstat it after the `finally` had removed it. The failure
//      landed on whichever unrelated test happened to be rendering, which is why it read
//      as random and got misdiagnosed as chezmoi state contention.
//
// (1) and (2) are fixed at the module and guarded by tests/install/linux-install-lib.test.js.
// This covers the part that was still open: the suite itself.
//
// Why static rather than snapshotting the tree before and after a run: the probe in (3)
// was written and removed inside a `finally`. A snapshot sees nothing — the damage was
// the window, not the residue. Only reading the code catches a write that cleans up
// after itself.
//
// findEscapes is pure over text and never touches the filesystem. That is load-bearing
// rather than fastidious: the obvious way to prove a guard like this works is to plant a
// file in the tree it protects, which is exactly bug (3). A pure checker makes that trap
// unreachable — tests/sandbox/sandbox-escape.test.js proves it fires using a synthetic string.
//
// Known gap, deliberately not closed: this reads node-side `fs` calls. A subprocess that
// writes into the checkout is invisible here. No instance of that exists, and building
// for it now would be speculative.
//
// Known false positive, currently hypothetical: taint spreads by name, so a scratch path
// derived from a root — `path.join(os.tmpdir(), path.basename(__dirname))` — reads as an
// escape even though it lands in /tmp. Nothing in the scanned set does this. If one turns
// up, bind the temp path without mentioning the root rather than loosening the rule.

// The fs mutators the suite uses, plus their obvious neighbours, and which argument names
// the path being written. Read-side arguments are excluded on purpose: `fs.cpSync(SOURCE,
// copy)` copies the source tree OUT to a scratch dir, which is the recommended fix for
// this whole class rather than an instance of it. `openSync` is absent because its mode
// argument decides whether it writes, and 'r' is the default — flagging it would fail
// every read.
const WRITE_ARGS = {
  writeFileSync: [0],
  appendFileSync: [0],
  mkdirSync: [0],
  mkdtempSync: [0],
  rmSync: [0],
  rmdirSync: [0],
  unlinkSync: [0],
  truncateSync: [0],
  chmodSync: [0],
  chownSync: [0],
  utimesSync: [0],
  createWriteStream: [0],
  cpSync: [1],
  copyFileSync: [1],
  linkSync: [1],
  symlinkSync: [1],
  renameSync: [0, 1], // unlinks the old name and creates the new one
};

const acorn = require('acorn');
const walk = require('acorn-walk');
const eslintScope = require('eslint-scope');

const isName = (node, name) => node.type === 'Identifier' && node.name === name;
const isMember = (node, object, property) => node.type === 'MemberExpression'
  && !node.computed && isName(node.property, property)
  && (typeof object === 'string' ? isName(node.object, object) : object(node.object));
// The `fs` identifier of `fs.x` or of an `fs` handed in on an object, `deps.fs.x`; else null.
const fsName = (node) => {
  if (isName(node, 'fs')) return node;
  return isMember(node, () => true, 'fs') ? node.property : null;
};
const calleeName = (node) => {
  if (node.type !== 'CallExpression') return null;
  const { callee } = node;
  if (callee.type === 'Identifier') return callee.name;
  return callee.type === 'MemberExpression' && !callee.computed ? callee.property.name : null;
};

// The two roots that outlive a test run: the checkout the suite reads its own inputs
// from, and the operator's real home. Everything else a test can reach is either a temp
// dir it made or a path it was handed. `matches` is tested against every node of an
// expression, so a root nested anywhere inside it counts.
const ROOTS = [
  {
    // tests/lib/paths.js's srcPath() and repoPath() are the checkout by another name, so a
    // call to either seeds the taint the way __dirname does.
    what: 'the repo checkout',
    matches: (node) => isName(node, '__dirname')
      || (node.type === 'CallExpression' && isMember(node.callee, 'process', 'cwd'))
      || ['srcPath', 'repoPath'].includes(calleeName(node)),
    fix: 'copy what you need into a temp dir and point the tool at the copy'
      + ' — tests/chezmoi/no-deployed-tests.test.js is the worked example',
  },
  {
    what: 'the real home',
    matches: (node) => (node.type === 'CallExpression' && isMember(node.callee, 'os', 'homedir'))
      || isMember(node, (o) => isMember(o, 'process', 'env'), 'HOME'),
    fix: 'build a throwaway HOME with fs.mkdtempSync and pass it in the child env',
  },
];

// Script mode with every module-only form allowed, so one parse reads both the CommonJS
// suite and the .mjs evals. A parse error throws: a file the census cannot read must fail
// the gate, never pass as clean.
function parse(text) {
  try {
    return acorn.parse(text, {
      ecmaVersion: 'latest',
      sourceType: 'script',
      allowHashBang: true,
      allowReturnOutsideFunction: true,
      allowImportExportEverywhere: true,
      allowAwaitOutsideFunction: true,
      locations: true,
      ranges: true, // eslint-scope reads node.range
    });
  } catch (e) {
    throw new Error(`could not parse the file: ${e.message}`);
  }
}

// What an expression holds: the first root found inside it, and every variable it reads.
// Walked once per expression; the fixpoint below only joins these summaries.
function summarise(expr, refs) {
  const nodes = [];
  walk.full(expr, (node) => nodes.push(node));
  const root = ROOTS.find((r) => nodes.some(r.matches)) ?? null;
  const reads = nodes
    .filter((node) => node.type === 'Identifier' && refs.has(node))
    .sort((a, b) => a.start - b.start)
    .map((node) => refs.get(node).resolved)
    .filter(Boolean);
  return { root, reads };
}

// The root an expression resolves to: one it names directly, else the first variable it
// reads that already holds one.
const rootOf = ({ root, reads }, tainted) => root
  ?? reads.map((v) => tainted.get(v)).find(Boolean)
  ?? null;

// Each variable that holds a root, found to a fixpoint so `REPO` -> `SOURCE` -> `LIB` all
// carry the taint. A variable takes every value written to it: its initializer, a
// parameter or destructuring default, a later assignment. A for-in/of binding is the one
// exception: it holds an element of the iterable, and `fs.readdirSync(SOURCE)` yields bare
// names that a test joins onto its own scratch dir.
function taintedVariables(ast, scopes) {
  const loopSources = new Set();
  walk.simple(ast, {
    ForInStatement: (node) => loopSources.add(node.right),
    ForOfStatement: (node) => loopSources.add(node.right),
  });
  const refs = new Map(scopes.flatMap((s) => s.references).map((r) => [r.identifier, r]));
  const writes = scopes.flatMap((s) => s.references)
    .filter((r) => r.resolved && r.writeExpr && !loopSources.has(r.writeExpr))
    .map((r) => ({ variable: r.resolved, value: summarise(r.writeExpr, refs) }));

  const tainted = new Map();
  let changed = true;
  while (changed) {
    changed = false;
    for (const { variable, value } of writes) {
      if (tainted.has(variable)) continue;
      const root = rootOf(value, tainted);
      if (root) { tainted.set(variable, root); changed = true; }
    }
  }
  return { tainted, refs };
}

/**
 * Find writes aimed outside a test's scratch directory.
 *
 * Parses the text and resolves each name through its real scope, so a parameter, a
 * catch binding or an inner declaration shadows an outer name bound to a root.
 *
 * @param {string} text  JavaScript source, CommonJS or ES module
 * @returns {Array<{line: number, api: string, arg: string, root: {what: string, fix: string}}>}
 * @throws {Error} when the text does not parse; the message starts `could not parse`
 */
function findEscapes(text) {
  const ast = parse(text);
  const { scopes } = eslintScope.analyze(ast, { ecmaVersion: 2022, sourceType: 'module' });
  const { tainted, refs } = taintedVariables(ast, scopes);

  const writes = [];
  walk.simple(ast, {
    CallExpression(node) {
      const { callee } = node;
      if (callee.type !== 'MemberExpression' || callee.computed) return;
      const fsNode = fsName(callee.object);
      const api = callee.property.name;
      if (fsNode && WRITE_ARGS[api]) writes.push({ fsNode, api, args: node.arguments });
    },
  });
  // walk.simple visits a call after the calls nested in its arguments; report in source order.
  writes.sort((a, b) => a.fsNode.start - b.fsNode.start);

  return writes.flatMap(({ fsNode, api, args }) => WRITE_ARGS[api].flatMap((p) => {
    const arg = args[p];
    const root = arg && rootOf(summarise(arg, refs), tainted);
    return root
      ? [{ line: fsNode.loc.start.line, api, arg: text.slice(arg.start, arg.end), root }]
      : [];
  }));
}

module.exports = { findEscapes, WRITE_ARGS, ROOTS };
