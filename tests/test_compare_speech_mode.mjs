import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { isSpeechRun, speechModeOf, speechModeState } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('speech runs are matched by exact route, never the batch endpoint', () => {
  assert.equal(isSpeechRun({ params: { endpoint: '/v1/audio/speech' } }), true)
  assert.equal(isSpeechRun({ results: { endpoint: 'http://example/v1/audio/speech' } }), true)
  assert.equal(isSpeechRun({ params: { endpoint: '/v1/audio/speech/batch' } }), false)
  assert.equal(isSpeechRun({ results: { endpoint: 'http://example/v1/audio/speech/batch' } }), false)
  assert.equal(isSpeechRun({ params: { endpoint: '/v1/audio/transcriptions' } }), false)
})

test('a missing mode field means streaming (all earlier speech runs were)', () => {
  assert.equal(speechModeOf({ results: { endpoint: 'http://example/v1/audio/speech' } }), true)
  assert.equal(speechModeOf({ results: { endpoint: 'http://example/v1/audio/speech', speech_stream: false } }), false)
  assert.equal(speechModeOf({ params: { endpoint: '/v1/audio/speech', speech_stream: false } }), false)
  // Recorded result takes precedence over params.
  assert.equal(speechModeOf({
    params: { endpoint: '/v1/audio/speech', speech_stream: true },
    results: { endpoint: 'http://example/v1/audio/speech', speech_stream: false },
  }), false)
})

test('streaming and non-streaming runs are flagged as a mismatch', () => {
  const streaming = { results: { endpoint: 'http://example/v1/audio/speech' } }
  const nonStreaming = { results: { endpoint: 'http://example/v1/audio/speech', speech_stream: false } }
  assert.deepEqual(speechModeState([streaming, nonStreaming]), { mismatch: true })
  assert.deepEqual(speechModeState([streaming, streaming]), { mismatch: false })
  assert.deepEqual(speechModeState([nonStreaming, nonStreaming]), { mismatch: false })
  // Non-speech runs never contribute a mode.
  assert.deepEqual(speechModeState([nonStreaming, { params: { endpoint: '/v1/embeddings' } }]), { mismatch: false })
})
