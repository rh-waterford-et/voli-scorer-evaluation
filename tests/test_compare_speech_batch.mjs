import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { isSpeechBatchRun, speechBatchSettingsState, isSpeechRun, comparisonRouteOf, promptOf } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('batch speech runs are matched by exact route, never by the single-request speech predicate', () => {
  assert.equal(isSpeechBatchRun({ params: { endpoint: '/v1/audio/speech/batch' } }), true)
  assert.equal(isSpeechBatchRun({ results: { endpoint: 'http://example/v1/audio/speech/batch' } }), true)
  assert.equal(isSpeechBatchRun({ params: { endpoint: '/v1/audio/speech' } }), false)
  assert.equal(isSpeechRun({ params: { endpoint: '/v1/audio/speech/batch' } }), false)
})

test('differing batch voice or format is a mismatch', () => {
  const vivian = { results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'vivian', response_format: 'pcm' } }
  const ryan = { results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'ryan', response_format: 'pcm' } }
  const wav = { results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'vivian', response_format: 'wav' } }
  assert.deepEqual(speechBatchSettingsState([vivian, ryan]), { voiceMismatch: true, formatMismatch: false })
  assert.deepEqual(speechBatchSettingsState([vivian, wav]), { voiceMismatch: false, formatMismatch: true })
  assert.deepEqual(speechBatchSettingsState([vivian, vivian]), { voiceMismatch: false, formatMismatch: false })
})

test('non-batch runs never contribute batch settings', () => {
  const batch = { results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'vivian', response_format: 'pcm' } }
  const speech = { params: { endpoint: '/v1/audio/speech', voice: 'ryan', audio_format: 'wav' } }
  assert.deepEqual(speechBatchSettingsState([batch, speech]), { voiceMismatch: false, formatMismatch: false })
})

test('recorded results take precedence over dashboard params', () => {
  const detail = {
    params: { endpoint: '/v1/audio/speech/batch', voice: 'ryan', audio_format: 'wav' },
    results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'vivian', response_format: 'pcm' },
  }
  assert.deepEqual(speechBatchSettingsState([detail, detail]), { voiceMismatch: false, formatMismatch: false })
})

test('imported batch reports resolve to the batch route, not single speech', () => {
  assert.equal(comparisonRouteOf({ results: { endpoint: 'http://example/v1/audio/speech/batch' } }), '/v1/audio/speech/batch')
  assert.equal(comparisonRouteOf({ results: { endpoint: 'http://example/v1/audio/speech' } }), '/v1/audio/speech')
  assert.equal(comparisonRouteOf({ params: { endpoint: '/v1/audio/speech/batch' } }), '/v1/audio/speech/batch')
})

test('a one-item batch never collides with a multi-item list', () => {
  // One item containing the literal text '["a","b"]' versus two items
  // 'a' and 'b': the serialized arrays differ.
  const oneTricky = { results: { endpoint: 'http://example/v1/audio/speech/batch', prompts: ['["a","b"]'] } }
  const twoItems = { results: { endpoint: 'http://example/v1/audio/speech/batch', prompts: ['a', 'b'] } }
  assert.notEqual(promptOf(oneTricky), promptOf(twoItems))
  // Equal lists still compare equal, including one-item batches.
  assert.equal(promptOf(oneTricky), promptOf({ results: { endpoint: 'http://example/v1/audio/speech/batch', prompts: ['["a","b"]'] } }))
  // Dashboard params take the same key shape: a single form prompt is a
  // one-item batch and must not collide with a two-line prompts text.
  assert.notEqual(
    promptOf({ params: { endpoint: '/v1/audio/speech/batch', prompt: '["a","b"]' } }),
    promptOf({ params: { endpoint: '/v1/audio/speech/batch', prompts_text: 'a\nb' } }),
  )
})

test('imported embeddings reports resolve to the embeddings route', () => {
  // The original gap: single-run embeddings exports carried no endpoint,
  // so Compare fell through to the chat caveat fallback.
  assert.equal(comparisonRouteOf({ results: { endpoint: 'http://example/v1/embeddings' } }), '/v1/embeddings')
})
