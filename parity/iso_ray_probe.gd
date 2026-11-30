# iso_ray_probe.gd — windowed GPU unit probe for the pinned isometric ray helpers.
# Extracts pin(), pin3(), productError() and divRound() verbatim from the live
# landscape.glsl (render/renderLandscape3d), evaluates fixed binary32 cases in a
# fragment shader on the real GPU, and asserts the returned bits per case. Prints
# "NM_ISO_RAY_PROBE: PASS cases=N" or FAIL detail lines.
extends SceneTree

const SHADER_PATH := "res://addons/noisemaker/shaders/effects/render/renderLandscape3d/landscape.glsl"
const RESOLUTION := 256.0

# Cases hand-derived with IEEE-754 binary32 emulation of the ported algorithms.
# op 0 = divRound(a, b); op 1 = pin(a); op 2 = productError(a, b, p);
# op 3 = pin3(vec3(a))[c]. "a"/"b"/"c"/"expect" are IEEE-754 bit patterns.
# Emulation results, computed op by op at binary32 precision:
#   divRound(1, 3) = 0x3eaaaaab; divRound(2, 4) = 0x3f000000;
#   divRound(-2, 8) = 0xbe800000; divRound(1, 7) = 0x3e124925;
#   divRound(f32(1.4142135624), 1) = 0x3fb504f3 (dividing by one is exact);
#   pin(1e38) clamps to the bound 1e30 * 256 = 0x7549f2ca; pin(1) = 0x3f800000;
#   productError is exactly zero for an exact product;
#   pin3 clamps every component to the same bound.
const CASES := [
	{"name": "div_1_3", "op": 0, "a": 0x3f800000, "b": 0x40400000, "c": 0, "expect": 0x3eaaaaab},
	{"name": "div_2_4", "op": 0, "a": 0x40000000, "b": 0x40800000, "c": 0, "expect": 0x3f000000},
	{"name": "div_m2_8", "op": 0, "a": 0xc0000000, "b": 0x41000000, "c": 0, "expect": 0xbe800000},
	{"name": "div_1_7", "op": 0, "a": 0x3f800000, "b": 0x40e00000, "c": 0, "expect": 0x3e124925},
	{"name": "div_w_1", "op": 0, "a": 0x3fb504f3, "b": 0x3f800000, "c": 0, "expect": 0x3fb504f3},
	{"name": "pin_big", "op": 1, "a": 0x7e967699, "b": 0, "c": 0, "expect": 0x7549f2ca},
	{"name": "pin_one", "op": 1, "a": 0x3f800000, "b": 0, "c": 0, "expect": 0x3f800000},
	{"name": "perr_3_5_15", "op": 2, "a": 0x40400000, "b": 0x40a00000, "c": 0x41700000, "expect": 0x00000000},
	{"name": "perr_half", "op": 2, "a": 0x3f000000, "b": 0x3f000000, "c": 0x3e800000, "expect": 0x00000000},
	{"name": "pin3_x", "op": 3, "a": 0x7e967699, "b": 0, "c": 0, "expect": 0x7549f2ca},
	{"name": "pin3_y", "op": 3, "a": 0x3f000000, "b": 0, "c": 1, "expect": 0x3f000000},
	{"name": "pin3_z", "op": 3, "a": 0xfe967699, "b": 0, "c": 2, "expect": 0xf549f2ca},
]


func _extract_functions(src: String) -> String:
	var start := src.find("// Prevent FMA contraction")
	var end := src.find("#endif", start)
	if start < 0 or end < start:
		printerr("probe: pinned helper block not found in ", SHADER_PATH)
		return ""
	return src.substr(start, end - start)


func _build_fragment(extracted: String, case_count: int) -> String:
	return "#version 450\n" \
		+ "const vec2 resolution = vec2(%f, %f);\n" % [RESOLUTION, RESOLUTION] \
		+ extracted + "\n" \
		+ "layout(set = 0, binding = 0) uniform Cases { uvec4 cdata[%d]; };\n" % case_count \
		+ "layout(location = 0) out vec4 fragColor;\n" \
		+ "void main() {\n" \
		+ "    int i = int(gl_FragCoord.x);\n" \
		+ "    uvec4 c = cdata[i];\n" \
		+ "    float r = 0.0;\n" \
		+ "    if (c.x == 0u) r = divRound(uintBitsToFloat(c.y), uintBitsToFloat(c.z));\n" \
		+ "    else if (c.x == 1u) r = pin(uintBitsToFloat(c.y));\n" \
		+ "    else if (c.x == 2u) r = productError(uintBitsToFloat(c.y), uintBitsToFloat(c.z), uintBitsToFloat(c.w));\n" \
		+ "    else r = pin3(vec3(uintBitsToFloat(c.y)))[int(c.z)];\n" \
		+ "    uint bits = floatBitsToUint(r);\n" \
		+ "    fragColor = vec4(float(bits & 0xFFFFu), float(bits >> 16), 0.0, 1.0);\n" \
		+ "}\n"


