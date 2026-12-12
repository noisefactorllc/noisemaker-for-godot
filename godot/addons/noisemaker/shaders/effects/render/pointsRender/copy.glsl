#version 450
// render/pointsRender — program "copy" (blit trail to itself for ping-pong correction:
// synchronises both double-buffers so the additive deposit accumulates onto the faded
// trail regardless of which physical buffer it targets). Ported from glsl/copy.glsl.
// No-layout effect: params and engine globals are injected as #defines.
// Input: sourceTex=1. gl_FragCoord top-left — NO Y-flip.
layout(set = 0, binding = 1) uniform sampler2D sourceTex;
layout(location = 0) out vec4 fragColor;
layout(location = 0) in vec2 v_uv;

void main() {
	vec2 uv = gl_FragCoord.xy / resolution;
	fragColor = texture(sourceTex, uv);
}
