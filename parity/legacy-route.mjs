// legacy-route.mjs — the route a parity program takes to the reference at the pin.
//
// Both sides render the same routed program: the golden (export-and-render.mjs)
// and the graph the port renders (tools/export-graph.mjs) are minted from it.
// The program file stays as written.
//
//   - Each program passes through the reference migrate()
//     (shaders/src/lang/migration.js). A program the reference migrates renders
//     in its migrated form.
//   - A program whose migrated form declares the 1.x shaders pragma
//     (`shaders 1`) renders through the 1.x edition on both sides: the
//     reference renderer and compiler load the edition's effects from the
//     legacy reference tree, and the port loads its bundled release for that
//     line (godot/addons/noisemaker/legacy_shaders/manifest.json).
//   - A program in parity/refusal-cases.json is one the reference refuses at
//     the pin. The port must refuse it with the listed stage and codes, and its
//     text with `shaders 1` added renders through the 1.x edition. The mint
//     checks that the reference still refuses it, so the list cannot hide a
//     program that compiles.

import { existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const PORT_ROOT = resolve(HERE, '..')
const ADDON = 'res://addons/noisemaker/legacy_shaders'
const LEGACY_MANIFEST = join(PORT_ROOT, 'godot', 'addons', 'noisemaker', 'legacy_shaders', 'manifest.json')
const REFUSALS = join(HERE, 'refusal-cases.json')

export function refusalCases () {
  return JSON.parse(readFileSync(REFUSALS, 'utf8'))
}

// `shaders 1` after the search directive, where migrate() writes the pragma.
export function addShadersDirective (source) {
  const lines = source.split('\n')
  const at = lines.findIndex(line => /^\s*search\b/.test(line))
  if (at < 0) throw new Error('A program without a search directive cannot take the shaders pragma')
  lines.splice(at + 1, 0, 'shaders 1')
  return lines.join('\n')
}

export async function routeProgram (name, source, referenceRoot) {
  const lang = (file) => import(pathToFileURL(join(referenceRoot, 'shaders', 'src', file)).href)
  const [{ migrate }, { extractShadersPragma }] = await Promise.all([
    lang('lang/migration.js'), lang('runtime/shaders-pragma.js')
  ])
  const refusal = refusalCases()[name] ?? null
  if (refusal) {
    const routed = addShadersDirective(source)
    return { kind: 'legacy-original', source: routed, edition: extractShadersPragma(routed), refusal }
  }
  const migration = migrate(source)
  const edition = extractShadersPragma(migration.source)
  return {
    kind: edition ? 'legacy' : (migration.changed ? 'migrated' : 'as-written'),
    source: migration.source,
    edition,
    migration: { from: migration.revision.from, to: migration.revision.to, changed: migration.changed }
  }
}

// The port's bundled release for a 1.x line, as godot/addons/noisemaker/compiler/lang/shaders_pragma.gd
// resolves it, with the res:// directories the runtime loads its effects and shaders from.
export function legacyRelease (version) {
  const manifest = JSON.parse(readFileSync(LEGACY_MANIFEST, 'utf8'))
  const release = manifest.lines?.[version] ?? version
  const entry = manifest.releases?.[release]
  if (!entry) throw new Error(`No bundled 1.x release for shaders ${version}`)
  const addonDir = `${ADDON}/${entry.path}`
  return {
    version,
    resolvedVersion: entry.version,
    noisemakerRevision: entry.noisemakerRevision,
    addonDir,
    effectsDir: `${addonDir}/effects`,
    shadersDir: `${addonDir}/shaders`
  }
}

// The reference source tree at a legacy release's revision. NM_LEGACY_REFERENCE_ROOT names a
// prepared tree; otherwise the tree is extracted from the reference clone's history (fetched by
// revision when the clone is shallow) beside the clone, once, and reused.
const LEGACY_TREE_PATHS = ['shaders/src', 'shaders/effects', 'shaders/shared', 'share', 'package.json']
const LEGACY_TREE_REQUIRED = ['shaders/src', 'shaders/effects', 'package.json']

export function legacyReferenceRoot (referenceRoot, revision) {
  const given = process.env.NM_LEGACY_REFERENCE_ROOT
  if (given) {
    const root = resolve(given)
    const head = readRevision(root)
    if (head !== null && head !== revision) {
      throw new Error(`NM_LEGACY_REFERENCE_ROOT is at ${head}, not the bundled release's revision ${revision}`)
    }
    return root
  }
  const root = `${resolve(referenceRoot)}.legacy-${revision}`
  if (existsSync(join(root, '.complete'))) return root
  const git = (args, opts = {}) => spawnSync('git', ['-C', referenceRoot, ...args], { encoding: 'utf8', timeout: 30000, ...opts })
  if (git(['cat-file', '-e', `${revision}^{commit}`]).status !== 0) {
    const fetched = git(['fetch', '-q', '--depth', '1', 'origin', revision])
    if (fetched.status !== 0) throw new Error(`Cannot fetch the legacy reference revision ${revision}: ${fetched.stderr}`)
  }
  // Take the reference paths the revision has: a 1.x revision predates shaders/shared.
  const listed = git(['ls-tree', '--name-only', revision, '--', ...LEGACY_TREE_PATHS])
  if (listed.status !== 0) throw new Error(`Cannot list the legacy reference tree at ${revision}: ${listed.stderr}`)
  const paths = listed.stdout.split('\n').filter(Boolean)
  const absent = LEGACY_TREE_REQUIRED.filter(path => !paths.includes(path))
  if (absent.length) throw new Error(`The legacy reference revision ${revision} has no ${absent.join(', ')}`)
  mkdirSync(root, { recursive: true })
  const tarball = join(root, '.legacy-tree.tar')
  const archive = git(['archive', '--output', tarball, revision, '--', ...paths], { timeout: 60000 })
  if (archive.status !== 0) throw new Error(`Cannot archive the legacy reference tree at ${revision}: ${archive.stderr}`)
  const extract = spawnSync('tar', ['-x', '-f', tarball, '-C', root], { encoding: 'utf8', timeout: 60000 })
  rmSync(tarball, { force: true })
  if (extract.status !== 0) throw new Error(`Cannot extract the legacy reference tree at ${revision}: ${extract.stderr}`)
  writeFileSync(join(root, '.complete'), `${revision}\n`)
  return root
}

function readRevision (root) {
  const marker = join(root, '.complete')
  if (existsSync(marker)) return readFileSync(marker, 'utf8').trim()
  const head = spawnSync('git', ['-C', root, 'rev-parse', 'HEAD'], { encoding: 'utf8' })
  return head.status === 0 ? head.stdout.trim() : null
}

// The 1.x edition, loaded in Node from the legacy reference tree into the reference's isolated
// edition store (shaders/src/runtime/shaders-pragma.js), as the reference renderer loads a host
// provider's effects. The GLSL is not needed to compile a graph.
export async function loadLegacyEdition (referenceRoot, legacyRoot, version) {
  const pragma = await import(pathToFileURL(join(referenceRoot, 'shaders', 'src', 'runtime', 'shaders-pragma.js')).href)
  const manifest = JSON.parse(readFileSync(join(legacyRoot, 'shaders', 'effects', 'manifest.json'), 'utf8'))
  const edition = pragma.createLegacyEdition(version, { kind: 'host-provider', manifest })
  edition.manifest = manifest
  pragma.registerLegacyManifestStarterOps(edition)
  const defineMap = {}
  for (const id of Object.keys(manifest)) {
    const [namespace, name] = id.split('/')
    const defPath = join(legacyRoot, 'shaders', 'effects', namespace, name, 'definition.js')
    try { statSync(defPath) } catch { continue }
    const mod = await import(pathToFileURL(defPath).href)
    const instance = typeof mod.default === 'function' ? new mod.default() : mod.default
    if (!instance) continue
    if (!instance.namespace) instance.namespace = namespace
    pragma.registerLegacyEffectInEdition(edition, { namespace, name, instance })
    const defs = {}
    for (const [key, spec] of Object.entries(instance.globals || {})) {
      if (spec && spec.define) defs[key] = spec.define
    }
    if (Object.keys(defs).length) defineMap[`${namespace}.${instance.func || name}`] = defs
  }
  return { edition, pragma, defineMap }
}
