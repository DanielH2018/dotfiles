'use strict';

// A `node --test` reporter that prints the failures and one line of counts, so a green run is
// one line. node's own `dot` hides why a file failed to load, and `spec` prints every test.

const path = require('node:path');
const { inspect } = require('node:util');

const COUNTS = ['passed', 'failed', 'cancelled', 'skipped', 'todo'];

module.exports = async function* failuresReporter(source) {
  const printed = new Map();
  const failedFiles = new Set();
  for await (const { type, data } of source) {
    // An output event names the file as given on the command line, a test event in full.
    const file = data.file && path.resolve(data.file);
    if (type === 'test:stderr' || type === 'test:stdout') {
      printed.set(file, (printed.get(file) || '') + data.message);
    } else if (type === 'test:fail' && data.todo === undefined) {
      const { error } = data.details;
      if (error.failureType === 'subtestsFailed') continue;
      failedFiles.add(file);
      const where = file ? `${path.relative(process.cwd(), file)}:${data.line}` : '';
      yield `\n✖ ${data.name}  ${where}\n${inspect(error.cause ?? error, { maxStringLength: 2000 })}\n`;
    } else if (type === 'test:summary' && data.file === undefined) {
      for (const failed of failedFiles) {
        const text = printed.get(failed);
        if (text) yield `\noutput of ${path.relative(process.cwd(), failed)}:\n${text}\n`;
      }
      const counts = COUNTS.filter((key) => data.counts[key]).map((key) => `${data.counts[key]} ${key}`);
      yield `\n${counts.join(', ') || 'no tests ran'} in ${(data.duration_ms / 1000).toFixed(1)}s\n`;
    }
  }
};
