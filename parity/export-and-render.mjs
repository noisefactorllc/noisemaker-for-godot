#!/usr/bin/env node
// export-and-render.mjs — GOLDEN renderer for a parity program.
//
// For one DSL program this:
//   1. exports the normalized render-graph JSON (via tools/export-graph.mjs), and
//   2. renders the reference GPU output to a GOLDEN PNG at a FIXED
//      width/height/seed/frame using the vendored shade-mcp Playwright harness
//      (BrowserSession driving the demo viewer at /demo/shaders/).
//
// The seed is encoded in the DSL itself (e.g. `noise(seed=1)`), so determinism is
// owned by the program. Time is a NORMALIZED 0..1 value (reference/04 §6); we PAUSE
// the demo and pin paused-time, so the capture is a single deterministic frame
// independent of wall clock / FPS.
//
// Default capture: 256x256, time 0.25 (matches scripts/image_regression.py).
//
// We do NOT use the high-level runDslProgram()/renderEffectFrame() helpers because
// neither combines (DSL load) + (paused fixed time) + (deterministic float
// readback of o0). Instead we open a BrowserSession and drive session.page
// directly, reusing the exact viewer hooks those helpers use (DEFAULT viewer
// globals are prefixed __noisemaker — see .mcp.json SHADE_GLOBALS_PREFIX).
//
// Usage:
//   node export-and-render.mjs <program.dsl> <outDir> [--time 0.25] [--size 256] \
//        [--backend webgl2|webgpu]
//
// Writes  <outDir>/<programName>.golden.png  and  <outDir>/<programName>.graph.json
//
// Prereqs: Node, Playwright + a system Chrome (the harness launches chromium),
// and the reference repo at $NM_REFERENCE_ROOT (its shaders/ and demo/ trees).
// See parity/README.md.

import { readFileSync, writeFileSync, mkdirSync, existsSync, readdirSync, chmodSync, writeSync } from 'node:fs'

