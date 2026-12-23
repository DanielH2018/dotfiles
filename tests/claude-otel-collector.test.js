// The collector that home/claude-otel/docker-compose.yml pins rejects an unknown or retired
// exporter key at startup, and the container then restarts for ever. This checks the one key
// that turns OTLP resource attributes into metric labels.
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const { srcPath } = require('./lib/paths');

const config = fs.readFileSync(srcPath('claude-otel', 'otel-collector-config.yaml'), 'utf8');

test('the prometheus exporter turns every resource attribute into a metric label', () => {
  // The block runs from its key to the next key at the same indent.
  const [, exporter] = /^exporters:\n(?:.*\n)*? {2}prometheus:\n((?: {4}.*\n|\n)*)/m.exec(config) ?? [];
  assert.ok(exporter, 'no prometheus exporter in the collector config');
  assert.match(exporter, /^ {4}resource_constant_labels:\n {6}included: \["\*"\]$/m);
});
