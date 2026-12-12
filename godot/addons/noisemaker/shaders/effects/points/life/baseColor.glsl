#version 450
// points/life program baseColor — ported from glsl/baseColor.glsl.
// Particle Life base-color pass: preserve each live particle's birth color across frames
// so diffuseTex or useTypeColor overrides can restore it without exceeding 4 MRT draw buffers.
layout(set = 0, binding = 1) uniform sampler2D xyzTex;
layout(set = 0, binding = 2) uniform sampler2D rgbaTex;
layout(set = 0, binding = 3) uniform sampler2D baseColorTex;
layout(location = 0) in vec2 v_uv;
layout(location = 0) out vec4 fragColor;

// The agent's color without an override. baseColorTex keeps it (alpha > 0)
// across frames while alive. pointsEmit marks a freshly spawned agent with
// xyz.w > 1.5 so respawns take the new birth color without comparing rgba
// against inputTex.
vec4 baseColor(ivec2 coord, vec4 rgba, float alive) {
    if (alive > 1.5) return rgba;
    vec4 kept = texelFetch(baseColorTex, coord, 0);
    return kept.a == 0.0 ? rgba : kept;
}

void main() {
    ivec2 coord = ivec2(gl_FragCoord.xy);
    vec4 xyz = texelFetch(xyzTex, coord, 0);
    if (xyz.w < 0.5) {
        fragColor = vec4(0.0);
        return;
    }
    vec4 rgba = texelFetch(rgbaTex, coord, 0);
    vec4 base = baseColor(coord, rgba, xyz.w);
    fragColor = vec4(base.rgb, max(base.a, 1.0 / 255.0));
}