// process.stdout.write buffers when stdout is a pipe; a runner that kills this
// process on its engine deadline then loses every buffered diagnostic line.
// writeSync to fd 1 (and 2) is synchronous, so the last stage reaches the
// receipt even when the mint is killed mid-run.
const nout = (s) => { try { writeSync(1, s) } catch { /* stdout closed */ } }
const nerr = (s) => { try { writeSync(2, s) } catch { /* stderr closed */ } }
import { spawnSync } from 'node:child_process'
import { homedir } from 'node:os'
import { dirname, resolve, basename, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { resetReferenceState } from './reference_reset.mjs'
import { legacyReferenceRoot, legacyRelease, loadLegacyEdition, routeProgram } from './legacy-route.mjs'
import {
  SHADE_WINDOWED,
  normalizeShadeHeadless,
  resolveShadeHeadless,
  swiftShaderViolation,
} from './shade-headless.mjs'

const __dirname = dirname(fileURLToPath(import.meta.url))
// Reference (golden) engine path comes from NM_REFERENCE_ROOT. Set
// with NM_REFERENCE_ROOT if it's elsewhere. (This repo was split out of
// a monorepo.)
// NM_REFERENCE_ROOT must carry the reference tree: routeProgram imports the
// migration and pragma modules from it, and the mint harness runs from it.
// A set-but-incomplete variable would die later inside an ESM import with no
// named cause, so resolve the root through scripts/parity-summary
// --reference-root: it validates a host checkout and falls back to the
// self-provisioned pin-clone.
const REFERENCE_ROOT_FILES = [
  join('shaders', 'src', 'lang', 'migration.js'),
  join('shaders', 'src', 'runtime', 'shaders-pragma.js'),
  join('vendor', 'shade-mcp', 'harness', 'index.js'),
]
let REFERENCE_ROOT
const declaredRoot = process.env.NM_REFERENCE_ROOT
if (declaredRoot && REFERENCE_ROOT_FILES.every((f) => existsSync(join(declaredRoot, f)))) {
  REFERENCE_ROOT = resolve(declaredRoot)
} else {
  const helper = spawnSync('bash',
    [join(__dirname, '..', 'scripts', 'parity-summary'), '--reference-root'],
    { encoding: 'utf8' })
  const resolvedRoot = helper.status === 0
    ? helper.stdout.trim().split('\n').filter((l) => l.trim()).pop() || ''
    : ''
  if (!resolvedRoot) {
    throw new Error('cannot obtain the reference engine: set NM_REFERENCE_ROOT to a checkout of the Noisemaker\n'
      + 'reference repo (the JS/WebGL2 engine) that contains shaders/src/lang/migration.js.\n'
      + (helper.stderr || '').trim())
  }
  REFERENCE_ROOT = resolve(resolvedRoot)
}
// Every other tool that reads the variable in-process (tools/export-graph.mjs,
// parity/reference_reset.mjs) and every spawned child inherits the resolved
// root, so a runner-provisioned incomplete checkout cannot leak into them.
process.env.NM_REFERENCE_ROOT = REFERENCE_ROOT

const HARNESS = join(REFERENCE_ROOT, 'vendor', 'shade-mcp', 'harness', 'index.js')
const EXPORT_GRAPH = join(__dirname, '..', 'tools', 'export-graph.mjs')

// The Godot runtime starts each render from a reset simulation clock with 600
// steps per loop. A golden is valid only when the reference ran the same
// simulation steps: one start step for the pinned 8-frame protocol, and one
// step per frame for timed sampling.
async function expectSimulationSteps (page, expected) {
  const clock = await page.evaluate(() => {
    const p = window.__noisemakerRenderingPipeline
    if (!p?.hasSimulation) return null
    return { stepsPerLoop: p.clock.stepsPerLoop, stepsSinceStart: p.clock.stepsSinceStart }
  })
  if (!clock) return
  if (clock.stepsPerLoop !== 600 || clock.stepsSinceStart !== expected) {
    throw new Error(`reference simulation ran ${clock.stepsSinceStart} steps at ${clock.stepsPerLoop} per loop; the protocol expects ${expected} at 600`)
  }
}
const BROWSER_INSTALL_TIMEOUT_MS = 120000

// The demo page's boot awaits a UI-helper module served from the project's CDN
// (handfish.noisefactor.io). Some mint environments deny that fetch
// (net::ERR_ACCESS_DENIED), which aborts the page boot before the renderer
// global appears, and no golden can be minted. When SHADE_REMOTE_UI_CACHE
// points at a directory holding fetchable copies of those URLs (keyed by their
// URL path), the helper is served from there; otherwise the request passes
// through unchanged. The patched launch is the same module instance the
// vendored harness imports, so its chromium launches inherit the route. The
// helper only decorates controls and toasts; it never affects the rendered
// frame, so a cached copy is pixel-equivalent to the live one.
// A browser cache whose binaries cannot be spawned (a noexec home, or an
// extraction that drops the exec bit) makes the mint fail before rendering.
// Playwright resolves browser paths when this module loads, so choose the
// browsers root before the import. Prefer the default home cache: it
// persists across runs, so a runner reuses its downloaded build instead of
// re-downloading it inside every attempt's deadline. Mark the cached
// binaries executable (extraction may drop the exec bit), then probe-spawn
// one; only when nothing there can spawn fall back to the workspace, which
// stays executable-capable.
const markBrowserBinariesExecutable = (root) => {
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name)
      if (entry.isDirectory()) walk(full)
      else if (entry.isFile() && /^chrome(-headless-shell)?$/.test(entry.name)) {
        try { chmodSync(full, 0o755) } catch {}
      }
    }
  }
  try { walk(root) } catch {}
}
if (!process.env.PLAYWRIGHT_BROWSERS_PATH) {
  const homeRoot = join(homedir(), '.cache', 'ms-playwright')
  mkdirSync(homeRoot, { recursive: true })
  process.env.PLAYWRIGHT_BROWSERS_PATH = homeRoot
  let probe = ''
  const findProbe = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name)
      if (entry.isDirectory()) {
        const found = findProbe(full)
        if (found) return found
      } else if (entry.isFile() && entry.name === 'chrome-headless-shell') {
        return full
      }
    }
    return ''
  }
  try { probe = findProbe(homeRoot) } catch {}
  markBrowserBinariesExecutable(homeRoot)
  if (probe) {
    const spawned = spawnSync(probe, ['--version'], { timeout: 10000 })
    if (spawned.status !== 0) {
      const wsRoot = join(__dirname, 'out', 'ms-playwright')
      mkdirSync(wsRoot, { recursive: true })
      process.env.PLAYWRIGHT_BROWSERS_PATH = wsRoot
    }
  }
}
const playwright = await import(pathToFileURL(join(REFERENCE_ROOT, 'node_modules', 'playwright', 'index.mjs')).href)
const chromiumLaunch = playwright.chromium.launch.bind(playwright.chromium)
playwright.chromium.launch = async function (launchOptions) {
  // The minting browser runs inside restricted runners whose seatbelt
  // profiles deny Chromium's own sandbox helpers, which aborts the process
  // at startup. Launch with Chromium's sandbox disabled; the browser only
  // serves the local viewer and renders the minted frame.
  const merged = { ...launchOptions }
  const args = Array.isArray(merged.args) ? [...merged.args] : []
  if (!args.includes('--no-sandbox')) args.push('--no-sandbox')
  if (process.platform === 'linux' &&
      normalizeShadeHeadless(process.env.SHADE_HEADLESS) === SHADE_WINDOWED) {
    args.push('--use-angle=vulkan')
  }
  merged.args = args
  // The launching playwright resolves its browser build per registry path; a
  // missing build surfaces only as the process exiting 126 with an ENOENT
  // line, which the runner log truncates. Ensure the build for THIS module
  // before launching: idempotent, headless launches need only the headless
  // shell, and a non-headless launch needs the full build. Name the resolved
  // path when launch still fails so the cause stays visible.
  // A host that provisions its own browser builds sets PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD
  // and may mount them read-only. The installer then waits on its lock in that
  // directory until the mint's deadline kills it, so such a host gets no install.
  // Any other install is bounded, so a stalled one fails named instead of hanging.
  const moduleDir = join(REFERENCE_ROOT, 'node_modules', 'playwright')
  const ensureChromiumBuild = () => {
    if (process.env.PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD === '1') return
    const extra = merged.headless === false ? [] : ['--only-shell']
    const res = spawnSync(process.execPath, [join(moduleDir, 'cli.js'), 'install', 'chromium', ...extra],
      { stdio: 'inherit', timeout: BROWSER_INSTALL_TIMEOUT_MS, killSignal: 'SIGKILL' })
    if (res.error) nout(`[parity] browser build install failed: ${res.error.message}\n`)
    else markBrowserBinariesExecutable(process.env.PLAYWRIGHT_BROWSERS_PATH || '')
  }
  ensureChromiumBuild()
  let browser
  try {
    browser = await chromiumLaunch(merged)
  } catch (err) {
    let exe = ''
    try { exe = playwright.chromium.executablePath() } catch {}
    nout(`[parity] chromium launch failed: executable=${exe || '?'} exists=${exe ? existsSync(exe) : '?'} platform=${process.platform} browsersPath=${process.env.PLAYWRIGHT_BROWSERS_PATH || '(default)'}\n`)
    throw err
  }
  const cacheDir = process.env.SHADE_REMOTE_UI_CACHE
  const debug = process.env.SHADE_REMOTE_UI_DEBUG === '1'
  const serveCached = (context) => context.route(/handfish\.noisefactor\.io\//, (route) => {
    const url = new URL(route.request().url())
    const parts = [url.pathname.replace(/^\/+/, '').replace(/[^A-Za-z0-9._-]+/g, '_')]
    if (url.search) parts.push(url.search.slice(1).replace(/[^A-Za-z0-9._-]+/g, '_'))
    if (cacheDir) {
      const cached = join(cacheDir, parts.join('_'))
      if (debug) nout(`[parity] remote-ui ${url} -> ${existsSync(cached) ? 'cache' : 'passthrough'}\n`)
      if (existsSync(cached)) {
        const type = url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript'
        return route.fulfill({ status: 200, contentType: type, body: readFileSync(cached) })
      }
    }
    // Some mint runners deny, cannot reach, or silently drop traffic to the
    // helper CDN. The helper only provides toast UI (the demo falls back to
    // console without it) and its stylesheets do not affect the rendered
    // frame. Bound every passthrough fetch: when it fails or stalls, serve an
    // empty stand-in so the page boot completes and the mint proceeds instead
    // of waiting out the harness's full deadline. A silently dropped
    // connection never fails, so the bound must come from here, not from the
    // fetch itself.
    // The demo page calls handfishModule.initializeTooltips() without a guard,
    // so the stand-in must still export that entry point: an empty module turns
    // a denied helper fetch into a page error and the boot never finishes.
    // Tooltips and toasts never contribute pixels to the minted frame.
    const fallbackUiModule = 'export function initializeTooltips () {}\n'
    const isCss = url.pathname.endsWith('.css')
    const empty = () => route.fulfill({
      status: 200,
      contentType: isCss ? 'text/css' : 'application/javascript',
      body: isCss ? '' : fallbackUiModule
    }).catch(() => {})
    return Promise.race([
      route.fetch().then((res) => route.fulfill({ response: res }).catch(() => {}), empty),
      new Promise((done) => setTimeout(done, 5000)).then(empty)
    ])
  })
  // Register the route inside newContext, awaited, so it is active before the
  // harness creates its page and navigates (a browser-level 'context' event
  // listener can race the page's first requests).
  return new Proxy(browser, {
    get (target, prop, receiver) {
      if (prop === 'newContext') {
        return async (...args) => {
          const options = { ...(args[0] || {}) }
          options.permissions = [...new Set([...(options.permissions || []), 'midi'])]
          const context = await target.newContext(options, ...args.slice(1))
          await serveCached(context)
          return context
        }
      }
      return Reflect.get(target, prop, receiver)
    }
  })
}

