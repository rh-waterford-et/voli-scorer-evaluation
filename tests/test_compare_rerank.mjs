import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { documentsOf } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('rerank runs expose their ordered document list with boundaries preserved', () => {
  const report = { results: { endpoint: 'http://example/v1/rerank', rerank_documents: ['doc one', 'doc two'] } }
  assert.equal(documentsOf(report), '["doc one","doc two"]')
  const dashboard = { params: { endpoint: '/v1/rerank' }, results: { endpoint: 'http://example/v1/rerank', rerank_documents: ['doc one', 'doc two'] } }
  assert.equal(documentsOf(dashboard), documentsOf(report))
})

test('different document sets and orderings compare unequal', () => {
  const a = { results: { endpoint: 'http://example/v1/rerank', rerank_documents: ['a', 'b'] } }
  const b = { results: { endpoint: 'http://example/v1/rerank', rerank_documents: ['b', 'a'] } }
  const c = { results: { endpoint: 'http://example/v1/rerank', rerank_documents: ['a'] } }
  assert.notEqual(documentsOf(a), documentsOf(b))
  assert.notEqual(documentsOf(a), documentsOf(c))
})

test('missing metadata and non-rerank runs are distinguished', () => {
  const missing = { results: { endpoint: 'http://example/v1/rerank' } }
  assert.equal(documentsOf(missing), null)
  const chat = { params: { endpoint: '/v1/chat/completions' }, results: { endpoint: 'http://example/v1/chat/completions' } }
  assert.equal(documentsOf(chat), undefined)
})
