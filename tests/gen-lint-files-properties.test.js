// Property test for maskGenerated in bin/gen-lint-files-lib.js, the step that lets bin/land
// merge two branches that each added a script (#1546). Every census drawn from a
// pool of scripts of each dialect is rendered into the committed config, and the masked
// results must agree: whatever scripts two sides added, the generated lines leave nothing
// for a three-way merge to conflict on. The pool is small enough to enumerate, so nothing
// is sampled.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');

const lib = require('../bin/gen-lint-files-lib.js');
const { repoPath } = require('./lib/paths');

const POOL = [
  { mode: '100755', file: 'bin/py-a', kind: 'python' },
  { mode: '100755', file: 'home/dot_local/bin/executable_py-b', kind: 'python' },
  { mode: '100755', file: 'bin/js-a', kind: 'node' },
  { mode: '100755', file: 'bin/sh-a', kind: 'shell' },
  { mode: '100755', file: 'home/dot_local/bin/executable_sh-b', kind: 'shell' },
];

const subsets = [...Array(2 ** POOL.length).keys()].map((bits) => POOL.filter((_, i) => bits & (1 << i)));

test('the masked config is the same for every census', () => {
  const cfg = fs.readFileSync(repoPath('.pre-commit-config.yaml'), 'utf8');
  const render = (scripts) => lib.injectFilesPatterns(cfg, lib.renderPatterns(scripts));
  const expected = lib.maskGenerated(cfg);
  for (const scripts of subsets) {
    const rendered = render(scripts);
    assert.strictEqual(lib.maskGenerated(rendered), expected, scripts.map((s) => s.file).join(' '));
    assert.strictEqual(lib.injectFilesPatterns(lib.maskGenerated(rendered), lib.renderPatterns(scripts)), rendered,
      'regenerating a masked config restores it');
  }
});
