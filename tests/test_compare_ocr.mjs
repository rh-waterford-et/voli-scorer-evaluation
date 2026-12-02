import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { isOcrChat, chatWorkloadState, ocrImageHashOf } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

const chatEndpoint = 'http://example/v1/chat/completions'

test('a missing workload on a chat run means the plain chat workload', () => {
  const legacy = { params: { endpoint: '/v1/chat/completions' }, results: { endpoint: chatEndpoint } }
  assert.equal(isOcrChat(legacy), false)
  const recorded = { params: { endpoint: '/v1/chat/completions' }, results: { endpoint: chatEndpoint, workload: 'ocr' } }
  assert.equal(isOcrChat(recorded), true)
  const fromParams = { params: { endpoint: '/v1/chat/completions', workload: 'ocr' }, results: { endpoint: chatEndpoint } }
  assert.equal(isOcrChat(fromParams), true)
  const other = { params: { endpoint: '/v1/rerank' }, results: { endpoint: 'http://example/v1/rerank', workload: 'ocr' } }
  assert.equal(isOcrChat(other), false)
})

test('chat workload mixing blocks only when both workloads are present', () => {
  const chat = { params: { endpoint: '/v1/chat/completions' }, results: { endpoint: chatEndpoint } }
  const ocr = { params: { endpoint: '/v1/chat/completions', workload: 'ocr' }, results: { endpoint: chatEndpoint, workload: 'ocr' } }
  const rerank = { params: { endpoint: '/v1/rerank' }, results: { endpoint: 'http://example/v1/rerank' } }
  assert.equal(chatWorkloadState([chat]).mismatch, false)
  assert.equal(chatWorkloadState([chat, { ...chat }]).mismatch, false)
  assert.equal(chatWorkloadState([chat, ocr]).mismatch, true)
  assert.equal(chatWorkloadState([ocr, { ...ocr }]).mismatch, false)
  // Non-chat runs never contribute a workload.
  assert.equal(chatWorkloadState([rerank, rerank]).mismatch, false)
})

test('ocr runs expose their input-image hash with the usual fallbacks', () => {
  const base = { params: { endpoint: '/v1/chat/completions', workload: 'ocr' }, results: { endpoint: chatEndpoint, workload: 'ocr' } }
  const recorded = { ...base, results: { ...base.results, ocr_image: { sha256: 'hash-a' } } }
  assert.equal(ocrImageHashOf(recorded), 'hash-a')
  const fromParams = { ...base, params: { ...base.params, input_info: { sha256: 'hash-b' } } }
  assert.equal(ocrImageHashOf(fromParams), 'hash-b')
  const missing = { ...base, results: { ...base.results } }
  assert.equal(ocrImageHashOf(missing), null)
  const plain = { params: { endpoint: '/v1/chat/completions' }, results: { endpoint: chatEndpoint } }
  assert.equal(ocrImageHashOf(plain), undefined)
})
