#version 450
// points/heightGrid program agent — ported from glsl/agent.glsl. No-layout effect: params and engine globals are injected as #defines;
// bool params arrive as floats, int params via int().
layout(set = 0, binding = 1) uniform sampler2D xyzTex;
layout(set = 0, binding = 2) uniform sampler2D velTex;
layout(set = 0, binding = 3) uniform sampler2D heightTex;
layout(set = 0, binding = 4) uniform sampler2D diffuseTex;
layout(location = 0) in vec2 v_uv;

layout(location = 0) out vec4 outXYZ;
layout(location = 1) out vec4 outVel;
layout(location = 2) out vec4 outRGBA;

void main() {
    ivec2 coord = ivec2(gl_FragCoord.xy);
    ivec2 stateDims = textureSize(xyzTex, 0);
    // pointsEmit allocates a square state texture: one grid vertex per slot.
    vec2 uv = (vec2(coord) + 0.5) / vec2(stateDims);
    vec3 heightColor = texture(heightTex, uv).rgb;
    float elevation = dot(heightColor, vec3(0.2126, 0.7152, 0.0722));
    float gridDepth = gridScale * aspectInv;
    // XZ ground plane, Y elevation. These are world coordinates, not UVs.
    // The image's top row lies at -Z, so a view from above along -Y with
    // screen right on +X shows the image as authored, not mirrored.
    outXYZ = vec4((uv.x - 0.5) * gridScale,
        elevation * heightScale + heightOffset,
        (0.5 - uv.y) * gridDepth, 1.0);
    outVel = vec4(0.0, 0.0, 0.0, texelFetch(velTex, coord, 0).w);
    // The state texture is rgba8, and a render target's float-to-unorm8
    // rounding of the 127.5 halfway value differs per driver (measured 128 on
    // SwiftShader, 127 on ANGLE D3D11). Quantize to the state grid here with
    // the deterministic round-half-up idiom, so every driver stores the same
    // byte and the sampled 8-bit value round-trips exactly.
    outRGBA = floor(texture(diffuseTex, uv) * 255.0 + 0.5) / 255.0;
}
