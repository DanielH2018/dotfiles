// Holds the suite to the rule the rest of the suite already follows: a test writes into a
// temp dir it made, and nowhere else. See tests/lib/sandbox-escape.js for the three
// incidents this generalises from.
//
// Every fixture below is a string literal, which is how this file can state the bug shape
// without tripping its own guard — findEscapes parses its input, so to the scan of this file
// a fixture is string data, while to the call that receives it the fixture is source. Nothing here
// touches the filesystem except reading the files under test.
//
// There is deliberately no allowlist, unlike tests/managed-test-drift.test.js. That one
// guards a judgement call — thirty-eight test files legitimately deploy — whereas there is
// no correct way to write into the checkout or the real home from a test. If a case ever
// turns up that genuinely needs it, the fix is a temp copy, which is what the failure
// message says.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const { findEscapes } = require('../lib/sandbox-escape');

const REPO = path.join(__dirname, '..', '..');

// The suite is not only tests/. .githooks/pre-push step 5 runs `node --test` from the repo
// root, and the evals libraries are exercised by tests here while living elsewhere.
// Scanning tests/ alone would report "clean" for files nobody walked, which is the same
// silent hole the lex-failure path below refuses to leave.
// tests/ is walked recursively because the suite is filed into subdirectories
// (hooks/, sandbox/, settings/, ...). A flat readdir here covered only the files
// still loose at tests/ root, so filing one into a subdirectory silently dropped it
// from this scan — the same blind spot the lex-failure path below refuses to leave.
const SCANNED = [
  ['tests', /\.test\.m?js$/, 'recurse'],
  ['tests/lib', /\.js$/],
  ['evals', /\.mjs$/],
  ['evals/lib', /\.mjs$/],
  ['bin', /\.js$/],
];

const walk = (abs, pattern) => fs.readdirSync(abs, { withFileTypes: true }).flatMap((e) => {
  const p = path.join(abs, e.name);
  if (e.isDirectory()) return e.name === '__pycache__' ? [] : walk(p, pattern);
  return pattern.test(e.name) ? [p] : [];
});

const sources = () => SCANNED.flatMap(([dir, pattern, recurse]) => {
  const abs = path.join(REPO, dir);
  if (recurse) return walk(abs, pattern);
  return fs.readdirSync(abs).filter((f) => pattern.test(f)).map((f) => path.join(abs, f));
});

// The gate's report for one file. A file the parser cannot read is an offender, never
// skipped: skipping it would be a silent hole in the guard that looks exactly like a pass.
function offendersIn(rel, text) {
  let escapes;
  try {
    escapes = findEscapes(text);
  } catch (e) {
    return [`  ${rel}: ${e.message}`];
  }
  return escapes.map((e) => `  ${rel}:${e.line}  fs.${e.api} writes into ${e.root.what}\n`
    + `      target: ${e.arg}\n`
    + `      fix:    ${e.root.fix}`);
}

test('no test writes outside its own scratch directory', () => {
  const files = sources();
  assert.ok(files.length > 50, `sanity: expected to find the suite, got ${files.length} files`);

  const offenders = files.flatMap((file) =>
    offendersIn(path.relative(REPO, file), fs.readFileSync(file, 'utf8')));

  assert.deepStrictEqual(offenders, [],
    'these writes land in live state that outlives the run:\n' + offenders.join('\n'));
});

test('catches a write into the checkout, through a chain of bound names', () => {
  const bad = [
    "const REPO = path.join(__dirname, '..', '..');",
    "const SOURCE = path.join(REPO, 'home');",
    "fs.writeFileSync(path.join(SOURCE, 'probe.sh'), '#!/bin/sh\\n');",
  ].join('\n');

  const [found, ...rest] = findEscapes(bad);
  assert.deepStrictEqual(rest, [], 'expected exactly one escape');
  assert.strictEqual(found.line, 3);
  assert.strictEqual(found.api, 'writeFileSync');
  assert.strictEqual(found.root.what, 'the repo checkout');
});

test('catches a write into the real home', () => {
  const bad = [
    "const marker = path.join(os.homedir(), '.claude', 'marker');",
    "fs.writeFileSync(marker, '');",
  ].join('\n');

  const found = findEscapes(bad);
  assert.strictEqual(found.length, 1, `expected one escape, got ${JSON.stringify(found)}`);
  assert.strictEqual(found[0].root.what, 'the real home');
});

