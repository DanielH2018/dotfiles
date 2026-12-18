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
//   3. tests/managed-test-drift.test.js planted a probe file inside this checkout's own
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

// The two roots that outlive a test run: the checkout the suite reads its own inputs
// from, and the operator's real home. Everything else a test can reach is either a temp
// dir it made or a path it was handed.
const ROOTS = [
  {
    // tests/lib/paths.js's srcPath() and repoPath() are the checkout by another name, so a
    // call to either seeds the taint the way __dirname does. Matched by token because string
    // literals are blanked before scanning, so the require() specifier is not visible here.
    what: 'the repo checkout',
    re: /\b__dirname\b|\bprocess\.cwd\(\)|\b(?:srcPath|repoPath)\s*\(/,
    fix: 'copy what you need into a temp dir and point the tool at the copy'
      + ' — tests/managed-test-drift.test.js is the worked example',
  },
  {
    what: 'the real home',
    re: /\bos\.homedir\(\)|\bprocess\.env\.HOME\b/,
    fix: 'build a throwaway HOME with fs.mkdtempSync and pass it in the child env',
  },
];

// Keywords a regex literal can directly follow. After one of these a slash cannot be
// division, because there is no value on its left to divide.
const REGEX_AFTER = new Set([
  'return', 'typeof', 'case', 'in', 'of', 'do', 'else', 'yield',
  'await', 'void', 'delete', 'instanceof', 'new', 'throw',
]);

// The identifier immediately before index `i`, skipping whitespace. '' when the preceding
// character is punctuation.
function trailingWord(src, i) {
  let j = i - 1;
  while (j >= 0 && /\s/.test(src[j])) j -= 1;
  let end = j;
  while (j >= 0 && /[A-Za-z_$]/.test(src[j])) j -= 1;
  return src.slice(j + 1, end + 1);
}

// Blanks the *contents* of comments, strings and regex literals, preserving length so
// offsets and line numbers still line up.
//
// Two things depend on this. A `//` inside a string is not a comment, so recognising
// comments at all requires tracking strings. And it is what lets the guard's own test
// file hold fixtures of the bug shape: a fixture is a string literal, so it is blanked
// before scanning, while the same text passed to findEscapes as `text` is top-level code
// and is scanned normally.
//
// Substitutions are stepped back into code, so `fs.writeFileSync(`${SOURCE}/x`, '')` is
// still caught. Regex literals are detected by the usual previous-significant-character
// heuristic — without it a regex like /doesn't/ opens a string that never closes and
// silently blanks the rest of the file. Anything that defeats the heuristic ends the scan
// outside code, which throws rather than quietly reporting a clean file.
function blankLiterals(src) {
  const out = Array.from(src);
  const wipe = (i) => { if (out[i] !== undefined && out[i] !== '\n') out[i] = ' '; };
  const frames = []; // brace depth of each template literal we are nested inside
  let mode = 'code';
  let brace = 0;
  let prev = ''; // last significant character of code, for the regex heuristic

  for (let i = 0; i < src.length; i++) {
    const c = src[i];
    const n = src[i + 1];

    if (mode === 'line') { if (c === '\n') mode = 'code'; else wipe(i); continue; }
    if (mode === 'block') {
      wipe(i);
      if (c === '*' && n === '/') { wipe(i + 1); i += 1; mode = 'code'; }
      continue;
    }
    if (mode === "'" || mode === '"') {
      if (c === '\\') { wipe(i); wipe(i + 1); i += 1; continue; }
      if (c === mode) { mode = 'code'; prev = c; continue; }
      wipe(i);
      continue;
    }
    if (mode === 'regex' || mode === 'class') {
      if (c === '\\') { wipe(i); wipe(i + 1); i += 1; continue; }
      if (mode === 'regex' && c === '[') { mode = 'class'; wipe(i); continue; }
      if (mode === 'class' && c === ']') { mode = 'regex'; wipe(i); continue; }
      if (mode === 'regex' && c === '/') { mode = 'code'; prev = c; continue; }
      wipe(i);
      continue;
    }
    if (mode === '`') {
      if (c === '\\') { wipe(i); wipe(i + 1); i += 1; continue; }
      if (c === '`') { mode = 'code'; prev = c; continue; }
      if (c === '$' && n === '{') { frames.push(brace); brace = 0; mode = 'code'; i += 1; continue; }
      wipe(i);
      continue;
    }

    // code
    if (c === '/' && n === '/') { mode = 'line'; wipe(i); continue; }
    if (c === '/' && n === '*') { mode = 'block'; wipe(i); continue; }
    if (c === '/') {
      // A slash starts a regex only where a value may begin; after an identifier, a
      // closing bracket or a literal it is division. The keyword check is not decoration:
      // `return /chezmoi.../s.test(src)` in tests/chezmoi/chezmoi-umask-wrapper.test.js ends in a
      // letter, so the punctuation test alone reads it as division and scans the pattern
      // as code — one apostrophe in such a regex blanks the rest of the file.
      if (prev === '' || '(,=:[!&|?{};+-*%~^<>'.includes(prev)
          || REGEX_AFTER.has(trailingWord(src, i))) {
        mode = 'regex';
        wipe(i);
        continue;
      }
      prev = c;
      continue;
    }
    if (c === "'" || c === '"' || c === '`') { mode = c; continue; }
    if (c === '{') brace += 1;
    else if (c === '}') {
      if (brace === 0 && frames.length) { brace = frames.pop(); mode = '`'; continue; }
      brace -= 1;
    }
    if (!/\s/.test(c)) prev = c;
  }

  if (mode !== 'code') {
    throw new Error(`could not lex the file: ran off the end inside ${mode}`);
  }
  return out.join('');
}

// Splits a call's argument list at top level, starting from the index of its `(`. The
// destination is positional and is routinely a nested call, so `path.join(SOURCE, 'x')`
// has to come back as one argument rather than two. Each argument keeps its offset so the
// names in it resolve in the scope where the call sits.
function splitArgs(code, open) {
  const args = [];
  let depth = 0;
  let start = open + 1;
  for (let i = open + 1; i < code.length; i += 1) {
    const c = code[i];
    if (c === '(' || c === '[' || c === '{') depth += 1;
    else if (c === ']' || c === '}') depth -= 1;
    else if (c === ')') {
      if (depth === 0) { args.push({ text: code.slice(start, i), at: start }); return args; }
      depth -= 1;
    } else if (c === ',' && depth === 0) {
      args.push({ text: code.slice(start, i), at: start });
      start = i + 1;
    }
  }
  return args; // unbalanced: the caller treats a missing argument as nothing to check
}

// Matching brackets: each `{` to its `}`, and each `)` to its `(`.
function brackets(code) {
  const braceEnd = new Map();
  const parenStart = new Map();
  const braces = [];
  const parens = [];
  for (let i = 0; i < code.length; i += 1) {
    const c = code[i];
    if (c === '{') braces.push(i);
    else if (c === '}' && braces.length) braceEnd.set(braces.pop(), i);
    else if (c === '(') parens.push(i);
    else if (c === ')' && parens.length) parenStart.set(i, parens.pop());
  }
  return { braceEnd, parenStart };
}

const skipSpace = (code, i) => {
  while (i < code.length && /\s/.test(code[i])) i += 1;
  return i;
};

// An operator that ends a line or starts the next one joins the two lines into one
// expression. `/` is absent because a blanked regex literal keeps its closing slash.
const ENDS_IN_OPERATOR = /(?:[?:.&|*%<>=^!~]|(?<![+-])[+-])$/;
const STARTS_WITH_OPERATOR = /^(?:[?:.&|*%<>=^]|[+-](?![+-])|!=)/;

function continuesPast(code, newline) {
  let last = newline - 1;
  while (last >= 0 && /\s/.test(code[last])) last -= 1;
  const next = skipSpace(code, newline);
  return ENDS_IN_OPERATOR.test(code.slice(Math.max(0, last - 1), last + 1))
    || STARTS_WITH_OPERATOR.test(code.slice(next, next + 2));
}

// Where an expression that starts at `i` ends: the first unmatched closing bracket, or `,`
// `;` or a newline outside brackets and template literals that no operator carries over.
// Ending too early loses a parameter's binding for the lines after the cut, so a newline
// inside a wrapped ternary, an `&&` chain or a multi-line template must not end it. The
// template text is blanked, so only its backticks and `${` remain to track.
function expressionEnd(code, i) {
  const open = [];
  for (; i < code.length; i += 1) {
    const c = code[i];
    if (open.at(-1) === '`') {
      if (c === '`') open.pop();
      else if (c === '$' && code[i + 1] === '{') { open.push('{'); i += 1; }
    } else if ('([{`'.includes(c)) open.push(c);
    else if (')]}'.includes(c)) { if (open.length === 0) return i; open.pop(); }
    else if (open.length > 0) continue;
    else if (c === ',' || c === ';') return i;
    else if (c === '\n' && !continuesPast(code, i)) return i;
  }
  return i;
}

// What a `(...)` followed by a `{` opens, from the code before the `(`: a parameter list
// (function, method or catch clause), a loop head, or neither — a condition, a call or
// a class heritage, none of which binds a name.
const NOT_METHOD = new Set(['if', 'while', 'switch', 'with', 'for', 'catch']);
function headBefore(code, open) {
  const prefix = code.slice(Math.max(0, open - 200), open);
  if (/\bfor\s*(?:await\s*)?$/.test(prefix)) return 'loop';
  if (/\bcatch\s*$/.test(prefix)) return 'params';
  if (/\bfunction\s*\*?\s*(?:[A-Za-z_$][\w$]*\s*)?$/.test(prefix)) return 'params';
  const method = /[{,;}]\s*(?:(?:static|async|get|set)\s+)*\*?\s*([A-Za-z_$][\w$]*)\s*$/
    .exec(prefix);
  return method && !NOT_METHOD.has(method[1]) ? 'params' : null;
}

// The names a parameter binds, and its default value if it has one. A destructuring key
// (`{ key: name }`) is a property and a nested default (`{ d = x }`) a value; neither binds.
function paramBindings({ text, at }) {
  let depth = 0;
  let eq = -1;
  let skipFrom = -1;
  let pattern = '';
  for (let i = 0; i < text.length; i += 1) {
    const c = text[i];
    if ('([{'.includes(c)) depth += 1;
    else if (')]}'.includes(c)) depth -= 1;
    if (skipFrom >= 0 && (depth < skipFrom || (c === ',' && depth === skipFrom))) skipFrom = -1;
    if (skipFrom < 0 && c === '=' && text[i + 1] !== '>') {
      if (depth === 0) { eq = i; break; }
      skipFrom = depth;
    }
    pattern += skipFrom < 0 ? c : ' ';
  }
  const names = [...pattern.matchAll(/[A-Za-z_$][\w$]*(?![\w$])(?!\s*:)/g)].map((m) => m[0]);
  const fallback = eq < 0 ? null : { expr: text.slice(eq + 1), at: at + eq + 1 };
  return names.map((name) => ({ name, fallback }));
}

// Every scope as an offset range, keyed by the offset that opens it: each `{...}` block,
// and the body of each arrow that has no block. Every declaration is treated as
// block-scoped, `var` included.
function scopes(code) {
  const { braceEnd, parenStart } = brackets(code);
  const ranges = [...braceEnd].map(([open, close]) => ({ id: open, from: open + 1, to: close }));
  const params = [];
  const body = (i) => {
    const j = skipSpace(code, i);
    if (code[j] !== '{') ranges.push({ id: j, from: j, to: expressionEnd(code, j) });
    return j;
  };

  for (const [close, open] of parenStart) {
    const after = skipSpace(code, close + 1);
    const head = code[after] === '{' ? headBefore(code, open) : null;
    if (code.startsWith('=>', after)) {
      params.push({ scope: body(after + 2), heads: splitArgs(code, open) });
    } else if (head === 'loop') {
      const m = /^(\s*(?:const|let|var)\s+)([A-Za-z_$][\w$]*)\s+(?:of|in)\b/
        .exec(code.slice(open + 1, close));
      if (m) params.push({ scope: after, heads: [{ text: m[2], at: open + 1 + m[1].length }] });
    } else if (head === 'params') {
      params.push({ scope: after, heads: splitArgs(code, open) });
    }
  }
  for (const m of code.matchAll(/([A-Za-z_$][\w$]*)\s*=>/g)) {
    params.push({ scope: body(m.index + m[0].length), heads: [{ text: m[1], at: m.index }] });
  }

  const inner = new Int32Array(code.length).fill(-1);
  const parent = new Map();
  ranges.sort((a, b) => a.from - b.from || b.to - a.to);
  for (const r of ranges) {
    parent.set(r.id, r.from < code.length ? inner[r.from] : -1);
    inner.fill(r.id, r.from, r.to);
  }
  return { inner, parent, params };
}

// Resolves names the way the language does: the binding in the innermost enclosing scope
// wins, so a `dir` bound to the checkout in one test cannot taint a sibling function's own
// `dir`, and a parameter named `dir` shadows an outer one.
function scopedNames(code) {
  const { inner, parent, params } = scopes(code);
  const declared = new Set();
  const decls = [];
  for (const m of code.matchAll(/\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*/g)) {
    const key = `${inner[m.index]}:${m[1]}`;
    const at = m.index + m[0].length;
    declared.add(key);
    decls.push({ key, expr: code.slice(at, expressionEnd(code, at)), at });
  }
  for (const p of params) {
    for (const { name, fallback } of p.heads.flatMap(paramBindings)) {
      const key = `${p.scope}:${name}`;
      declared.add(key);
      if (fallback) decls.push({ key, ...fallback });
    }
  }
  const resolve = (name, at) => {
    for (let s = inner[at]; ; s = parent.get(s)) {
      if (declared.has(`${s}:${name}`)) return `${s}:${name}`;
      if (s === -1) return null;
    }
  };
  return { decls, resolve };
}

// Which root, if any, the expression at offset `at` resolves to — directly, or through a
// name in scope there that is already known to hold one.
function rootOf(expr, at, bound, resolve) {
  for (const root of ROOTS) if (root.re.test(expr)) return root;
  for (const id of expr.matchAll(/[A-Za-z_$][\w$]*/g)) {
    const key = resolve(id[0], at + id.index);
    if (key && bound.has(key)) return bound.get(key);
  }
  return null;
}

// Bindings that hold one of the roots, to a fixpoint so `REPO` -> `SOURCE` -> `LIB` all
// carry the taint.
function boundNames(code) {
  const { decls, resolve } = scopedNames(code);
  const bound = new Map();
  let changed = true;
  while (changed) {
    changed = false;
    for (const { key, expr, at } of decls) {
      if (bound.has(key)) continue;
      const root = rootOf(expr, at, bound, resolve);
      if (root) { bound.set(key, root); changed = true; }
    }
  }
  return { bound, resolve };
}

/**
 * Find writes aimed outside a test's scratch directory.
 *
 * @param {string} text  JavaScript source
 * @returns {Array<{line: number, api: string, arg: string, root: {what: string, fix: string}}>}
 */
function findEscapes(text) {
  const code = blankLiterals(text);
  const { bound, resolve } = boundNames(code);
  const found = [];
  const call = /\bfs\.([A-Za-z]+)\s*\(/g;

  let m = call.exec(code);
  while (m) {
    const positions = WRITE_ARGS[m[1]];
    if (positions) {
      const args = splitArgs(code, m.index + m[0].length - 1);
      for (const p of positions) {
        const arg = args[p];
        const root = arg === undefined ? null : rootOf(arg.text, arg.at, bound, resolve);
        if (root) {
          found.push({
            line: code.slice(0, m.index).split('\n').length,
            api: m[1],
            arg: arg.text.trim(),
            root,
          });
        }
      }
    }
    m = call.exec(code);
  }
  return found;
}

module.exports = { findEscapes, blankLiterals, WRITE_ARGS, ROOTS };
