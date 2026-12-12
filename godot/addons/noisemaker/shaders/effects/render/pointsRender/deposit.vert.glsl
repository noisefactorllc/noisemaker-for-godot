#version 450
// render/pointsRender — program "deposit" VERTEX stage (scatter agents to the trail as
// point primitives). Ported from glsl/deposit.vert. Drawn procedurally: one vertex per
// agent, gl_VertexIndex (Vulkan's gl_VertexID) indexes the stateSize² agent grid; each
// vertex fetches its agent's position+color from the state textures and emits a 1px point
// at the agent's clip position. Dead/density-culled agents are pushed off-screen.
//
// No-layout effect: params, engine globals and the program camera's view globals
// (viewMatrix, projectionMatrix, viewTanHalfFov, viewOrthoHeight) are injected as
// #defines. rotation arrives in radians: the backend converts the parameter's degrees.
// The reference's `aspect` global is aspectRatio here. Samplers: xyzTex=1, rgbaTex=2.
// Clip-space write is self-consistent with the fullscreen passes' gl_FragCoord reads in
// Vulkan; the single global present-flip reconciles to golden.
//
// viewMode is a compile-time define: the definition clones this program per viewMode into
// deposit_0/1/2, each carrying `defines: {VIEW_MODE: n}`, which the backend injects.
// The state grid's side is `stateDim`: `stateSize` is the injected param.

layout(set = 0, binding = 1) uniform sampler2D xyzTex;
layout(set = 0, binding = 2) uniform sampler2D rgbaTex;

layout(location = 0) out vec4 vColor;

// Rotate about X, then Y, then Z (R = Rz * Ry * Rx), angles in radians.
vec3 rotateXYZ(vec3 p, vec3 a) {
	p = vec3(p.x, p.y * cos(a.x) - p.z * sin(a.x), p.y * sin(a.x) + p.z * cos(a.x));
	p = vec3(p.x * cos(a.y) + p.z * sin(a.y), p.y, -p.x * sin(a.y) + p.z * cos(a.y));
	return vec3(p.x * cos(a.z) - p.y * sin(a.z), p.x * sin(a.z) + p.y * cos(a.z), p.z);
}

// A point of the full image, in normalized device coordinates, as this
// target's clip position. The program camera's projection maps the plane at
// view depth 1 onto the full image, so the result carries a tile's
// sub-frustum. Depth is 0: particles write none, and clip by their own distances.
vec4 imageToClip(vec2 ndc) {
	vec4 clip = projectionMatrix * vec4(ndc.x * aspectRatio * viewTanHalfFov, ndc.y * viewTanHalfFov, -1.0, 1.0);
	return vec4(clip.xy, 0.0, clip.w);
}

void main() {
	// Get state size from xyz texture dimensions (inherited from pointsEmit)
	ivec2 texSize = textureSize(xyzTex, 0);
	int stateDim = texSize.x;
	int totalAgents = stateDim * stateDim;

	// Cull vertices beyond texture size
	if (gl_VertexIndex >= totalAgents) {
		gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
		gl_PointSize = 0.0;
		vColor = vec4(0.0);
		return;
	}

	// Density-based culling — reference formula, VERBATIM (fract(pid*GR)). The
	// golden minted by the reference harness uses exactly this expression, so the
	// port must too: the hi/lo "exact" split previously used here computed a
	// slightly DIFFERENT random (the f32 product fract is not associative), which
	// flips agents across the cull threshold vs the golden. Known large-stateSize
	// hazard (~1M agents: raw product exceeds float32 fractional precision, step
	// ~0.06 near 6.5e5, ~16 fract buckets) is a reference-inherited property,
	// not a port deviation.
	float cullThreshold = density / 100.0;
	float particleRandom = fract(float(gl_VertexIndex) * 0.618033988749895);
	if (particleRandom > cullThreshold) {
		// Cull this particle by placing it off-screen
		gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
		gl_PointSize = 0.0;
		vColor = vec4(0.0);
		return;
	}

	// Calculate UV for this agent
	int x = gl_VertexIndex % stateDim;
	int y = gl_VertexIndex / stateDim;

	// Read agent position and color
	vec4 pos = texelFetch(xyzTex, ivec2(x, y), 0);
	vec4 col = texelFetch(rgbaTex, ivec2(x, y), 0);

	// Check if agent is alive (pos.w >= 0.5 means alive)
	if (pos.w < 0.5) {
		gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
		gl_PointSize = 0.0;
		vColor = vec4(0.0);
		return;
	}

	vec2 ndc;

	if (VIEW_MODE == 0) {
		// 2D mode: positions are normalized 0..1 across the full image
		ndc = pos.xy * 2.0 - 1.0;
	} else {
		vec3 p = pos.xyz;

		// Detect if this is a 2D system (coords in 0-1) or 3D attractor (coords ±40)
		// 2D systems have Z near 0 and XY in 0-1 range
		bool is2DSystem = VIEW_MODE == 1 && abs(p.z) < 1.0 && p.x >= 0.0 && p.x <= 1.0 && p.y >= 0.0 && p.y <= 1.0;

		if (is2DSystem) {
			// Center 2D coords around origin: 0-1 -> -0.5 to 0.5
			p.xy = p.xy - 0.5;
			p.z = 0.0;
		}

		// Content to world: agent units over 40, rotated about the content's
		// centre, then moved. Then into the program camera's view.
		vec3 world = rotateXYZ(p / 40.0, rotation) + translation;
		vec3 v = (viewMatrix * vec4(world, 1.0)).xyz;

		if (VIEW_MODE == 2) {
			// Perspective: cull at a view depth of 0.0025 world units, with no far plane.
			float depth = -v.z;
			if (depth <= 0.0025) {
				gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
				gl_PointSize = 0.0;
				vColor = vec4(0.0);
				return;
			}
			ndc = v.xy / (depth * viewTanHalfFov * vec2(aspectRatio, 1.0));
		} else {
			// Orthographic: aspect-correct, with the camera's height and no
			// near or far plane. A 2D system projects at 140 times its view
			// position, the close-up view it has always had.
			vec2 viewXY = is2DSystem ? v.xy * 140.0 : v.xy;
			ndc = 2.0 * viewXY / (viewOrthoHeight * vec2(aspectRatio, 1.0));
		}
		ndc *= zoom;
	}

	gl_Position = imageToClip(ndc);
	gl_PointSize = 1.0;
	vColor = vec4(col.rgb, col.a);
}
