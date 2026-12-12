#version 450
// render/pointsRender — program "diffuse" (decay the persistent trail each frame).
// Ported from glsl/diffuse.glsl. intensity=100 means no decay, 0 means instant fade.
// No-layout effect: params and engine globals are injected as #defines.
// Input: trailTex=1. gl_FragCoord top-left — NO Y-flip.
layout(set = 0, binding = 1) uniform sampler2D trailTex;
layout(location = 0) out vec4 fragColor;
layout(location = 0) in vec2 v_uv;

void main() {
	vec2 uv = gl_FragCoord.xy / resolution;

	// Sample the trail texture directly (no blur)
	vec4 trailColor = texture(trailTex, uv);

	// Apply intensity decay (persistence) - faithfully matches flow implementation
	float decay = clamp(intensity / 100.0, 0.0, 1.0);
	fragColor = clamp(trailColor * decay, 0.0, 1.0);
}
