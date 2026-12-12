#version 450
// render/pointsBillboardRender — program "depthKeys" (emit one [depth, originalIndex] key
// per agent slot, back-to-front). Ported from glsl/depthKeys.glsl. Two pass clones select
// the world position differently: VIEW_MODE 1 (ortho) recenters a 2D system at the origin
// before rotating; VIEW_MODE 2 (perspective) rotates the raw position as-is. Feeds the
// depthMerge bitonic-style merge sort. Only runs when blendMode==1 (alpha) and viewMode!=0.
//
// No-layout effect: params, engine globals and the program camera's view globals are
// injected as #defines. rotation arrives in radians: the backend converts the
// parameter's degrees. Sampler: xyzTex=1.
layout(set = 0, binding = 1) uniform sampler2D xyzTex;

layout(location = 0) out vec4 fragColor;

// Rotate about X, then Y, then Z (R = Rz * Ry * Rx), angles in radians.
vec3 rotateXYZ(vec3 p, vec3 a) {
	p = vec3(p.x, p.y * cos(a.x) - p.z * sin(a.x), p.y * sin(a.x) + p.z * cos(a.x));
	p = vec3(p.x * cos(a.y) + p.z * sin(a.y), p.y, -p.x * sin(a.y) + p.z * cos(a.y));
	return vec3(p.x * cos(a.z) - p.y * sin(a.z), p.x * sin(a.z) + p.y * cos(a.z), p.z);
}

void main() {
	ivec2 coord = ivec2(gl_FragCoord.xy);
	ivec2 dims = textureSize(xyzTex, 0);
	vec4 pos = texelFetch(xyzTex, coord, 0);
	vec3 p = pos.xyz;
	if (VIEW_MODE == 1 && abs(p.z) < 1.0 && p.x >= 0.0 && p.x <= 1.0 && p.y >= 0.0 && p.y <= 1.0) {
		p.xy -= 0.5;
		p.z = 0.0;
	}
	// The deposit's own transform: content to world, then into the view.
	vec3 world = rotateXYZ(p / 40.0, rotation) + translation;
	// The camera looks down its view -Z, so ascending view z gives
	// back-to-front draw order. Original slot breaks ties and retains
	// per-particle identity.
	float depth = (viewMatrix * vec4(world, 1.0)).z;
	// A non-finite key breaks the merge ordering and can duplicate valid IDs.
	float key = pos.w >= 0.5 && abs(depth) <= 3.402823466e38 ? depth : 3.402823466e38;
	fragColor = vec4(key, float(coord.y * dims.x + coord.x), 0.0, 1.0);
}