test('catches a destination built by template substitution', () => {
  // Substitutions are stepped back into code rather than blanked with the surrounding
  // string, so this shape cannot hide inside a template literal.
  const bad = "const SOURCE = path.join(__dirname, '..', '..', 'home');\n"
    + 'fs.mkdirSync(`${SOURCE}/scratch`);';

  const found = findEscapes(bad);
  assert.strictEqual(found.length, 1, `expected one escape, got ${JSON.stringify(found)}`);
  assert.strictEqual(found[0].api, 'mkdirSync');
});

test('leaves the read side of a copy alone', () => {
  // The recommended fix for every case above is to copy the tree out and work on the copy.
  // A guard that flagged the fix would just push people back to writing in place.
  const good = [
    "const SOURCE = path.join(__dirname, '..', '..', 'home');",
    // Split so bin/sweep-test-tmp's grep does not read this snippet as a declared prefix.
    "const copy = path.join(fs.mkdtempSync(path.join(os.tmpdir(), " + "'x-')), 'home');",
    'fs.cpSync(SOURCE, copy, { recursive: true });',
    "fs.writeFileSync(path.join(copy, 'probe.sh'), '');",
  ].join('\n');

  assert.deepStrictEqual(findEscapes(good), []);
});

test('ignores the shape in comments and strings', () => {
  const inert = [
    "const SOURCE = path.join(__dirname, '..', '..', 'home');",
    "// never do this: fs.writeFileSync(path.join(SOURCE, 'x'), '')",
    "/* fs.rmSync(SOURCE, { recursive: true }) */",
    "const doc = \"fs.mkdirSync(SOURCE)\";",
    'const snippet = `fs.appendFileSync(SOURCE, "x")`;',
  ].join('\n');

  assert.deepStrictEqual(findEscapes(inert), []);
});

test('a regex containing a quote does not blank the rest of the file', () => {
  // Without the regex heuristic this apostrophe opens a string literal that never closes,
  // so everything after it is blanked and the guard reports a clean file. The suite is
  // full of regexes; this is the failure that would have made the guard quietly useless.
  const bad = [
    "const SOURCE = path.join(__dirname, '..', '..', 'home');",
    "assert.match(out, /doesn't converge/);",
    "fs.writeFileSync(path.join(SOURCE, 'probe.sh'), '');",
  ].join('\n');

  const found = findEscapes(bad);
  assert.strictEqual(found.length, 1, `the regex swallowed the file: ${JSON.stringify(found)}`);
  assert.strictEqual(found[0].line, 3);
});

test('a regex literal after a keyword is not read as division', () => {
  // tests/chezmoi/chezmoi-umask-wrapper.test.js:41 is `return /chezmoi.../s.test(src)`. The
  // character before the slash is a letter, so the punctuation heuristic alone calls it
  // division and scans the pattern as code — where this apostrophe opens a string that
  // never closes.
  const bad = [
    "const SOURCE = path.join(__dirname, '..', '..', 'home');",
    "const hit = () => { return /doesn't converge/.test(out); };",
    "fs.writeFileSync(path.join(SOURCE, 'probe.sh'), '');",
  ].join('\n');

  const found = findEscapes(bad);
  assert.strictEqual(found.length, 1, `the regex swallowed the file: ${JSON.stringify(found)}`);
  assert.strictEqual(found[0].line, 3);
});

test('refuses to report a clean file it could not parse', () => {
  assert.throws(() => findEscapes('const s = "never closed;\n'), /could not parse/);
});

test('a file that does not parse fails the gate under its own name', () => {
  const [offender, ...rest] = offendersIn('tests/broken.test.js', 'function (\n');
  assert.deepStrictEqual(rest, []);
  assert.match(offender, /^ {2}tests\/broken\.test\.js: could not parse the file: .*\(1:9\)$/);
});

test('a destination built through tests/lib/paths.js is a write into the checkout', () => {
  // The helpers hide __dirname inside tests/lib, so the guard has to know their names;
  // without this a migration onto them would have taken every file out of its view.
  const bad = [
    "const { srcPath, repoPath } = require('../lib/paths');",
    "const HOOKS = srcPath('private_dot_claude', 'hooks');",
    "fs.writeFileSync(path.join(HOOKS, 'probe.sh'), '');",
    "fs.mkdirSync(repoPath('bin', 'scratch'));",
  ].join('\n');

  const found = findEscapes(bad);
  assert.deepStrictEqual(found.map((e) => [e.line, e.api]), [[3, 'writeFileSync'], [4, 'mkdirSync']]);
  assert.strictEqual(found[0].root.what, 'the repo checkout');
});

