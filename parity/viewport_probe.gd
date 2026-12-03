extends SceneTree

const Registry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const Orchestrator = preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
const ADDON := "res://addons/noisemaker"

const SIZE := 64
const BLUE := Color(0.0, 0.0, 1.0, 1.0)
const RED := Color(1.0, 0.0, 0.0, 1.0)
const GREEN := Color(0.0, 1.0, 0.0, 1.0)
const CYAN := Color(0.0, 1.0, 1.0, 1.0)
const YELLOW := Color(1.0, 1.0, 0.0, 1.0)
const CLEAR := Color(0.0, 0.0, 0.0, 0.0)


class ProbeBackend extends "res://addons/noisemaker/runtime/nm_backend.gd":
	func _load_fragment(ns: String, fn: String, prog: String) -> String:
		if fn.begins_with("vp"):
			match prog:
				"blue":
					return "#version 450\nlayout(location = 0) out vec4 fragColor;\nvoid main() { fragColor = vec4(0.0, 0.0, 1.0, 1.0); }"
				"red":
					return "#version 450\nlayout(location = 0) out vec4 fragColor;\nvoid main() { fragColor = vec4(1.0, 0.0, 0.0, 1.0); }"
				"green":
					return "#version 450\nlayout(location = 0) out vec4 fragColor;\nvoid main() { fragColor = vec4(0.0, 1.0, 0.0, 1.0); }"
				"cyan":
					return "#version 450\nlayout(location = 0) out vec4 fragColor;\nvoid main() { fragColor = vec4(0.0, 1.0, 1.0, 1.0); }"
				"mrt":
					return "#version 450\nlayout(location = 0) out vec4 out0;\nlayout(location = 1) out vec4 out1;\nvoid main() { out0 = vec4(1.0, 0.0, 0.0, 1.0); out1 = vec4(1.0, 1.0, 0.0, 1.0); }"
				"copy":
					return "#version 450\nlayout(set = 0, binding = 1) uniform sampler2D src;\nlayout(location = 0) out vec4 fragColor;\nvoid main() { fragColor = texelFetch(src, ivec2(gl_FragCoord.xy), 0); }"
		return super._load_fragment(ns, fn, prog)


func _register(reg, backend, definition: Dictionary) -> void:
	reg._register_effect(definition)
	backend._effect_defs[definition.namespace + "/" + definition.func] = definition


func _check_box(backend, box: Dictionary, inside: Color, outside: Color, label: String) -> bool:
	var img: Image = backend._snapshot_surface()
	if img == null:
		printerr(label, ": no rendered image")
		return false
	var w := img.get_width()
	var h := img.get_height()
	if w != SIZE or h != SIZE:
		printerr(label, ": unexpected size ", Vector2i(w, h))
		return false
	var bx := int(box["x"])
	var by := int(box["y"])
	var bw := int(box["w"])
	var bh := int(box["h"])
	var inside_count := 0
	var outside_count := 0
	for py in h:
		# Bottom-of-presented-image convention: authored y=0 addresses bottom row (py = SIZE - 1).
		var y_bottom := h - 1 - py
		for px in w:
			var in_box: bool = px >= bx and px < bx + bw and y_bottom >= by and y_bottom < by + bh
			var expected := inside if in_box else outside
			var actual := img.get_pixel(px, py)
			for channel in 4:
				if abs(actual[channel] - expected[channel]) > 1.0 / 255.0:
					printerr(label, ": at (", px, ",", py, ") yBottom=", y_bottom,
						" inBox=", in_box, " expected=", expected, " got=", actual)
					return false
			if in_box:
				inside_count += 1
			else:
				outside_count += 1
	if inside_count != bw * bh or outside_count != w * h - inside_count:
		printerr(label, ": pixel count mismatch inside=", inside_count, " outside=", outside_count)
		return false
	return true


func _build_graph(reg, dsl: String, label: String) -> Dictionary:
	var graph: Dictionary = Orchestrator.new(reg).build_graph(dsl)
	if graph.has("compileError"):
		printerr(label, ": compileError=", graph)
		return {}
	return graph


