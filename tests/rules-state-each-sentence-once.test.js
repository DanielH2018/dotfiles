// A rule file loads beside the others its paths match, so a sentence two of them carry is paid
// for twice and can drift. `comments.md` holds what every language shares.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { srcPath } = require('./lib/paths');

const MIN_CHARS = 60;

function sentences(text) {
  return text
    .replace(/^---\n[\s\S]*?\n---\n/, '')
    .replace(/```[\s\S]*?```/g, '')
    .replace(/\s+/g, ' ')
    .split(/(?<=[.:!?])\**\s+/)
    .map((s) => s.replace(/[*`]|^- /g, '').trim())
    .filter((s) => s.length >= MIN_CHARS);
}

function repeated(files) {
  const owner = new Map();
  const found = [];
  for (const [name, text] of Object.entries(files)) {
    for (const s of new Set(sentences(text))) {
      if (owner.has(s)) found.push(`${owner.get(s)} and ${name}: ${s}`);
      else owner.set(s, name);
    }
  }
  return found;
}

test('no sentence appears in two instruction files that load together', () => {
  const claude = srcPath('private_dot_claude');
  const files = { 'CLAUDE.md.tmpl': fs.readFileSync(path.join(claude, 'CLAUDE.md.tmpl'), 'utf8') };
  for (const name of fs.readdirSync(path.join(claude, 'rules'))) {
    files[name] = fs.readFileSync(path.join(claude, 'rules', name), 'utf8');
  }
  assert.ok('comments.md' in files && 'python.md' in files, 'the rules directory moved');
  assert.deepStrictEqual(repeated(files), []);
});

test('a sentence copied into a second file is reported, however it wraps', () => {
  const shared = 'A doc comment applies only where the repo already carries one, so match its neighbours.';
  const files = { 'a.md': `- ${shared}\n`, 'b.md': `Intro.\n${shared.replace('repo ', 'repo\n')}\n` };
  assert.deepStrictEqual(repeated(files), [`a.md and b.md: ${shared}`]);
});
