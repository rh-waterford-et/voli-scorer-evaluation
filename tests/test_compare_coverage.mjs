import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparisonPolicy.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { runCoverageOf, coverageLabel, coverageAdvisory, countProfilesWithValue } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('request coverage and metric samples are distinct signals', () => {
  // Ten valid requests, thirty-seven chunk-gap samples: several samples
  // can come from one request, so the two counts must never be conflated.
  const run = {
    iterations: 10,
    valid_responses: 10,
    metrics: { chunk_gap_ms: { n: 37, mean: 1.0, p50: 1.0, p99: 2.0 } },
  }
  const coverage = runCoverageOf(run, 'chunk_gap_ms')
  assert.equal(coverage.valid, 10)
  assert.equal(coverage.iterations, 10)
  assert.equal(coverage.samples, 37)
})

test('validated_responses wins over valid_responses and missing fields read as null', () => {
  assert.equal(runCoverageOf({
    iterations: 5, valid_responses: 4, validated_responses: 3,
    metrics: { e2e_ms: { n: 3, mean: 1, p50: 1, p99: 1 } },
  }, 'e2e_ms').valid, 3)
  // An older report without request counts: null, never zero.
  const bare = runCoverageOf({ metrics: {} }, 'e2e_ms')
  assert.equal(bare.valid, null)
  assert.equal(bare.iterations, null)
  assert.equal(bare.samples, null)
})

test('coverageLabel renders counts, zero samples and unavailable coverage', () => {
  assert.equal(coverageLabel({ valid: 1, iterations: 100, samples: 12 }), '1/100 valid · 12 samples')
  assert.equal(coverageLabel({ valid: 100, iterations: 100, samples: 1 }), '100/100 valid · 1 sample')
  // Every request succeeded, but the metric has no samples (e.g. TPOT
  // needs two timed text chunks): both facts stay visible.
  assert.equal(coverageLabel({ valid: 100, iterations: 100, samples: 0 }), '100/100 valid · 0 samples')
  assert.equal(coverageLabel({ valid: null, iterations: null, samples: 5 }), 'coverage unavailable · 5 samples')
  assert.equal(coverageLabel({ valid: 3, iterations: 3, samples: null }), '3/3 valid')
})

test('coverageAdvisory separates incomplete coverage, metric availability and missing counts', () => {
  const advisory = coverageAdvisory([
    { profile: 'queue', label: 'Run A', valid: 1, iterations: 100, samples: 1 },
    { profile: 'baseline', label: 'Run B', valid: 100, iterations: 100, samples: 0 },
    { profile: 'mixed', label: 'Run C', valid: null, iterations: null, samples: 4 },
    { profile: 'steady', label: 'Run D', valid: 50, iterations: 50, samples: 50 },
  ], 'TPOT')
  // Incomplete request coverage is named with its counts...
  assert.match(advisory, /queue in Run A validated 1\/100 requests/)
  // ...a metric with no samples is named as such (coverage is complete)...
  assert.match(advisory, /TPOT has no samples for baseline \(Run B\)/)
  // ...and missing counts are unavailable, not zero.
  assert.match(advisory, /request counts unavailable for mixed in Run C/)
  // Complete runs are not listed.
  assert.ok(!advisory.includes('steady'))
})

test('coverageAdvisory is null when every run is complete', () => {
  assert.equal(coverageAdvisory([
    { profile: 'queue', label: 'Run A', valid: 50, iterations: 50, samples: 50 },
    { profile: 'baseline', label: 'Run B', valid: 100, iterations: 100, samples: 99 },
  ], 'e2e_ms'), null)
})

test('winner eligibility counts distinct profiles, not runs', () => {
  // One representative value per profile (repeats already averaged): a
  // profile measured twice still counts once, so the input length is the
  // profile count.
  assert.equal(countProfilesWithValue([410.2, null, 522.7]), 2)
  assert.equal(countProfilesWithValue([410.2]), 1)
  assert.equal(countProfilesWithValue([null, null]), 0)
  assert.equal(countProfilesWithValue([]), 0)
})