func _init() -> void:
	var rd := RenderingServer.create_local_rendering_device()
	if rd == null:
		printerr("RD_NULL: viewport probe needs a RenderingDevice")
		quit(1)
		return
	var backend := ProbeBackend.new()
	backend.setup(rd, ADDON, Vector2i(SIZE, SIZE))
	var reg = Registry.new()
	reg.load_all()
	var ok := true

	# Case 1: bottom-left numeric {x: 0, y: 0, w: 32, h: 32} over blue base (clear: false).
	var box1 := {"x": 0, "y": 0, "w": 32, "h": 32}
	_register(reg, backend, {
		"namespace": "synth", "func": "vpBox1", "globals": {},
		"passes": [
			{"program": "blue", "inputs": {}, "outputs": {"color": "outputTex"}},
			{"program": "red", "clear": false, "viewport": box1, "inputs": {}, "outputs": {"color": "outputTex"}},
		],
	})
	var g1 := _build_graph(reg, "search synth\nvpBox1().write(o0)\nrender(o0)", "case1")
	if g1.is_empty():
		ok = false
	else:
		backend.render(g1, 0.0)
		ok = _check_box(backend, box1, RED, BLUE, "case1 bottom-left") and ok

	# Case 2: asymmetric {x: 8, y: 12, width: 24, height: 20} (distinguishes bottom-origin y=0).
	var box2 := {"x": 8, "y": 12, "w": 24, "h": 20}
	_register(reg, backend, {
		"namespace": "synth", "func": "vpBox2", "globals": {},
		"passes": [
			{"program": "blue", "inputs": {}, "outputs": {"color": "outputTex"}},
			{"program": "green", "clear": false,
				"viewport": {"x": 8, "y": 12, "width": 24, "height": 20},
				"inputs": {}, "outputs": {"color": "outputTex"}},
		],
	})
	var g2 := _build_graph(reg, "search synth\nvpBox2().write(o0)\nrender(o0)", "case2")
	if g2.is_empty():
		ok = false
	else:
		backend.render(g2, 0.0)
		ok = _check_box(backend, box2, GREEN, BLUE, "case2 asymmetric") and ok

	# Case 3: omitted origin {width: 20, height: 16} with omitted clear preserves outside pixels and starts at (0, 0).
	var box3 := {"x": 0, "y": 0, "w": 20, "h": 16}
	_register(reg, backend, {
		"namespace": "synth", "func": "vpBox3", "globals": {},
		"passes": [
			{"program": "blue", "inputs": {}, "outputs": {"color": "outputTex"}},
			{"program": "red", "viewport": {"width": 20, "height": 16},
				"inputs": {}, "outputs": {"color": "outputTex"}},
		],
	})
	var g3 := _build_graph(reg, "search synth\nvpBox3().write(o0)\nrender(o0)", "case3")
	if g3.is_empty():
		ok = false
	else:
		backend.render(g3, 0.0)
		ok = _check_box(backend, box3, RED, BLUE, "case3 omitted origin") and ok

	# Case 4: MRT texture-output pass honors viewport across both color attachments.
	var box4 := {"x": 4, "y": 6, "w": 16, "h": 12}
	for item in [["mrt0", "mrtA", RED, BLUE], ["mrt1", "mrtB", YELLOW, CYAN]]:
		var fn_name := "vpMrt_" + str(item[0])
		_register(reg, backend, {
			"namespace": "synth", "func": fn_name, "globals": {},
			"textures": {
				"mrtA": {"width": SIZE, "height": SIZE, "format": "rgba8"},
				"mrtB": {"width": SIZE, "height": SIZE, "format": "rgba8"},
			},
			"passes": [
				{"program": "blue", "inputs": {}, "outputs": {"color": "mrtA"}},
				{"program": "cyan", "inputs": {}, "outputs": {"color": "mrtB"}},
				{"program": "mrt", "drawBuffers": 2, "clear": false, "viewport": box4,
					"inputs": {}, "outputs": {"out0": "mrtA", "out1": "mrtB"}},
				{"program": "copy", "inputs": {"src": item[1]}, "outputs": {"color": "outputTex"}},
			],
		})
		var gm := _build_graph(reg, "search synth\n" + fn_name + "().write(o0)\nrender(o0)", "case4 " + str(item[0]))
		if gm.is_empty():
			ok = false
		else:
			backend.render(gm, 0.0)
			ok = _check_box(backend, box4, item[2], item[3], "case4 " + str(item[0])) and ok

	# Case 5: param-driven viewport resolves from current pass uniforms and tracks runtime updates.
	var box5a := {"x": 0, "y": 0, "w": 16, "h": 12}
	var box5b := {"x": 20, "y": 18, "w": 28, "h": 22}
	_register(reg, backend, {
		"namespace": "synth", "func": "vpDynamic",
		"globals": {
			"vx": {"type": "int", "default": 0, "uniform": "vx", "min": 0, "max": SIZE},
			"vy": {"type": "int", "default": 0, "uniform": "vy", "min": 0, "max": SIZE},
			"vw": {"type": "int", "default": 16, "uniform": "vw", "min": 1, "max": SIZE},
			"vh": {"type": "int", "default": 12, "uniform": "vh", "min": 1, "max": SIZE},
		},
		"passes": [
			{"program": "blue", "inputs": {}, "outputs": {"color": "outputTex"}},
			{
				"program": "green", "clear": false,
				"viewport": {
					"x": {"param": "vx", "paramDefault": 0},
					"y": {"param": "vy", "paramDefault": 0},
					"width": {"param": "vw", "paramDefault": 16},
					"height": {"param": "vh", "paramDefault": 12},
				},
				"inputs": {}, "outputs": {"color": "outputTex"},
			},
		],
	})
	var g5 := _build_graph(reg, "search synth\nvpDynamic().write(o0)\nrender(o0)", "case5")
	if g5.is_empty():
		ok = false
	else:
		backend.render(g5, 0.0)
		ok = _check_box(backend, box5a, GREEN, BLUE, "case5 dynamic initial") and ok
		var inset_pass = null
		for p in g5["passes"]:
			if p.get("progName") == "green":
				inset_pass = p
				break
		if inset_pass == null or inset_pass.get("viewportResolved") != box5a:
			printerr("case5 initial viewportResolved mismatch: ", inset_pass)
			ok = false
		else:
			inset_pass["uniforms"]["vx"] = box5b["x"]
			inset_pass["uniforms"]["vy"] = box5b["y"]
			inset_pass["uniforms"]["vw"] = box5b["w"]
			inset_pass["uniforms"]["vh"] = box5b["h"]
			backend.render(g5, 0.0)
			ok = _check_box(backend, box5b, GREEN, BLUE, "case5 dynamic updated") and ok
			if inset_pass.get("viewportResolved") != box5b:
				printerr("case5 updated viewportResolved mismatch: ", inset_pass.get("viewportResolved"))
				ok = false

	# Case 6: partial viewport with clear: true clears the full attachment before drawing the box.
	_register(reg, backend, {
		"namespace": "synth", "func": "vpClear", "globals": {},
		"passes": [
			{"program": "blue", "inputs": {}, "outputs": {"color": "outputTex"}},
			{"program": "green", "clear": true,
				"viewport": {"x": 8, "y": 12, "width": 24, "height": 20},
				"inputs": {}, "outputs": {"color": "outputTex"}},
		],
	})
	var g6 := _build_graph(reg, "search synth\nvpClear().write(o0)\nrender(o0)", "case6")
	if g6.is_empty():
		ok = false
	else:
		backend.render(g6, 0.0)
		ok = _check_box(backend, box2, GREEN, CLEAR, "case6 clear full attachment") and ok

	# Case 7: catalog 3D volume effect whose precompute pass declares a param-driven viewport
	# with omitted x/y resolves to (0, 0, 32, 1024) and renders with no shader/draw diagnostic.
	var g7 := _build_graph(
		reg,
		"search synth3d, render\nshape3d(volumeSize: x32, speedA: 0, speedB: 0).render3d(threshold: 0.75).write(o0)\nrender(o0)",
		"case7 volume3d")
	if g7.is_empty():
		ok = false
	else:
		backend.last_shader_diagnostic = {}
		backend.render(g7, 0.0)
		var precompute = null
		for p in g7["passes"]:
			if p.get("progName") == "precompute":
				precompute = p
				break
		var expected_vol := {"x": 0, "y": 0, "w": 32, "h": 1024}
		if not backend.last_shader_diagnostic.is_empty():
			printerr("case7 volume3d diagnostic: ", backend.last_shader_diagnostic)
			ok = false
		if precompute == null or precompute.get("viewportResolved") != expected_vol:
			printerr("case7 volume3d viewportResolved mismatch: ", precompute)
			ok = false

	backend.close()
	rd.free()
	print("NM_VIEWPORT_PROBE: ", "PASS" if ok else "FAIL")
	quit(0 if ok else 1)