// Self-contained PNG encoder (Node built-in zlib only) so the harness has NO
// external npm dependency (pngjs is a reference devDep that may not be installed).
// Encodes a top-down RGBA8 buffer (row 0 = top) as a non-interlaced PNG.
import { deflateSync } from 'node:zlib'

function crc32 (buf) {
  let c = 0xffffffff
  for (let i = 0; i < buf.length; i++) {
    c ^= buf[i]
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1)
  }
  return (c ^ 0xffffffff) >>> 0
}

function pngChunk (type, data) {
  const len = Buffer.alloc(4); len.writeUInt32BE(data.length, 0)
  const typeBuf = Buffer.from(type, 'ascii')
  const body = Buffer.concat([typeBuf, data])
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(body), 0)
  return Buffer.concat([len, body, crc])
}

// rgbaTopDown: Uint8 length width*height*4, row 0 = top.
function encodePng (width, height, rgbaTopDown) {
  const sig = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(width, 0)
  ihdr.writeUInt32BE(height, 4)
  ihdr[8] = 8   // bit depth
  ihdr[9] = 6   // color type RGBA
  ihdr[10] = 0  // compression
  ihdr[11] = 0  // filter
  ihdr[12] = 0  // interlace
  // Filtered scanlines: each row prefixed with filter byte 0 (None).
  const raw = Buffer.alloc(height * (1 + width * 4))
  for (let y = 0; y < height; y++) {
    const di = y * (1 + width * 4)
    raw[di] = 0
    rgbaTopDown.copy(raw, di + 1, y * width * 4, (y + 1) * width * 4)
  }
  const idat = deflateSync(raw)
  return Buffer.concat([
    sig,
    pngChunk('IHDR', ihdr),
    pngChunk('IDAT', idat),
    pngChunk('IEND', Buffer.alloc(0))
  ])
}

// Viewer wiring — matches .mcp.json (SHADE_VIEWER_ROOT='.', VIEWER_PATH,
// GLOBALS_PREFIX). The harness reads SHADE_* env, so we set them here.
const VIEWER_ROOT = REFERENCE_ROOT
const VIEWER_PATH = '/demo/shaders/'
const EFFECTS_DIR = join(REFERENCE_ROOT, 'shaders', 'effects')
const GLOBALS_PREFIX = '__noisemaker'
const STATUS_TIMEOUT = 300000

