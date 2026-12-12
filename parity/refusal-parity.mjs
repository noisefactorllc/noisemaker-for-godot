// Check the exact sources that the headless compiler will receive.
import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { exportGraph } from '../tools/export-graph.mjs'
import { addShadersDirective, assertReferenceRefusal, legacyReferenceRoot, legacyRelease,
  loadLegacyEdition, refusalCases } from './legacy-route.mjs'

const root = resolve(process.env.NM_REFERENCE_ROOT)
const { migrate } = await import(pathToFileURL(join(root, 'shaders/src/lang/migration.js')).href)
const programs = JSON.parse(readFileSync(0, 'utf8'))
const cases = refusalCases()
for (const [key, source] of Object.entries(programs)) {
  const [name, form] = key.split(':')
  const expected = cases[name][form]
  const original = readFileSync(new URL('programs/' + name + '.dsl', import.meta.url), 'utf8')
  const current = form === 'current'
  const routed = current ? migrate(original).source : addShadersDirective(original)
  if (routed !== source) throw new Error('Refusal source changed for ' + key)

  let edition = null
  if (!current) {
    const release = legacyRelease('1')
    const legacyRoot = legacyReferenceRoot(root, release.noisemakerRevision)
    edition = { release, ...await loadLegacyEdition(root, legacyRoot, '1') }
  }
  let failure
  try {
    await exportGraph(routed, edition)
  } catch (error) {
    failure = error
  }
  assertReferenceRefusal(key, expected, failure)
}
