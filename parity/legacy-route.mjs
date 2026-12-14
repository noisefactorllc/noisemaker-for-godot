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
//   - The parity gate checks both forms of every listed refusal on the
//     reference and the port. A refusal has no image to mint.

import { existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, rmdirSync, statSync, writeFileSync } from 'node:fs'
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

// compileGraph reports validator diagnostics as ERR_COMPILATION_FAILED.
// A parse error, a warning alone or a failure while exporting cannot stand in for it.
export function assertReferenceRefusal (name, expected, error) {
  const diagnostics = Array.isArray(error?.diagnostics) ? error.diagnostics : []
  const validationFailed = error?.code === 'ERR_COMPILATION_FAILED' &&
    diagnostics.some(d => d.severity === 'error')
  const codes = [...new Set(diagnostics.map(d => d.code))].sort()
  const errors = [...new Set(diagnostics.filter(d => d.severity === 'error').map(d => d.code))].sort()
  if (expected.stage !== 'validate' || !validationFailed ||
      diagnostics.some(d => !['warning', 'error'].includes(d.severity)) ||
      JSON.stringify(errors) !== JSON.stringify([...expected.errors].sort()) ||
      JSON.stringify(codes) !== JSON.stringify([...expected.codes].sort())) {
    const observed = error ? (error.code || error.message || String(error)) : 'compiled successfully'
    throw new Error('Expected ' + name + ' to fail ' + expected.stage + ' with ' + expected.codes.join(', ') +
      ', observed ' + observed + ' [' + codes.join(', ') + ']')
  }
}

