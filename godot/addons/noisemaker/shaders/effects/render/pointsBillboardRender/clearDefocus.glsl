#version 450
// render/pointsBillboardRender — program "clearDefocus" (clear the defocus accumulation
// target to a flat value before the additive-mode deposit passes write into it). Ported
// from glsl/clearDefocus.glsl. Only runs for blendMode==0 (additive); skipped whenever
// aperture is 0 or viewMode is flat.
//
// No-layout effect: params and engine globals are injected as #defines; int params via int().
// clearValue is a pass-level uniform.

layout(location = 0) out vec4 fragColor;

void main() {
	fragColor = vec4(clearValue);
}
