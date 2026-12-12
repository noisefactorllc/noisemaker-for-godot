#version 450
// points/flow — program "passthrough" (forward the chained input while the agent pass
// updates state). Ported from glsl/passthrough.glsl.
// No-layout effect: params and engine globals are injected as #defines.
// Input: inputTex=1. gl_FragCoord top-left — NO Y-flip.
layout(set = 0, binding = 1) uniform sampler2D inputTex;
layout(location = 0) out vec4 fragColor;
layout(location = 0) in vec2 v_uv;

void main() {
	vec2 uv = gl_FragCoord.xy / resolution;
	fragColor = texture(inputTex, uv);
}