test('a name bound to the checkout in one function does not taint a sibling with the same name', () => {
  const good = [
    "const { srcPath } = require('../lib/paths');",
    'function host() {',
    '  const dir = scratch();',
    "  fs.writeFileSync(path.join(dir, 'unit'), '');",
    '}',
    "test('reads the units', () => {",
    "  const dir = srcPath('dot_config', 'systemd', 'user');",
    '  return fs.readdirSync(dir);',
    '});',
  ].join('\n');

  assert.deepStrictEqual(findEscapes(good), []);
});

test('every write resolves `dir` to the innermost declaration in scope', () => {
  // Four nested-or-sibling scopes, each declaring `dir` as absent, scratch or checkout, with
  // a write in every scope: all 81 arrangements, against a plain lexical lookup.
  const SCOPES = ['top', 'a', 'b', 'inB'];
  const CHAIN = { top: ['top'], a: ['a', 'top'], b: ['b', 'top'], inB: ['inB', 'b', 'top'] };
  const DECL = {
    scratch: 'const dir = scratch();',
    checkout: "const dir = srcPath('home');",
  };
  const write = "fs.writeFileSync(path.join(dir, 'f'), '');";
  const choices = [null, 'scratch', 'checkout'];

  for (let n = 0; n < 3 ** SCOPES.length; n += 1) {
    const kind = Object.fromEntries(
      SCOPES.map((s, i) => [s, choices[Math.floor(n / 3 ** i) % 3]]));
    const lines = [];
    const writeLine = {};
    const body = (scope) => {
      if (kind[scope]) lines.push(DECL[kind[scope]]);
      lines.push(write);
      writeLine[scope] = lines.length;
    };
    body('top');
    lines.push('function a() {'); body('a'); lines.push('}');
    lines.push('function b() {'); body('b');
    lines.push('  if (x) {'); body('inB'); lines.push('  }');
    lines.push('}');

    const expected = SCOPES
      .filter((s) => CHAIN[s].map((c) => kind[c]).find(Boolean) === 'checkout')
      .map((s) => writeLine[s])
      .sort((x, y) => x - y);
    const actual = findEscapes(lines.join('\n')).map((e) => e.line);
    assert.deepStrictEqual(actual, expected, `${JSON.stringify(kind)}\n${lines.join('\n')}`);
  }
});

test('a parameter, catch or loop binding shadows an outer name bound to the checkout', () => {
  const inner = "fs.writeFileSync(path.join(dir, 'f'), '')";
  const forms = {
    'function parameter': `function host(t, dir) { ${inner}; }`,
    'destructured parameter': `function host({ dir }) { ${inner}; }`,
    'arrow with parentheses': `const host = (dir) => ${inner};`,
    'arrow without parentheses': `const host = dir => ${inner};`,
    'arrow with a block': `const host = async (dir) => { ${inner}; };`,
    'method': `const o = { host(dir) { ${inner}; } };`,
    'generator parameter': `function* host(dir) { ${inner}; }`,
    'static method': `class A { static host(dir) { ${inner}; } }`,
    'for...of': `for (const dir of dirs()) { ${inner}; }`,
    'for await...of': `async function f() { for await (const dir of dirs()) { ${inner}; } }`,
    'catch': `try { go(); } catch (dir) { ${inner}; }`,
  };
  for (const [form, line] of Object.entries(forms)) {
    const text = ["const dir = srcPath('home');", line, inner + ';'].join('\n');
    assert.deepStrictEqual(findEscapes(text).map((e) => e.line), [3], form);
  }
});

