import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/comparePrompts.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { promptOf } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('imported completions reports expose their prompt sequence', () => {
  const report = { results: { endpoint: 'http://example/v1/completions', prompts: ['Hello.', 'Hi there.'] } }
  assert.equal(promptOf(report), '["Hello.","Hi there."]')
})

test('a dashboard run and a CLI report that sent the same prompts compare equal', () => {
  const dashboard = { params: { endpoint: '/v1/completions', prompt: 'Hello.' }, results: { endpoint: 'http://example/v1/completions', prompts: ['Hello.'] } }
  const report = { results: { endpoint: 'http://example/v1/completions', prompts: ['Hello.'] } }
  assert.equal(promptOf(dashboard), promptOf(report))
  // The recorded effective sequence wins over stale or differing parameters.
  const stale = { params: { endpoint: '/v1/completions', prompt: 'something else' }, results: { prompts: ['Hello.'] } }
  assert.equal(promptOf(stale), 'Hello.')
})

test('one multiline prompt and two cycled prompts never compare equal', () => {
  const multiline = { results: { endpoint: 'http://example/v1/completions', prompts: ['Hello.\nHi.'] } }
  const cycled = { results: { endpoint: 'http://example/v1/completions', prompts: ['Hello.', 'Hi.'] } }
  assert.notEqual(promptOf(multiline), promptOf(cycled))
  // Same distinction for the parameters fallback: prompts_text lines are
  // cycled prompts, a single prompt keeps its embedded newline.
  const paramsCycled = { params: { endpoint: '/v1/chat/completions', prompts_text: 'Hello.\nHi.' } }
  const paramsSingle = { params: { endpoint: '/v1/chat/completions', prompt: 'Hello.\nHi.' } }
  assert.notEqual(promptOf(paramsCycled), promptOf(paramsSingle))
  assert.equal(promptOf(paramsCycled), promptOf(cycled))
})

test('reports without prompt metadata still return null', () => {
  const chatReport = { results: { endpoint: 'http://example/v1/chat/completions' } }
  assert.equal(promptOf(chatReport), null)
  const nothing = { results: {} }
  assert.equal(promptOf(nothing), null)
})