// Read back the presented render surface as LINEAR FLOAT, quantize to 8-bit, flip
// to top-down, and encode a PNG buffer. Shared by single-frame + timed-sample modes.
async function capture (page, globals) {
  const result = await page.evaluate(({ g }) => {
    const pipeline = window[g.renderingPipeline]
    if (!pipeline) return { status: 'error', error: 'no pipeline' }
    const backend = pipeline.backend
    const gl = backend?.gl
    const surface = pipeline.surfaces?.get(pipeline.graph?.renderSurface || 'o0')
    if (!gl || !surface) return { status: 'error', error: 'no GL surface' }
    const info = backend.textures?.get(surface.read)
    if (!info?.handle) return { status: 'error', error: 'no texture handle' }
    const { handle, width, height, glFormat } = info
    const fbo = gl.createFramebuffer()
    gl.bindFramebuffer(gl.FRAMEBUFFER, fbo)
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, handle, 0)
    if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
      gl.bindFramebuffer(gl.FRAMEBUFFER, null); gl.deleteFramebuffer(fbo)
      return { status: 'error', error: 'FBO incomplete' }
    }
    const canFloat = !!(gl.getExtension('EXT_color_buffer_float') || gl.getExtension('WEBGL_color_buffer_float'))
    const isFloat = glFormat?.type === gl.HALF_FLOAT || glFormat?.type === gl.FLOAT
    gl.finish()
    let rgba8
    if (isFloat && canFloat) {
      const buf = new Float32Array(width * height * 4)
      gl.readPixels(0, 0, width, height, gl.RGBA, gl.FLOAT, buf)
      rgba8 = new Array(width * height * 4)
      for (let i = 0; i < buf.length; i++) {
        rgba8[i] = Math.max(0, Math.min(255, Math.round(buf[i] * 255)))
      }
    } else {
      const buf = new Uint8Array(width * height * 4)
      gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, buf)
      rgba8 = Array.from(buf)
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, null)
    gl.deleteFramebuffer(fbo)
    return { status: 'ok', width, height, pixels: rgba8 }
  }, { g: globals })
  if (result.status === 'error') throw new Error(`readback failed: ${result.error}`)
  // GL textures are bottom-left origin; flip vertically so the PNG is top-down (the
  // single Y-flip reconciliation point, mirrored by the Godot runner's save).
  const { width, height, pixels } = result
  const topDown = Buffer.alloc(width * height * 4)
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const src = ((height - 1 - y) * width + x) * 4
      const dst = (y * width + x) * 4
      topDown[dst] = pixels[src]
      topDown[dst + 1] = pixels[src + 1]
      topDown[dst + 2] = pixels[src + 2]
      topDown[dst + 3] = pixels[src + 3]
    }
  }
  return encodePng(width, height, topDown)
}

function parseArgs (argv) {
  const opts = { time: 0.25, size: 256, backend: 'webgl2', runSeconds: 0, sampleEvery: 5 }
  const pos = []
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a === '--time') opts.time = parseFloat(argv[++i])
    else if (a === '--size') opts.size = parseInt(argv[++i], 10)
    else if (a === '--backend') opts.backend = argv[++i]
    else if (a === '--run-seconds') opts.runSeconds = parseInt(argv[++i], 10)
    else if (a === '--sample-every') opts.sampleEvery = parseInt(argv[++i], 10)
    else pos.push(a)
  }
  opts.programPath = pos[0]
  opts.outDir = pos[1]
  return opts
}

// Decode the demo's data:image/png;base64 URI to a Buffer.
function dataUriToBuffer (uri) {
  const comma = uri.indexOf(',')
  return Buffer.from(uri.slice(comma + 1), 'base64')
}

