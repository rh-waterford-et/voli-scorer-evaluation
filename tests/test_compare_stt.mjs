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

test('legacy transcription hints and recorded prompts compare equal', () => {
  // A new report records the effective sequence in results.prompts; an old
  // report only has transcription_hints. The same hints must produce the
  // same comparison key in both shapes.
  const legacy = (hints) => ({
    results: { endpoint: 'http://example/v1/audio/transcriptions', transcription_hints: hints },
  })
  const modern = (prompts) => ({
    results: { endpoint: 'http://example/v1/audio/transcriptions', prompts },
  })
  // Single hint: the hint text itself.
  assert.equal(promptOf(legacy(['describe the audio'])), promptOf(modern(['describe the audio'])))
  // Multiple hints: the serialized sequence (a newline join would differ).
  const hints = ['first hint', 'second hint']
  assert.equal(promptOf(legacy(hints)), promptOf(modern(hints)))
  assert.match(promptOf(legacy(hints)), /^\[/)
  // No hint in either shape.
  assert.equal(promptOf(legacy([])), '(no hint)')
  // A whitespace-only hint is sent (the multipart form includes it), so
  // both report shapes must agree on its key — the helper's empty label,
  // not '(no hint)', which would conflate it with no hint at all.
  assert.equal(promptOf(legacy(['   '])), promptOf(modern(['   '])))
})