test('a name that only appears in a head or a default binds nothing', () => {
  const forms = {
    'if condition': 'if (dir) { fs.rmSync(dir); }',
    'while condition': 'while (dir) { fs.rmSync(dir); }',
    'for await iterable': 'async function f() { for await (const d of walk(dir)) { fs.rmSync(dir); } }',
    'class heritage': 'class A extends mix(dir) { m() { fs.rmSync(dir); } }',
    'destructuring default': 'function f({ d = dir }) { fs.rmSync(dir); }',
    'destructuring key that extends the name': 'function f({ dirs: x }) { fs.rmSync(dir); }',
    'line after an expression-bodied arrow': 'const f = dir => dir\nfs.rmSync(dir);',
  };
  for (const [form, body] of Object.entries(forms)) {
    const text = `const dir = srcPath('home');\n${body}`;
    const lines = findEscapes(text).map((e) => e.line);
    assert.deepStrictEqual(lines, [text.split('\n').length], form);
  }
  const fallback = "function host(t, dir = srcPath('home')) { fs.rmSync(dir); }";
  assert.deepStrictEqual(findEscapes(fallback).map((e) => e.line), [1]);
});

// Every operator, at the end of the first line or the start of the second, with and without
// a closing semicolon: `check(wrap, semi, label)` runs once per arrangement.
const OPS = ['&&', '||', '??', '+', '-', '*', '/', '%', '<', '>', '===', '!==', '|', '&', '^', '.', '?:'];
const eachWrap = (check) => {
  for (const op of OPS) {
    for (const leading of [true, false]) {
      for (const semi of [';', '']) {
        const wrap = (a, b) => {
          if (op === '?:') return leading ? `${a}\n  ? ${b}\n  : null` : `${a} ?\n  ${b} :\n  null`;
          return leading ? `${a}\n  ${op} ${b}` : `${a} ${op}\n  ${b}`;
        };
        check(wrap, semi, `${op}, leading=${leading}, semi=${JSON.stringify(semi)}`);
      }
    }
  }
};
const lines = (text) => findEscapes(text).map((e) => e.line);

test('a declaration without a semicolon binds its name and ends at the line break', () => {
  assert.deepStrictEqual(lines("const dir = srcPath('x')\nfs.rmSync(dir)\n"), [2]);
  const good = "const dir = scratch()\nconst SOURCE = srcPath('x');\nfs.rmSync(dir);";
  assert.deepStrictEqual(lines(good), []);
});

test('a declaration wrapped at an operator binds the root on its later line', () => {
  eachWrap((wrap, semi, label) => {
    const text = `const dir = ${wrap('ok', "srcPath('x')")}${semi}\nfs.rmSync(dir)${semi}`;
    assert.deepStrictEqual(lines(text), [text.split('\n').length], `${label}\n${text}`);
  });
});

test('an arrow body wrapped at an operator keeps a parameter default to the checkout', () => {
  eachWrap((wrap, semi, label) => {
    const text = `const f = (dir = srcPath('x')) => ${wrap('ok', 'fs.rmSync(dir)')}${semi}`;
    assert.deepStrictEqual(lines(text), [2], `${label}\n${text}`);
  });
});

test('an arrow body wrapped at an operator keeps its parameter shadowing an outer name', () => {
  eachWrap((wrap, semi, label) => {
    const text = `const dir = srcPath('x');\nconst f = (dir) => ${wrap('ok', 'fs.rmSync(dir)')}${semi}`;
    assert.deepStrictEqual(lines(text), [], `${label}\n${text}`);
  });
});

test('a template literal spanning lines stays one expression', () => {
  const TEMPLATES = [
    '`\n${X}/x`',
    '`text\n\nmore ${X}`',
    '`${ { a: 1 }.a }\n${X}`',
    '`${`\n`}\n${X}`',
    '`${f(`\n${g}`)}\n${X}`',
  ];
  const lineOf = (text, needle) => text.slice(0, text.indexOf(needle)).split('\n').length;
  for (const template of TEMPLATES) {
    for (const semi of [';', '']) {
      const decl = `const dir = ${template.replace('X', "srcPath('x')")}${semi}\nfs.rmSync(dir)${semi}`;
      assert.deepStrictEqual(lines(decl), [decl.split('\n').length], decl);
      const arrow = `const f = (dir = srcPath('x')) => ${template.replace('X', 'fs.rmSync(dir)')}${semi}`;
      assert.deepStrictEqual(lines(arrow), [lineOf(arrow, 'fs.rmSync')], arrow);
    }
  }
});

