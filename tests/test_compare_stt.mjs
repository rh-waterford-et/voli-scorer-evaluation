import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { isTranscription, transcriptionModeState, promptOf } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('speech-to-text predicates cover translations, never the batch speech route', () => {
  assert.equal(isTranscription({ params: { endpoint: '/v1/audio/translations' } }), true)
  assert.equal(isTranscription({ results: { endpoint: 'http://example/v1/audio/translations' } }), true)
  assert.equal(isTranscription({ params: { endpoint: '/v1/audio/transcriptions' } }), true)
  assert.equal(isTranscription({ params: { endpoint: '/v1/audio/speech' } }), false)
  assert.equal(isTranscription({ params: { endpoint: '/v1/audio/speech/batch' } }), false)
})

test('translations runs share the transcription mode confounder', () => {
  const batch = { params: { endpoint: '/v1/audio/translations', transcription_stream: false } }
  const stream = { results: { endpoint: 'http://example/v1/audio/translations', transcription_stream: true } }
  assert.deepEqual(transcriptionModeState([batch, stream]), { mismatch: true, unknown: false })
  assert.deepEqual(transcriptionModeState([batch, batch]), { mismatch: false, unknown: false })
  // A mode mix across the two routes is still flagged (same machinery).
  const transcriptionStream = { params: { endpoint: '/v1/audio/transcriptions', transcription_stream: true } }
  assert.deepEqual(transcriptionModeState([batch, transcriptionStream]), { mismatch: true, unknown: false })
})

test('translations prompts fall back to no-hint like transcriptions', () => {
  assert.equal(promptOf({ params: { endpoint: '/v1/audio/translations' } }), '(no hint)')
})