export async function routeProgram (name, source, referenceRoot) {
  if (Object.hasOwn(refusalCases(), name)) throw new Error('Run the refusal checks for ' + name + ' through scripts/parity-summary')
  const lang = async (file) => {
    const resolved = join(referenceRoot, 'shaders', 'src', file)
    try {
      return await import(pathToFileURL(resolved).href)
    } catch (error) {
      if (error.code === 'ERR_MODULE_NOT_FOUND' || error.code === 'ENOENT') {
        throw new Error('the reference engine is missing ' + resolved +
          ' (set NM_REFERENCE_ROOT to a noisemaker checkout that contains the reference pin, or unset it so scripts/parity-summary provisions one)')
      }
      throw error
    }
  }
  const [{ migrate }, { extractShadersPragma }] = await Promise.all([
    lang('lang/migration.js'), lang('runtime/shaders-pragma.js')
  ])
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

// NM_LEGACY_REFERENCE_ROOT names a prepared tree. Otherwise cache the legacy
// revision beside the reference, whether it is a clone or a regular-file export.
const REFERENCE_URL = 'https://github.com/noisefactorllc/noisemaker'
const LEGACY_TREE_PATHS = ['shaders/src', 'shaders/effects', 'shaders/shared', 'share', 'package.json']
const LEGACY_TREE_REQUIRED = ['shaders/src', 'shaders/effects', 'package.json']

function referenceGit (root) {
  return (args, opts = {}) => spawnSync('git', ['-C', root, ...args], { encoding: 'utf8', timeout: 30000, ...opts })
}

function hasLegacyFiles (root) {
  return ['shaders/src/index.js', 'shaders/effects/manifest.json', 'package.json'].every(path =>
    statSync(join(root, path), { throwIfNoEntry: false })?.isFile())
}

function completeTree (root, revision) {
  const marker = join(root, '.complete')
  try {
    return readFileSync(marker, 'utf8').trim() === revision && hasLegacyFiles(root)
  } catch (error) {
    if (error.code === 'ENOENT') return false
    throw error
  }
}

export function legacyReferenceRoot (referenceRoot, revision) {
  const given = process.env.NM_LEGACY_REFERENCE_ROOT
  if (given) {
    const root = resolve(given)
    const head = readRevision(root)
    if (head !== null && head !== revision) {
      throw new Error(`NM_LEGACY_REFERENCE_ROOT is at ${head}, not the bundled release's revision ${revision}`)
    }
    if (!hasLegacyFiles(root)) throw new Error('Incomplete NM_LEGACY_REFERENCE_ROOT: ' + root)
    return root
  }
  const root = `${resolve(referenceRoot)}.legacy-${revision}`
  if (completeTree(root, revision)) return root
  const clone = existsSync(join(referenceRoot, '.git'))
  const source = clone ? referenceRoot : mkdtempSync(root + '.fetch-')
  try {
    const git = referenceGit(source)
    if (!clone) {
      const init = git(['init', '-q', '--bare', '-b', 'main'])
      if (init.status !== 0) throw new Error('Cannot initialize the legacy reference repository: ' + init.stderr)
    }
    if (!clone || git(['cat-file', '-e', `${revision}^{commit}`]).status !== 0) {
      const remote = clone ? 'origin' : REFERENCE_URL
      const fetched = git(['fetch', '-q', '--no-tags', '--depth', '1', remote, revision])
      if (fetched.status !== 0) throw new Error(`Cannot fetch the legacy reference revision ${revision}: ${fetched.stderr}`)
    }
    return extractLegacyTree(referenceRoot, revision, source)
  } finally {
    if (!clone) rmSync(source, { recursive: true, force: true })
  }
}

// Each mint extracts into a private sibling. Serialize only the final check and
// rename so concurrent mints cannot displace a tree another mint just published.
export function extractLegacyTree (referenceRoot, revision, source = referenceRoot) {
  const root = resolve(referenceRoot) + '.legacy-' + revision
  if (completeTree(root, revision)) return root
  const git = referenceGit(source)
  // Take the reference paths the revision has: a 1.x revision predates shaders/shared.
  const listed = git(['ls-tree', '--name-only', revision, '--', ...LEGACY_TREE_PATHS])
  if (listed.status !== 0) throw new Error(`Cannot list the legacy reference tree at ${revision}: ${listed.stderr}`)
  const paths = listed.stdout.split('\n').filter(Boolean)
  const absent = LEGACY_TREE_REQUIRED.filter(path => !paths.includes(path))
  if (absent.length) throw new Error(`The legacy reference revision ${revision} has no ${absent.join(', ')}`)
  const stage = mkdtempSync(root + '.extract-')
  try {
    const tarball = join(stage, 'tree.tar')
    const tree = join(stage, 'tree')
    mkdirSync(tree)
    const archive = git(['archive', '--output', tarball, revision, '--', ...paths], { timeout: 60000 })
    if (archive.status !== 0) throw new Error('Cannot archive the legacy reference: ' + archive.stderr)
    const extract = spawnSync('tar', ['-x', '-f', tarball, '-C', tree], { encoding: 'utf8', timeout: 60000 })
    if (extract.status !== 0) throw new Error('Cannot extract the legacy reference: ' + extract.stderr)
    if (!hasLegacyFiles(tree)) throw new Error('Incomplete legacy reference at ' + revision)
    writeFileSync(join(tree, '.complete'), revision + '\n')
    const lock = root + '.publish'
    const deadline = Date.now() + 5000
    const wait = new Int32Array(new SharedArrayBuffer(4))
    for (;;) {
      try {
        mkdirSync(lock)
        break
      } catch (error) {
        if (error.code !== 'EEXIST' || Date.now() >= deadline) throw error
        if (completeTree(root, revision)) return root
        Atomics.wait(wait, 0, 0, 25)
      }
    }
    try {
      if (completeTree(root, revision)) return root
      // Preserve an invalid earlier tree outside the new cache and its cleanup.
      if (existsSync(root)) renameSync(root, root + '.incomplete-' + stage.slice(-6))
      renameSync(tree, root)
      return root
    } finally {
      rmdirSync(lock)
    }
  } finally {
    rmSync(stage, { recursive: true, force: true })
  }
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
    .catch((error) => {
      if (error.code === 'ERR_MODULE_NOT_FOUND' || error.code === 'ENOENT') {
        throw new Error('the reference engine is missing ' + join(referenceRoot, 'shaders', 'src', 'runtime', 'shaders-pragma.js') +
          ' (set NM_REFERENCE_ROOT to a noisemaker checkout that contains the reference pin, or unset it so scripts/parity-summary provisions one)')
      }
      throw error
    })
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
