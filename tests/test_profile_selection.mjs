import { strict as assert } from 'node:assert'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../dashboard/frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = await readFile(new URL('../dashboard/frontend/src/profileSelection.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
const { clusterProfileOptions, profileHeaderFor } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('manual override, discovered profile header, and tool fallback are ordered', () => {
  assert.equal(profileHeaderFor('  x-manual  ', 'x-cluster'), 'x-manual')
  assert.equal(profileHeaderFor(' ', 'x-cluster'), 'x-cluster')
  assert.equal(profileHeaderFor('', undefined), 'EPP-Profile')
})

test('the no-header option represents the cluster fallback, even with a profile named default', () => {
  const profile = (name, scorer) => ({ name, scorers: [scorer] })
  const profiles = [profile('default', 'queue'), profile('decode', 'token-load')]
  const options = clusterProfileOptions({ profiles, default_profile: 'decode', named_profiles_supported: true })
  assert.deepEqual(options, [profile('decode', 'token-load'), profile('default', 'token-load')])
  const sole = clusterProfileOptions({ profiles: profiles.slice(1), default_profile: 'decode', named_profiles_supported: false })
  assert.deepEqual(sole, [profile('default', 'token-load')])
})