test('a line break that no operator carries ends an arrow body', () => {
  const forms = {
    'plain line': 'ok\nfs.rmSync(dir);',
    'postfix increment': 'i++\nfs.rmSync(dir);',
    'prefix increment on the next line': 'ok\n++seen[fs.rmSync(dir)];',
  };
  for (const [form, body] of Object.entries(forms)) {
    assert.deepStrictEqual(lines(`const f = (dir = srcPath('x')) => ${body}`), [], form);
  }
});

test('a division wrapped across lines keeps a parameter default to the checkout', () => {
  assert.deepStrictEqual(lines("const f = (dir = srcPath('x')) => total\n  / fs.rmSync(dir);"), [2]);
});

// Draws programs from a fixed seed: a value that holds a root or does not, hidden inside
// wrapped operators, regex literals, templates and calls, bound through one of the ways a
// name gets a value. Only `fs.rmSync` may be reported, and only when the value holds a root;
// `fs.rmdirSync` marks a write whose `dir` never resolves to the root.
test('a root reaches a write through every binding and expression shape', () => {
  let seed = 1578;
  const random = () => { // mulberry32
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const pick = (list) => list[Math.floor(random() * list.length)];

  const ROOTED = ["srcPath('x')", "repoPath('bin')", '__dirname', 'process.cwd()', 'os.homedir()',
    'process.env.HOME'];
  const SCRATCH = ['scratch()', 'os.tmpdir()', 'process.env.TMPDIR', 't.dir'];
  const BINARY = ['&&', '||', '+', '-', '*', '/', '%', '**', '<', '>', '<=', '>=', '==', '!=',
    '===', '!==', '|', '&', '^', '<<', '>>', '>>>', 'in', 'instanceof'];
  const WRAPS = [
    (e) => `ok ${pick(BINARY)}\n  ${e}`,
    (e) => `ok\n  ${pick(BINARY)} ${e}`,
    (e) => `${e}\n  ${pick(BINARY)} ok`,
    (e) => `(ok ??\n  (${e}))`,
    (e) => `cond\n  ? ${e}\n  : null`,
    (e) => `(\n  ${e}\n)`,
    (e) => `f(\n  1,\n  ${e},\n)`,
    (e) => `[${e}][0]`,
    (e) => `\`\n\${${e}}/x\``,
    (e) => `/a\\/b'/.test(s) &&\n  ${e}`,
    (e) => `${e} &&\n  /"\\//.test(s)`,
  ];
  const wrap = (e) => {
    for (let depth = Math.floor(random() * 3); depth > 0; depth -= 1) e = pick(WRAPS)(e);
    return e;
  };

  const SHAPES = [
    (v, end) => `${pick(['const', 'let', 'var'])} dir = ${v}${end}fs.rmSync(dir)${end}`,
    (v, end) => `let dir${end}dir = ${v}${end}fs.rmSync(dir)${end}`,
    (v, end) => `const { a, dir } = { a: 1, dir: ${v} }${end}fs.rmSync(dir)${end}`,
    (v, end) => `function f(t, dir = ${v}) {\n  fs.rmSync(dir)${end}}`,
    (v, end) => `const f = (dir = ${v}) => ${wrap('fs.rmSync(dir)')}${end}`,
    (v, end) => `function g() {\n  if (x) {\n    var dir = ${v}${end}  }\n  fs.rmSync(dir)${end}}`,
    (v, end) => `const dir = ${v}${end}const f = (dir) => ${wrap('fs.rmdirSync(dir)')}${end}`
      + `fs.rmSync(dir)${end}`,
    (v, end) => `try { go() } catch (dir) { fs.rmdirSync(dir) }\nconst dir = ${v}${end}`
      + `fs.rmSync(dir)${end}`,
    (v, end) => `{\n  let dir = ${v}${end}}\nfs.rmdirSync(dir)${end}`,
  ];
  const lineOf = (text, needle) => text.slice(0, text.indexOf(needle)).split('\n').length;

  for (let n = 0; n < 2000; n += 1) {
    const rooted = random() < 0.5;
    const shape = pick(SHAPES);
    const text = shape(wrap(pick(rooted ? ROOTED : SCRATCH)), pick([';\n', '\n']));
    const expected = rooted && text.includes('fs.rmSync(')
      ? [[lineOf(text, 'fs.rmSync('), 'rmSync']]
      : [];
    const actual = findEscapes(text).map((e) => [e.line, e.api]);
    assert.deepStrictEqual(actual, expected, `case ${n}:\n${text}`);
  }
});