func _make_tex(rd: RenderingDevice, w: int, h: int, usage: int, data: PackedByteArray) -> RID:
	var fmt := RDTextureFormat.new()
	fmt.width = w
	fmt.height = h
	fmt.format = RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT
	fmt.usage_bits = usage
	var view := RDTextureView.new()
	if data.is_empty():
		data.resize(fmt.width * fmt.height * 4 * 4)
	return rd.texture_create(fmt, view, [data])


func _init() -> void:
	var rd := RenderingServer.create_local_rendering_device()
	if rd == null:
		printerr("RD_NULL: RenderingDevice unavailable (run non-headless, with a window)")
		quit(1)
		return
	var src := FileAccess.get_file_as_string(SHADER_PATH)
	var extracted := _extract_functions(src)
	if extracted == "":
		rd.free()
		quit(1)
		return
	var count := CASES.size()
	var frag_src := _build_fragment(extracted, count)
	var ssrc := RDShaderSource.new()
	ssrc.source_vertex = "#version 450\nlayout(location = 0) in vec2 position;\nvoid main() { gl_Position = vec4(position, 0.0, 1.0); }\n"
	ssrc.source_fragment = frag_src
	var spirv := rd.shader_compile_spirv_from_source(ssrc)
	for stage in [RenderingDevice.SHADER_STAGE_VERTEX, RenderingDevice.SHADER_STAGE_FRAGMENT]:
		var e := spirv.get_stage_compile_error(stage)
		if e != "":
			printerr("probe: shader compile failed: ", e)
			rd.free()
			quit(1)
			return
	var shader := rd.shader_create_from_spirv(spirv)
	if not shader.is_valid():
		printerr("probe: shader link failed")
		rd.free()
		quit(1)
		return

	var case_bytes := PackedByteArray()
	case_bytes.resize(count * 16)
	for idx in count:
		var c: Dictionary = CASES[idx]
		for comp in 4:
			var v: int = c[["op", "a", "b", "c"][comp]]
			case_bytes.encode_u32(idx * 16 + comp * 4, v)
	var ubo := rd.uniform_buffer_create(case_bytes.size(), case_bytes)
	var u0 := RDUniform.new()
	u0.uniform_type = RenderingDevice.UNIFORM_TYPE_UNIFORM_BUFFER
	u0.binding = 0
	u0.add_id(ubo)
	var set0 := rd.uniform_set_create([u0], shader, 0)

	var target := _make_tex(rd, count, 1,
			RenderingDevice.TEXTURE_USAGE_COLOR_ATTACHMENT_BIT
			| RenderingDevice.TEXTURE_USAGE_CAN_COPY_FROM_BIT, PackedByteArray())
	var fb := rd.framebuffer_create([target])

	var verts := PackedFloat32Array([-1.0, -1.0, 3.0, -1.0, -1.0, 3.0])
	var vbuf := rd.vertex_buffer_create(verts.size() * 4, verts.to_byte_array())
	var attr := RDVertexAttribute.new()
	attr.location = 0
	attr.format = RenderingDevice.DATA_FORMAT_R32G32_SFLOAT
	attr.stride = 8
	attr.offset = 0
	var vfmt := rd.vertex_format_create([attr])
	var varr := rd.vertex_array_create(3, vfmt, [vbuf])

	var blend := RDPipelineColorBlendState.new()
	blend.attachments.push_back(RDPipelineColorBlendStateAttachment.new())
	var pipeline := rd.render_pipeline_create(shader, rd.framebuffer_get_format(fb),
			vfmt, RenderingDevice.RENDER_PRIMITIVE_TRIANGLES, RDPipelineRasterizationState.new(),
			RDPipelineMultisampleState.new(), RDPipelineDepthStencilState.new(), blend)
	var dl := rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL,
			PackedColorArray([Color(0, 0, 0, 0)]))
	if dl == -1:
		printerr("probe: draw_list_begin failed")
		rd.free()
		quit(1)
		return
	rd.draw_list_bind_render_pipeline(dl, pipeline)
	rd.draw_list_bind_uniform_set(dl, set0, 0)
	rd.draw_list_bind_vertex_array(dl, varr)
	rd.draw_list_draw(dl, false, 1)
	rd.draw_list_end()

	var bytes := rd.texture_get_data(target, 0)
	var failures := []
	for idx in count:
		var lo := int(round(bytes.decode_float(idx * 16)))
		var hi := int(round(bytes.decode_float(idx * 16 + 4)))
		var got := (hi << 16) | lo
		var expect: int = CASES[idx]["expect"]
		if got != expect:
			failures.append({"case": CASES[idx]["name"], "got": "0x%08x" % got, "expect": "0x%08x" % expect})
	print("NM_ISO_RAY_PROBE: ", "PASS" if failures.is_empty() else "FAIL", " cases=", count)
	for f in failures:
		print("NM_ISO_RAY_PROBE_FAIL case=", f["case"], " got=", f["got"], " expect=", f["expect"])
	rd.free()
	quit(0 if failures.is_empty() else 1)
