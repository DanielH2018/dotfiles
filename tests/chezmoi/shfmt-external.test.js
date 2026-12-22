// The shfmt under claude-guard's core: one pinned release file per platform, inside the package
// folder. Rendered under named platforms, because the suite runs on whichever machine pushes.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const TARGET = '[".local/share/claude-guard/claude_guard/core/shfmt"]';

function externalsFor(os, arch) {
  return execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { os, arch, hostname: 'any-host' } }),
  ], { input: fs.readFileSync(srcPath('.chezmoiexternal.toml.tmpl'), 'utf8'), encoding: 'utf8' });
}

test('each platform the core runs on gets its own pinned shfmt', { skip }, () => {
  const digests = new Set();
  for (const [os, arch] of [['linux', 'amd64'], ['linux', 'arm64'], ['darwin', 'arm64']]) {
    const entry = externalsFor(os, arch).split(TARGET)[1];
    assert.ok(entry, `${os}/${arch} renders no shfmt`);
    const url = /^\s*url = "https:\/\/github\.com\/mvdan\/sh\/releases\/download\/(v[\d.]+)\/shfmt_(v[\d.]+)_(\w+)"$/m.exec(entry);
    assert.ok(url, `${os}/${arch}: the URL is not a mvdan/sh release file`);
    assert.strictEqual(url[1], url[2], `${os}/${arch}: the tag and the file name differ`);
    assert.strictEqual(url[3], `${os}_${arch}`);
    digests.add(/^\s*checksum\.sha256 = "([0-9a-f]{64})"$/m.exec(entry)[1]);
    assert.match(entry, /^\s*executable = true$/m);
  }
  assert.strictEqual(digests.size, 3, 'two platforms share a digest');
});

test('a platform with no pinned digest renders no shfmt', { skip }, () => {
  assert.ok(!externalsFor('windows', 'amd64').includes(TARGET));
});
