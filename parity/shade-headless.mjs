// SHADE_HEADLESS decides which Chromium build the golden mint drives: the
// headless shell renders WebGL2 with SwiftShader (a CPU rasterizer), and a
// SwiftShader golden invalidates the comparison (parity/README.md, "Mint
// goldens on the GPU"). This module holds the two decisions that
// parity/export-and-render.mjs and scripts/parity-summary must agree on, so
// the installed browser build always matches the mint's launch mode.

// SHADE_HEADLESS value that launches a windowed browser (GPU rendering).
export const SHADE_WINDOWED = '0'
// SHADE_HEADLESS value that launches the headless shell (SwiftShader).
export const SHADE_HEADLESS_SHELL = '1'

// Maps any SHADE_HEADLESS value onto the two launch modes: '0' and 'false'
// (case-insensitive) are windowed, every other value is the headless shell.
export function normalizeShadeHeadless (value) {
  return /^(0|false)$/i.test(String(value)) ? SHADE_WINDOWED : SHADE_HEADLESS_SHELL
}

// Resolves SHADE_HEADLESS when the environment leaves it unset: windowed
// wherever a window server exists (macOS and Windows sessions always have
// one; Linux needs DISPLAY or WAYLAND_DISPLAY), headless shell elsewhere.
// An explicit non-empty SHADE_HEADLESS value always wins.
export function resolveShadeHeadless (env = process.env, platform = process.platform) {
  const explicit = env.SHADE_HEADLESS
  if (explicit !== undefined && explicit !== '') return normalizeShadeHeadless(explicit)
  if (platform === 'darwin' || platform === 'win32') return SHADE_WINDOWED
  if (env.DISPLAY || env.WAYLAND_DISPLAY) return SHADE_WINDOWED
  return SHADE_HEADLESS_SHELL
}

// Returns the mint's failure reason when the probed WebGL2 renderer is the
// SwiftShader software rasterizer while the mint is set to launch a windowed
// browser, or null when the golden may proceed. A windowed launch that still
// reports SwiftShader means the host has no usable GPU: the mint must fail
// named instead of writing a SwiftShader golden. A headless-shell mint is
// the documented software path on display-less hosts and never trips this
// guard. A windowed mint requires renderer evidence: without a renderer
// string there is no proof of GPU provenance, so it fails named too.
export function swiftShaderViolation (headlessValue, rendererString) {
  const mode = normalizeShadeHeadless(headlessValue ?? SHADE_HEADLESS_SHELL)
  if (mode === SHADE_HEADLESS_SHELL) return null
  const renderer = String(rendererString ?? '').trim()
  if (!renderer) {
    return 'the golden browser reported no WebGL2 renderer; a windowed mint must ' +
      'prove it renders on the GPU (parity/README.md). Repair the host GPU or ' +
      'driver, or set SHADE_HEADLESS=1 explicitly to mint on the software ' +
      'rasterizer.'
  }
  if (!/swiftshader/i.test(renderer)) return null
  return 'the golden browser reports SwiftShader; a windowed mint must render on the ' +
    'GPU (parity/README.md). Repair the host GPU or driver, or set SHADE_HEADLESS=1 ' +
    'explicitly to mint on the software rasterizer.'
}
