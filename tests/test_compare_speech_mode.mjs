import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { isSpeechRun, speechModeOf, speechModeState, speechSettingsState } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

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

test('speechSettingsState blocks only confirmed voice or format differences', () => {
  const speech = (results, params) => ({
    ...(params ? { params: { endpoint: '/v1/audio/speech', ...params } } : {}),
    results: { endpoint: 'http://example/v1/audio/speech', ...results },
  })
  // Confirmed voice difference (recorded values win).
  let state = speechSettingsState([
    speech({ voice: 'vivian', response_format: 'pcm' }),
    speech({ voice: 'alloy', response_format: 'pcm' }),
  ])
  assert.equal(state.voiceMismatch, true)
  assert.equal(state.formatMismatch, false)
  assert.equal(state.voiceUnknown, 0)
  // Format-only mismatch.
  state = speechSettingsState([
    speech({ voice: 'vivian', response_format: 'pcm' }),
    speech({ voice: 'vivian', response_format: 'wav' }),
  ])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.formatMismatch, true)
  // An unknown value next to a known one is not a confirmed difference:
  // older runs record nothing, so this only warns.
  state = speechSettingsState([
    speech({ voice: 'vivian', response_format: 'pcm' }),
    speech({}),
  ])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.formatMismatch, false)
  assert.equal(state.voiceUnknown, 1)
  assert.equal(state.formatUnknown, 1)
  // All unknown: warn, never block.
  state = speechSettingsState([speech({}), speech({})])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.voiceUnknown, 2)
  // Recorded results win over explicit form values.
  state = speechSettingsState([
    speech({ voice: 'vivian' }, { voice: 'alloy' }),
    speech({ voice: 'vivian' }),
  ])
  assert.equal(state.voiceMismatch, false)
  // An explicit form value is used when nothing was recorded.
  state = speechSettingsState([
    speech({}, { voice: 'alloy' }),
    speech({ voice: 'alloy' }),
  ])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.voiceUnknown, 0)
  // Batch speech runs are a different route and never enter the state.
  state = speechSettingsState([
    speech({ voice: 'vivian' }),
    { params: { endpoint: '/v1/audio/speech/batch' }, results: { endpoint: 'http://example/v1/audio/speech/batch', voice: 'alloy' } },
  ])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.voiceUnknown, 0)
  // A legacy run storing empty strings recorded nothing (the backend
  // omits empty flags): unknown, never a confirmed difference against a
  // run with recorded values.
  state = speechSettingsState([
    speech({ voice: 'vivian', response_format: 'pcm' }),
    speech({}, { voice: '', audio_format: '' }),
  ])
  assert.equal(state.voiceMismatch, false)
  assert.equal(state.formatMismatch, false)
  assert.equal(state.voiceUnknown, 1)
  assert.equal(state.formatUnknown, 1)
})