async function main () {
  const opts = parseArgs(process.argv.slice(2))
  if (!opts.programPath || !opts.outDir) {
    nout('usage: node export-and-render.mjs <program.dsl> <outDir> ' +
      '[--time 0.25] [--size 256] [--backend webgl2|webgpu]\n')
    process.exit(2)
  }

  const dsl = readFileSync(opts.programPath, 'utf8')
  const programName = basename(opts.programPath).replace(/\.dsl$/, '')
  mkdirSync(opts.outDir, { recursive: true })

  // ---- 0. Route the program to the reference at the pin (legacy-route.mjs) --
  const route = await routeProgram(programName, dsl, REFERENCE_ROOT)
  const { exportGraph } = await import(pathToFileURL(EXPORT_GRAPH).href)
  let legacy = null
  let legacyRoot = null
  if (route.edition) {
    const release = legacyRelease(route.edition)
    legacyRoot = legacyReferenceRoot(REFERENCE_ROOT, release.noisemakerRevision)
    legacy = { release, ...(await loadLegacyEdition(REFERENCE_ROOT, legacyRoot, route.edition)) }
  }
  const routedDsl = route.source
  writeFileSync(join(opts.outDir, `${programName}.route.json`), JSON.stringify({
    kind: route.kind,
    edition: route.edition,
    ...(legacy && { release: legacy.release }),
    ...(route.migration && { migration: route.migration }),
    source: routedDsl
  }, null, 2) + '\n')
  nout(`[parity] route ${route.kind}${route.edition ? ` (shaders ${route.edition})` : ''}\n`)

  // ---- 1. Export the normalized graph JSON (no browser needed) -------------
  const graph = await exportGraph(routedDsl, legacy)
  const graphPath = join(opts.outDir, `${programName}.graph.json`)
  writeFileSync(graphPath, JSON.stringify(graph, null, 2) + '\n')
  nout(`[parity] wrote ${graphPath}\n`)

  // ---- 2. Render the golden frame via the Playwright harness ---------------
  // Configure the harness via SHADE_* env (read by BrowserSession.getConfig()).
  process.env.SHADE_VIEWER_ROOT = VIEWER_ROOT
  process.env.SHADE_VIEWER_PATH = VIEWER_PATH
  process.env.SHADE_EFFECTS_DIR = EFFECTS_DIR
  process.env.SHADE_GLOBALS_PREFIX = GLOBALS_PREFIX
  // The browser build the install step fetched must match the launch mode the
  // mint resolves here, so scripts/parity-summary applies the same default
  // (parity/shade-headless.mjs is the shared contract): windowed wherever a
  // window server exists, headless shell elsewhere. An explicit
  // SHADE_HEADLESS still wins.
  process.env.SHADE_HEADLESS = process.env.SHADE_HEADLESS ?? resolveShadeHeadless()

  const harness = await import(pathToFileURL(HARNESS).href)
  const { BrowserSession } = harness

  // The viewer server port comes from the ambient SHADE_VIEWER_PORT (set by
  // sandboxed hosts that only allow loopback 43117-43126). If that port is
  // already held by a leftover process from an earlier run in the same
  // sandbox, acquireServer fails with EADDRINUSE and the whole mint dies.
  // Retry once without the pin: acquireServer(0) then walks the fixed
  // fallback list 43117..43126 and binds the first free one.
  const pinnedViewerPort = process.env.SHADE_VIEWER_PORT
  // A viewer-server failure names itself: Node listen errors start with
  // "Error: listen ". Anything else (for example a chromium launch crash) is
  // not a port problem: retrying it on a different port cannot help, and on
  // hosts that deny ephemeral loopback binds the unpinned fallback dies with
  // a listen error that masks the real cause.
  const listenError = (err) => /(?:^|\n)Error: listen /.test(String(err))
  let session
  try {
    session = new BrowserSession({ backend: opts.backend })
    await session.setup()
  } catch (err) {
    if (pinnedViewerPort !== undefined && listenError(err)) {
      nout(`[parity] viewer port ${pinnedViewerPort} unavailable (${String(err).split('\n')[0]}), retrying on a free fallback port\n`)
      try { await session.teardown() } catch {}
      delete process.env.SHADE_VIEWER_PORT
      session = new BrowserSession({ backend: opts.backend })
      await session.setup()
    } else if (pinnedViewerPort !== undefined) {
      // The pinned port was listening; the browser itself failed. Retry once
      // on the same port: teardown releases the server even when the browser
      // never started, and a fresh launch is the only repair a port change
      // cannot provide. When the retry fails too, surface the page's own
      // console/errors from both attempts: a failed demo boot (for example a
      // missing WebGL2 context) shows up here, not in the Playwright timeout.
      nout(`[parity] browser setup failed on the pinned viewer port ${pinnedViewerPort} (${String(err).split('\n')[0]}), retrying once on the same port\n`)
      try { await session.teardown() } catch {}
      const dumpPageConsole = (s) => {
        const messages = ((s && s.consoleMessages) || [])
          .map((m) => `${m.type}: ${m.text}`).slice(0, 20)
        if (messages.length) {
          nout('[parity] page console during failed boot:\n' +
            messages.map((m) => '  ' + m).join('\n') + '\n')
        }
      }
      session = new BrowserSession({ backend: opts.backend })
      try {
        await session.setup()
      } catch (retryErr) {
        dumpPageConsole(session)
        throw retryErr
      }
    } else {
      // Surface the page's own console/errors: a failed demo boot (for example
      // a denied network fetch during startup) shows up here, not in the
      // Playwright timeout.
      const messages = ((session && session.consoleMessages) || [])
        .map((m) => `${m.type}: ${m.text}`).slice(0, 20)
      if (messages.length) {
        nout('[parity] page console during failed boot:\n' +
          messages.map((m) => '  ' + m).join('\n') + '\n')
      }
      throw err
    }
  }
  let pngBuffer
  let sampled = false
  // The harness's own waits run 120s, longer than a runner's engine-command
  // deadline: when the page boot or a render wait stalls there, the runner
  // records only a silent timeout with no trace. Bound the whole capture: on
  // expiry, name the page state (URL, console tail, pipeline presence) and
  // exit, so the failure carries its cause instead of the deadline.
  const watchdogMs = Number(process.env.SHADE_MINT_WATCHDOG_MS || 60000)
  const page = session.page
  const consoleTail = []
  page.on('console', (msg) => {
    consoleTail.push(`${msg.type()}: ${msg.text()}`)
    if (consoleTail.length > 20) consoleTail.shift()
  })
  const watchdog = setTimeout(async () => {
    let pipeline = '?'
    try { pipeline = String(await page.evaluate(() => !!window.__noisemakerRenderingPipeline)) } catch {}
    nout(`[parity] mint watchdog fired after ${watchdogMs}ms: url=${page.url()} pipeline=${pipeline}\n` +
      (consoleTail.length
        ? '[parity] page console tail:\n' + consoleTail.map((m) => '  ' + m).join('\n') + '\n'
        : '[parity] page console: empty\n'))
    process.exit(3)
  }, watchdogMs)
  try {
    await session.setBackend(opts.backend)
    const globals = session.globals

    await page.setViewportSize({ width: opts.size, height: opts.size })

    if (legacy) {
      // The 1.x edition's effects come from the legacy reference tree, served
      // under /__nm_legacy__/ on the viewer's origin, through the reference
      // renderer's host provider (canvas.js legacyShadersProvider), as a host
      // loads a pinned 1.x edition.
      await page.route('**/__nm_legacy__/**', async (routeRequest) => {
        const pathname = decodeURIComponent(new URL(routeRequest.request().url()).pathname)
        const rel = pathname.slice(pathname.indexOf('/__nm_legacy__/') + '/__nm_legacy__/'.length)
        const file = resolve(legacyRoot, rel)
        if (!file.startsWith(legacyRoot + '/') || !existsSync(file)) {
          await routeRequest.fulfill({ status: 404, body: 'Not found' })
          return
        }
        const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.json') ? 'application/json' : 'text/plain'
        await routeRequest.fulfill({ status: 200, contentType: type, body: readFileSync(file) })
      })
    }

    // Wait for the demo's initial pipeline + DSL editor to be ready (the demo
    // boots with a default effect; __noisemakerRenderingPipeline is set then).
    await page.waitForFunction(() => !!window.__noisemakerRenderingPipeline &&
      !!document.getElementById('dsl-editor') && !!document.getElementById('dsl-run-btn'),
    { timeout: STATUS_TIMEOUT })

    // Load OUR DSL via the editor + run button, then wait for the pipeline's
    // graph to actually SWAP to our program (graph.id change). Polling only the
    // status text races the default-effect "compiled" message and reads the
    // wrong surface (the bug that produced identical default goldens).
    const baselineId = await page.evaluate(() =>
      window.__noisemakerRenderingPipeline?.graph?.id ?? null)
    if (legacy) {
      await page.evaluate(async (manifestText) => {
        const manifest = JSON.parse(manifestText)
        const prefix = '/__nm_legacy__/shaders/effects'
        const renderer = window.__noisemakerCanvasRenderer
        if (!renderer) throw new Error('The viewer exposes no canvas renderer for the 1.x provider')
        renderer._legacyEditions?.clear?.()
        renderer._legacyShadersProvider = {
          '*': {
            manifest,
            loadEffect: async (id) => {
              const mod = await import(`${prefix}/${id}/definition.js`)
              const instance = typeof mod.default === 'function' ? new mod.default() : mod.default
              instance.shaders ??= {}
              for (const [program, stages] of Object.entries(manifest[id]?.glsl || {})) {
                const shader = instance.shaders[program] ??= {}
                const base = `${prefix}/${id}/glsl/${program}`
                const load = async (suffix) => {
                  const res = await fetch(base + suffix)
                  if (!res.ok) throw new Error(`Missing 1.x shader ${id}/${program}${suffix}`)
                  return res.text()
                }
                if (stages === 'combined') shader.glsl = await load('.glsl')
                else {
                  if (stages.v) shader.vertex = await load('.vert')
                  if (stages.f) shader.fragment = await load('.frag')
                }
              }
              return { instance }
            }
          }
        }
      }, readFileSync(join(legacyRoot, 'shaders', 'effects', 'manifest.json'), 'utf8'))
    }
    await page.evaluate((src) => {
      const editor = document.getElementById('dsl-editor')
      const runBtn = document.getElementById('dsl-run-btn')
      editor.value = src
      editor.dispatchEvent(new Event('input', { bubbles: true }))
      runBtn.click()
    }, routedDsl)
    await page.waitForFunction((base) => {
      const s = (document.getElementById('status')?.textContent || '').toLowerCase()
      if (s.includes('error') || s.includes('failed')) {
        throw new Error('DSL compile failed: ' + document.getElementById('status')?.textContent)
      }
      const p = window.__noisemakerRenderingPipeline
      if (!(p && p.graph && p.graph.id !== base && p.isCompiling === false)) return false
      if (!s.includes('compiled')) return false
      if (window.__nmStableId === p.graph.id) {
        window.__nmStableCount = (window.__nmStableCount || 0) + 1
      } else {
        window.__nmStableId = p.graph.id
        window.__nmStableCount = 0
      }
      return window.__nmStableCount >= 1
    }, baselineId, { timeout: STATUS_TIMEOUT })

    // Provenance check, not an assumption: a windowed browser on a GPU-less
    // host (or a launch that ignored the windowed request) still renders
    // WebGL2 through SwiftShader, and a SwiftShader golden invalidates the
    // comparison (parity/README.md). Probe the pipeline's own GL context and
    // fail the mint named instead of writing a software golden; a headless
    // shell mint is the documented software path on display-less hosts and
    // keeps its behavior. The probe runs before every capture path, so no
    // single-frame or timed golden is ever written from an unproven context.
    const glInfo = await page.evaluate(() => {
      const gl = window.__noisemakerRenderingPipeline?.backend?.gl ||
        document.createElement('canvas').getContext('webgl2')
      if (!gl) return null
      const ext = gl.getExtension('WEBGL_debug_renderer_info')
      const param = (name) => {
        try { return String(gl.getParameter(name) ?? '') } catch { return '' }
      }
      return {
        vendor: ext ? param(ext.UNMASKED_VENDOR_WEBGL) : param(gl.VENDOR),
        renderer: ext ? param(ext.UNMASKED_RENDERER_WEBGL) : param(gl.RENDERER),
      }
    })
    nout(`[parity] golden renderer: ${glInfo ? `${glInfo.vendor} / ${glInfo.renderer}` : 'unknown'} (SHADE_HEADLESS=${process.env.SHADE_HEADLESS})\n`)
    const swiftViolation = swiftShaderViolation(process.env.SHADE_HEADLESS, glInfo?.renderer)
    if (swiftViolation) throw new Error(swiftViolation)

    // PAUSE FIRST so the demo's requestAnimationFrame loop stops re-syncing the
    // canvas to its (small, letterboxed) layout size — that auto-resize is what
    // intermittently reverted our resize to ~90px.
    await page.evaluate(() => {
      if (window.__noisemakerSetPaused) window.__noisemakerSetPaused(true)
      window.__nmAsyncInitErrors = []
      const reportError = console.error
      console.error = function (...args) {
        if (String(args[0]).startsWith('[Pipeline] asyncInit error for ')) {
          window.__nmAsyncInitErrors.push(String(args[0]))
        }
        return reportError.apply(this, args)
      }
    })
    // Resize the render surface to the requested square (canvas backing + CSS + the
    // pipeline's own surfaces) so the readback is deterministic and matches Unity.
    //
    // The demo recomputes a (small, letterboxed) square canvas size from the
    // container layout inside a `resize`-event handler (demo/shaders/index.html
    // computeCanvasSize/handleResize). page.setViewportSize() dispatches that
    // `resize` event asynchronously, so its handler can fire AFTER this block and
    // revert canvas.width/height (and thus the pipeline surfaces) back to ~90px —
    // a race that intermittently produced 90x90 goldens. To make the resize
    // deterministic we PIN the canvas width/height setters to our target before
    // resizing, so any late layout-driven write is a no-op, then we poll until the
    // o0 surface texture is stably at the requested size before rendering.
    await page.evaluate((size) => {
      const r = window.__noisemakerCanvasRenderer
      const p = window.__noisemakerRenderingPipeline
      const canvas = r && r.canvas
      if (canvas) {
        // Pin width/height: the real backing store is set to `size`; any later
        // assignment (e.g. the demo's handleResize) is swallowed. configurable so
        // this is reversible and overrides the renderer's own interceptor.
        const pin = (prop) => {
          Object.defineProperty(canvas, prop, {
            configurable: true,
            enumerable: true,
            get () { return size },
            set () { /* locked to `size` for deterministic capture */ }
          })
        }
        // Set the true backing store first via the prototype setter, then lock.
        const proto = Object.getPrototypeOf(canvas)
        const wd = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'width')
        const hd = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'height')
        if (wd && wd.set) wd.set.call(canvas, size)
        if (hd && hd.set) hd.set.call(canvas, size)
        void proto
        pin('width'); pin('height')
        if (canvas.style) { canvas.style.width = size + 'px'; canvas.style.height = size + 'px' }
      }
      if (p && typeof p.resize === 'function') p.resize(size, size)
    }, opts.size)

    // Poll until the presented o0 surface texture is stably at the requested size.
    // This drains any pending layout `resize` event and re-asserts the pipeline
    // size, guaranteeing the readback below sees a `size`x`size` surface.
    // NOTE: Playwright's signature is waitForFunction(fn, arg, options) — the
    // single page-function ARG comes BEFORE the options object.
    await page.waitForFunction((size) => {
      const p = window.__noisemakerRenderingPipeline
      if (!p || typeof p.resize !== 'function') return false
      const surf = p.surfaces && p.surfaces.get(p.graph?.renderSurface || 'o0')
      const info = surf && p.backend?.textures?.get(surf.read)
      if (!info) return false
      if (info.width !== size || info.height !== size) {
        // Re-assert (cheap no-op when already correct) and keep waiting.
        p.resize(size, size)
        return false
      }
      return true
    }, opts.size, { timeout: STATUS_TIMEOUT })

    if (opts.runSeconds === 0) {
      await page.evaluate((time) => {
        if (window.__noisemakerSetPausedTime) window.__noisemakerSetPausedTime(time)
      }, opts.time)

      // ROOT-CAUSE FIX: the demo's CanvasRenderer owns an always-on
      // requestAnimationFrame loop (shaders/src/renderer/canvas.js
      // _renderLoop/start()/stop()). The ordinary DSL-swap compile path sets
      // pipeline.isCompiling while programs are rebuilt, but does not stop the
      // renderer. pipeline.render() no-ops only while isCompiling is true; as
      // soon as compilation finishes, the still-running RAF loop resumes real
      // render calls until this harness's asynchronous pause reaches the page.
      // That CDP-latency window is load-dependent: direct pre-fix double mints
      // of convolutionFeedback observed different goldens even though both
      // used the same DSL, graph, size, pinned time, and official 8 frames.
      // The reference's deterministic renderer tests avoid the race by driving
      // renderer.render(t) directly without ever calling renderer.start().
      //
      // Resizing recreates external textures. Repaint text through the demo's
      // existing control path after the final resize so its golden has glyphs.
      if (graph.passes.some(pass => pass.func === 'text')) {
        await page.evaluate(() => {
          const input = document.querySelector('.control-group[data-param-key="text"] textarea')
          if (!input) throw new Error('text control unavailable after resize')
          input.dispatchEvent(new Event('input', { bubbles: true }))
        })
      }
      // Keep the text canvas while clearing prior frame state. The reference
      // draws fibers, scratches and strayHair in their shaders, so text is the
      // only external overlay.
      const overlayBindings = graph.passes
        .filter(pass => pass.func === 'text' && pass.inputs?.textTex)
        .map(pass => ({ id: pass.inputs.textTex, uniform: 'textTex' }))
      const overlayTextureIds = overlayBindings.map(binding => binding.id)
      const reset = await page.evaluate(resetReferenceState, overlayTextureIds)
      if (reset.error) throw new Error(`state reset failed: ${reset.error}`)
      nout(`[parity] reset ${reset.textureCount} textures and ${reset.normalizedSurfaces.length} ping-pong surfaces before the 8-frame protocol\n`)
      if (overlayTextureIds.length && opts.backend === 'webgl2') {
        const overlays = await page.evaluate(ids => {
          const backend = window.__noisemakerRenderingPipeline?.backend
          const gl = backend?.gl
          if (!gl) throw new Error('external overlay readback requires WebGL2')
          const previous = gl.getParameter(gl.FRAMEBUFFER_BINDING)
          const fbo = gl.createFramebuffer()
          const result = []
          try {
            for (const id of ids) {
              const texture = backend.textures?.get(id)
              if (!texture?.handle) throw new Error(`missing external overlay ${id}`)
              gl.bindFramebuffer(gl.FRAMEBUFFER, fbo)
              gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0,
                gl.TEXTURE_2D, texture.handle, 0)
              if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
                throw new Error(`incomplete external overlay ${id}`)
              }
              const pixels = new Uint8Array(texture.width * texture.height * 4)
              gl.readPixels(0, 0, texture.width, texture.height, gl.RGBA,
                gl.UNSIGNED_BYTE, pixels)
              result.push({ id, width: texture.width, height: texture.height,
                pixels: Array.from(pixels) })
            }
          } finally {
            gl.bindFramebuffer(gl.FRAMEBUFFER, previous)
            gl.deleteFramebuffer(fbo)
          }
          return result
        }, overlayTextureIds)
        for (let index = 0; index < overlays.length; index++) {
          const overlay = overlays[index]
          const path = join(opts.outDir,
            `${programName}.external.${overlayBindings[index].uniform}.${index}.png`)
          // readPixels row zero is the GL bottom row. Preserve that byte order;
          // the Godot uploader consumes this PNG without another Y flip.
          writeFileSync(path, encodePng(overlay.width, overlay.height, Buffer.from(overlay.pixels)))
          nout(`[parity] wrote ${path}\n`)
        }
      }
    }

    if (graph.passes.some(pass => pass.func === 'meshRender')) {
      const mesh = await page.evaluate(() => {
        const backend = window.__noisemakerRenderingPipeline?.backend
        if (typeof backend?.uploadMeshData !== 'function') return { success: false }
        return backend.uploadMeshData(
          'mesh0',
          new Float32Array([
            -0.6, -0.5, 0, 1,
             0.6, -0.5, 0, 1,
             0.0,  0.6, 0, 1
          ]),
          new Float32Array([0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0]),
          new Float32Array(12),
          3, 1, 3
        )
      })
      if (!mesh.success || mesh.vertexCount !== 3) throw new Error('mesh fixture upload failed')
      nout('[parity] uploaded mesh0 triangle fixture (3 vertices)\n')
    }

    if (graph.passes.some(pass => pass.func === 'scope')) {
      const audio = await page.evaluate(() => {
        const pipeline = window.__noisemakerRenderingPipeline
        if (typeof pipeline?.setAudioState !== 'function') return false
        const waveform = new Float32Array(128)
        waveform.fill(0.5)
        pipeline.setAudioState({ waveform, spectrum: new Float32Array(128) })
        return true
      })
      if (!audio) throw new Error('silent waveform fixture failed')
      nout('[parity] supplied silent waveform fixture (128 samples)\n')
    }

    if (programName === 'media') {
      const mediaPasses = graph.passes
        .filter(pass => pass.func === 'media')
        .map(pass => ({ id: pass.id, textureId: pass.inputs?.imageTex, imageSize: pass.uniforms?.imageSize }))
      const uploaded = await page.evaluate((passes) => {
        const renderer = window.__noisemakerCanvasRenderer
        const runtimePasses = window.__noisemakerRenderingPipeline?.graph?.passes
        if (typeof renderer?.updateTextureFromSource !== 'function') return false
        if (!runtimePasses) return false
        const canvas = document.createElement('canvas')
        canvas.width = canvas.height = 64
        const ctx = canvas.getContext('2d')
        if (!ctx) return false
        const image = ctx.createImageData(64, 64)
        for (let y = 0; y < 64; y++) {
          for (let x = 0; x < 64; x++) {
            const i = (y * 64 + x) * 4
            image.data[i] = x * 4
            image.data[i + 1] = y * 4
            image.data[i + 2] = (x ^ y) * 4
            image.data[i + 3] = 255
          }
        }
        ctx.putImageData(image, 0, 0)
        return passes.every(pass => {
          const runtimePass = runtimePasses.find(item => item.id === pass.id)
          if (!runtimePass || !pass.textureId || !Array.isArray(pass.imageSize)) return false
          runtimePass.uniforms.imageSize = pass.imageSize
          const result = renderer.updateTextureFromSource(pass.textureId, canvas)
          return result.width === 64 && result.height === 64
        })
      }, mediaPasses)
      if (!mediaPasses.length || !uploaded) throw new Error('media fixture upload failed')
      nout(`[parity] uploaded media image fixture to ${mediaPasses.map(pass => pass.textureId).join(', ')}\n`)
    }

    // ---- 3. Render + capture: one pinned frame, or timed samples for statefuls.
    if (opts.runSeconds > 0) {
      // Timed-sampling mode (fluid/feedback sims): step total_frames at 1/600
      // normalized dt (one 60fps frame in the 10s loop), driving pipeline.render(t)
      // DIRECTLY (NO setPausedTime — let lastTime advance so deltaTime>0 and the sim
      // EVOLVES), capturing every sample_every seconds to <name>.golden.t<sec>.png.
      const everyFrames = opts.sampleEvery * 60
      const totalFrames = opts.runSeconds * 60
      const numSamples = Math.max(1, Math.floor(totalFrames / everyFrames))
      // Godot samples from fresh simulation state on a reset clock; clear the
      // reference's simulation textures and clock the same way.
      await page.evaluate(() => window.__noisemakerRenderingPipeline?.resetSimulation?.())
      for (let s = 0; s < numSamples; s++) {
        await page.evaluate(({ everyFrames, startFrame }) => {
          const p = window.__noisemakerRenderingPipeline
          for (let i = 0; i < everyFrames; i++) {
            const t = ((startFrame + i + 1) / 600) % 1.0
            if (p && p.render) p.render(t)
          }
        }, { everyFrames, startFrame: s * everyFrames })
        await expectSimulationSteps(page, (s + 1) * everyFrames)
        const buf = await capture(page, globals)
        const sec = (s + 1) * opts.sampleEvery
        const sp = join(opts.outDir, `${programName}.golden.t${sec}.png`)
        writeFileSync(sp, buf)
        nout(`[parity] wrote ${sp}\n`)
      }
      sampled = true
    } else {
      // Pin the normalized frame time, then render 8 deterministic frames by driving
      // the PIPELINE directly (the CanvasRenderer re-syncs canvas size per frame and
      // can revert the resize; pipeline.render does the GPU work the readback reads).
      await page.evaluate(({ time, frames }) => {
        const p = window.__noisemakerRenderingPipeline
        const r = window.__noisemakerCanvasRenderer
        for (let i = 0; i < frames; i++) {
          if (p && p.render) p.render(time)
          else if (r && r.render) r.render(time)
        }
      }, { time: opts.time, frames: 8 })
      await expectSimulationSteps(page, 1)
      pngBuffer = await capture(page, globals)
    }

    const consoleErrors = session.getConsoleMessages().map(m => m.text)
    if (consoleErrors.length) {
      nout(`[parity] console messages during render:\n  ${consoleErrors.join('\n  ')}\n`)
    }
  } finally {
    clearTimeout(watchdog)
    await session.teardown()
  }

  if (!sampled) {
    const pngPath = join(opts.outDir, `${programName}.golden.png`)
    writeFileSync(pngPath, pngBuffer)
    nout(`[parity] wrote ${pngPath} (${opts.size}x${opts.size}, time=${opts.time}, backend=${opts.backend})\n`)
  }
}

main().catch(err => {
  nout(`[parity] FAILED: ${err?.stack || err?.message || JSON.stringify(err)}\n`)
  process.exit(1)
})
