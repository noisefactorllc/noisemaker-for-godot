# iso_ray_probe.gd — windowed GPU parity probe for the continuous isosurface
# trace in landscape.glsl (render/renderLandscape3d).
#
# Extract the atlas helpers and traceIsosurface from the live shader and pinned
# reference, march identical rays through identical volumes, and compare hit
# positions and distances. The separate voxel branch uses the reference
# divRound, pin and pin3 helpers; its grazing-pixel regression lives in
# test_port_behavior_live.py.
extends SceneTree

const SHADER_PATH := "res://addons/noisemaker/shaders/effects/render/renderLandscape3d/landscape.glsl"
const REFERENCE_RELPATH := "shaders/effects/render/renderLandscape3d/glsl/landscape.glsl"
const VOLUME_SIZE := 8
const CASE_COUNT := 64
const DENSITY_THRESHOLD := 0.45

# Extraction order equals definition order in both files, so every helper is
# defined before its first use inside the emitted fragment source.
const CHAIN := [
	# The rounding helpers the trace calls, in definition order.
	"pin", "pin3", "pin4", "productError", "divRound",
	"sampleAtlasTexel", "interpolateAtlas", "atlasCoords", "sampleAtlasCoords",
	"sampleAtlas", "isSolid", "traceIsosurface", "isosurfaceNormal",
]
# The pin helpers clamp against a bound read from `resolution`, a uniform, so the
# compiler keeps each rounded product. Any positive width keeps that bound finite.
const RESOLUTION := Vector2(1024.0, 1024.0)

const PREFIX := "NM_ISO_RAY_PROBE"


func _fail(message: String) -> void:
	printerr(PREFIX + ": " + message)


func _extract_function(src: String, fn_name: String) -> String:
	var regex := RegEx.new()
	regex.compile("(?m)^[A-Za-z_][A-Za-z0-9_<> ]*[ \\*]" + fn_name + "\\s*\\(")
	var match := regex.search(src)
	if match == null:
		return ""
	var start := match.get_start()
	var open := src.find("{", match.get_end())
	if open < 0:
		return ""
	var depth := 0
	var idx := open
	while idx < src.length():
		var ch := src[idx]
		if ch == "{":
			depth += 1
		elif ch == "}":
			depth -= 1
			if depth == 0:
				return src.substr(start, idx - start + 1)
		idx += 1
	return ""


func _extract_chain(src: String, tag: String) -> String:
	var parts := PackedStringArray()
	for fn_name in CHAIN:
		var body := _extract_function(src, fn_name)
		if body == "":
			printerr(PREFIX + ": function " + fn_name + " not found")
			return ""
		# Word-boundary rename so both variants can live in one program. The
		# type names AtlasCoords and IsoHit differ in case and stay untouched.
		for fn2 in CHAIN:
			var regex := RegEx.new()
			regex.compile("\\b" + fn2 + "\\b")
			body = regex.sub(body, fn2 + tag, true)
		parts.append(body)
	return "\n".join(parts)


func _make_tex(rd: RenderingDevice, w: int, h: int, usage: int, data: PackedByteArray, fmt: int) -> RID:
	var tex_fmt := RDTextureFormat.new()
	tex_fmt.width = w
	tex_fmt.height = h
	tex_fmt.format = fmt
	tex_fmt.usage_bits = usage
	var view := RDTextureView.new()
	if data.is_empty():
		data.resize(w * h * 4 * 4)
	return rd.texture_create(tex_fmt, view, [data])


func _init() -> void:
	var rd := RenderingServer.create_local_rendering_device()
	if rd == null:
		_fail("RD_NULL: RenderingDevice unavailable (run non-headless, with a window)")
		quit(1)
		return
	# Every RID created below lands here so each exit path can free the GPU
	# resources explicitly before the device goes away.
	var trash: Array[RID] = []
	var reference_root := OS.get_environment("NM_REFERENCE_ROOT")
	if reference_root.is_empty():
		_fail("NM_REFERENCE_ROOT is not set; the pinned reference implementation is required")
		rd.free()
		quit(1)
		return
	var reference_path := reference_root.path_join(REFERENCE_RELPATH)
	if not FileAccess.file_exists(reference_path):
		_fail("pinned reference shader not found: " + reference_path)
		rd.free()
		quit(1)
		return
	var live_src := FileAccess.get_file_as_string(SHADER_PATH)
	var ref_src := FileAccess.get_file_as_string(reference_path)
	var live_chain := _extract_chain(live_src, "_live")
	var ref_chain := _extract_chain(ref_src, "_ref")
	if live_chain == "" or ref_chain == "":
		for ti in range(trash.size() - 1, -1, -1):
			rd.free_rid(trash[ti])
		rd.free()
		quit(1)
		return

	var frag := "#version 450\n"
	frag += "layout(set = 0, binding = 0) uniform sampler2D volumeCache;\n"
	frag += "layout(set = 0, binding = 1) uniform sampler2D analyticalGeo;\n"
	frag += "struct AtlasCoords { ivec3 lo; vec3 fraction; };\n"
	frag += "struct IsoHit { float distance; vec3 position; AtlasCoords coords; };\n"
	frag += "const int volumeSize = %d;\n" % VOLUME_SIZE
	frag += "const float threshold = %f;\n" % DENSITY_THRESHOLD
	# Declared before the chains: their pin helpers read `resolution`.
	frag += "layout(set = 0, binding = 2) uniform Cases { vec4 starts[%d]; vec4 rays[%d]; vec2 resolution; };\n" % [CASE_COUNT, CASE_COUNT]
	frag += live_chain + "\n" + ref_chain + "\n"
	frag += "layout(location = 0) out vec4 liveHit;\n"
	frag += "layout(location = 1) out vec4 liveSpot;\n"
	frag += "layout(location = 2) out vec4 refHit;\n"
	frag += "layout(location = 3) out vec4 refSpot;\n"
	frag += """
uvec2 bits(float value) { uint b = floatBitsToUint(value); return uvec2(b & 0xFFFFu, b >> 16); }
vec4 pack(float lo, float hi) { uvec2 a = bits(lo); uvec2 b = bits(hi); return vec4(a.x, a.y, b.x, b.y); }
void main() {
	int i = int(gl_FragCoord.x);
	vec3 origin = starts[i].xyz;
	float start = starts[i].w;
	vec3 direction = rays[i].xyz;
	float leave = rays[i].w;
	IsoHit hl = traceIsosurface_live(origin, direction, start, leave);
	IsoHit hr = traceIsosurface_ref(origin, direction, start, leave);
	liveHit = pack(hl.distance, hl.position.x);
	liveSpot = pack(hl.position.y, hl.position.z);
	refHit = pack(hr.distance, hr.position.x);
	refSpot = pack(hr.position.y, hr.position.z);
}
"""
	var ssrc := RDShaderSource.new()
	ssrc.source_vertex = "#version 450\nlayout(location = 0) in vec2 position;\nvoid main() { gl_Position = vec4(position, 0.0, 1.0); }\n"
	ssrc.source_fragment = frag
	var spirv := rd.shader_compile_spirv_from_source(ssrc)
	for stage in [RenderingDevice.SHADER_STAGE_VERTEX, RenderingDevice.SHADER_STAGE_FRAGMENT]:
		var e := spirv.get_stage_compile_error(stage)
		if e != "":
			_fail("shader compile failed: " + e)
			for ti in range(trash.size() - 1, -1, -1):
				rd.free_rid(trash[ti])
			rd.free()
			quit(1)
			return
	var shader := rd.shader_create_from_spirv(spirv)
	if not shader.is_valid():
		_fail("shader link failed")
		for ti in range(trash.size() - 1, -1, -1):
			rd.free_rid(trash[ti])
		rd.free()
		quit(1)
		return
	trash.append(shader)

	# Deterministic volume: analytic alpha (1.0 where (x+y+z) % 3 != 0) gives
	# rays a mix of solid and empty cells; rgb carry a repeating gradient.
	var volume_bytes := PackedByteArray()
	volume_bytes.resize(VOLUME_SIZE * (VOLUME_SIZE * VOLUME_SIZE) * 4)
	for z in VOLUME_SIZE:
		for y in VOLUME_SIZE:
			for x in VOLUME_SIZE:
				var o := ((z * VOLUME_SIZE + y) * VOLUME_SIZE + x) * 4
				var d := float((x + 2 * y + 3 * z) % 7)
				volume_bytes.encode_u8(o + 0, int(d / 7.0 * 255.0))
				volume_bytes.encode_u8(o + 1, int(d / 7.0 * 128.0))
				volume_bytes.encode_u8(o + 2, int(d / 7.0 * 64.0))
				volume_bytes.encode_u8(o + 3, 255 if ((x + y + z) % 3) != 0 else 0)
	var usage := RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT
	var volume_tex := _make_tex(rd, VOLUME_SIZE, VOLUME_SIZE * VOLUME_SIZE, usage,
			volume_bytes, RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM)
	var geo_tex := _make_tex(rd, VOLUME_SIZE, VOLUME_SIZE * VOLUME_SIZE, usage,
			volume_bytes, RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM)
	trash.append(volume_tex)
	trash.append(geo_tex)

	var case_bytes := PackedByteArray()
	# Two vec4 arrays, then `resolution` in one more 16-byte row (std140).
	case_bytes.resize(CASE_COUNT * 16 * 2 + 16)
	case_bytes.encode_float(CASE_COUNT * 16 * 2, RESOLUTION.x)
	case_bytes.encode_float(CASE_COUNT * 16 * 2 + 4, RESOLUTION.y)
	var dirs := [
		Vector3(-1.0, -1.0, -1.0),
		Vector3(-0.5, -1.0, -0.25),
		Vector3(-1.0, 0.0, -0.5),
		Vector3(-0.25, -0.75, -1.0),
	]
	for idx in CASE_COUNT:
		var t := float(idx) / float(CASE_COUNT)
		var origin := Vector3(
				float(VOLUME_SIZE) * (0.1 + 1.2 * t) + float(idx % 5),
				float(VOLUME_SIZE) * (1.3 - 0.9 * t) + float(idx % 3),
				float(VOLUME_SIZE) * (0.7 + 0.5 * t) + float(idx % 7))
		var direction: Vector3 = dirs[idx % dirs.size()]
		var start := float(idx % 11) * 0.37
		var leave := start + 2.0 + 6.0 * t
		for comp in 4:
			case_bytes.encode_float(idx * 16 + comp * 4, [origin.x, origin.y, origin.z, start][comp])
			case_bytes.encode_float((CASE_COUNT + idx) * 16 + comp * 4,
					[direction.x, direction.y, direction.z, leave][comp])
	var ubo := rd.uniform_buffer_create(case_bytes.size(), case_bytes)
	trash.append(ubo)

	var cache_sampler := rd.sampler_create(RDSamplerState.new())
	var geo_sampler := rd.sampler_create(RDSamplerState.new())
	var u_cache := RDUniform.new()
	u_cache.uniform_type = RenderingDevice.UNIFORM_TYPE_SAMPLER_WITH_TEXTURE
	u_cache.binding = 0
	u_cache.add_id(cache_sampler)
	u_cache.add_id(volume_tex)
	var u_geo := RDUniform.new()
	u_geo.uniform_type = RenderingDevice.UNIFORM_TYPE_SAMPLER_WITH_TEXTURE
	u_geo.binding = 1
	u_geo.add_id(geo_sampler)
	u_geo.add_id(geo_tex)
	var u_ubo := RDUniform.new()
	u_ubo.uniform_type = RenderingDevice.UNIFORM_TYPE_UNIFORM_BUFFER
	u_ubo.binding = 2
	u_ubo.add_id(ubo)
	var set0 := rd.uniform_set_create([u_cache, u_geo, u_ubo], shader, 0)
	trash.append(cache_sampler)
	trash.append(geo_sampler)
	trash.append(set0)

	var targets := []
	var target_usage := RenderingDevice.TEXTURE_USAGE_COLOR_ATTACHMENT_BIT \
			| RenderingDevice.TEXTURE_USAGE_CAN_COPY_FROM_BIT
	for a in 4:
		var target := _make_tex(rd, CASE_COUNT, 1, target_usage, PackedByteArray(),
				RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT)
		targets.append(target)
		trash.append(target)
	var fb := rd.framebuffer_create(targets)
	trash.append(fb)

	var verts := PackedFloat32Array([-1.0, -1.0, 3.0, -1.0, -1.0, 3.0])
	var vbuf := rd.vertex_buffer_create(verts.size() * 4, verts.to_byte_array())
	trash.append(vbuf)
	var attr := RDVertexAttribute.new()
	attr.location = 0
	attr.format = RenderingDevice.DATA_FORMAT_R32G32_SFLOAT
	attr.stride = 8
	attr.offset = 0
	var vfmt := rd.vertex_format_create([attr])
	var varr := rd.vertex_array_create(3, vfmt, [vbuf])
	trash.append(varr)

	var blend := RDPipelineColorBlendState.new()
	for a in 4:
		blend.attachments.push_back(RDPipelineColorBlendStateAttachment.new())
	var pipeline := rd.render_pipeline_create(shader, rd.framebuffer_get_format(fb),
			vfmt, RenderingDevice.RENDER_PRIMITIVE_TRIANGLES, RDPipelineRasterizationState.new(),
			RDPipelineMultisampleState.new(), RDPipelineDepthStencilState.new(), blend)
	trash.append(pipeline)
	var clears := PackedColorArray()
	for a in 4:
		clears.push_back(Color(0, 0, 0, 0))
	var dl := rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL, clears)
	if dl == -1:
		_fail("draw_list_begin failed")
		for ti in range(trash.size() - 1, -1, -1):
			rd.free_rid(trash[ti])
		rd.free()
		quit(1)
		return
	rd.draw_list_bind_render_pipeline(dl, pipeline)
	rd.draw_list_bind_uniform_set(dl, set0, 0)
	rd.draw_list_bind_vertex_array(dl, varr)
	rd.draw_list_draw(dl, false, 1)
	rd.draw_list_end()

	var live_hit := rd.texture_get_data(targets[0], 0)
	var live_spot := rd.texture_get_data(targets[1], 0)
	var ref_hit := rd.texture_get_data(targets[2], 0)
	var ref_spot := rd.texture_get_data(targets[3], 0)
	var failures := []
	for idx in CASE_COUNT:
		for pair in 2:
			var a: PackedByteArray = live_hit if pair == 0 else live_spot
			var b: PackedByteArray = ref_hit if pair == 0 else ref_spot
			for comp in 4:
				var va := a.decode_u32(idx * 16 + comp * 4)
				var vb := b.decode_u32(idx * 16 + comp * 4)
				if va != vb:
					failures.append({"case": idx, "channel": pair * 4 + comp, "live": va, "ref": vb})
	if failures.is_empty():
		print(PREFIX + ": PASS cases=", CASE_COUNT)
	else:
		print(PREFIX + ": FAIL cases=", CASE_COUNT, " mismatches=", failures.size())
		for f in failures.slice(0, 8):
			print(PREFIX + "_FAIL case=%d channel=%d live=0x%08x ref=0x%08x" % [f["case"], f["channel"], f["live"], f["ref"]])
	for ti in range(trash.size() - 1, -1, -1):
		rd.free_rid(trash[ti])
	rd.free()
	quit(0 if failures.is_empty() else 1)
