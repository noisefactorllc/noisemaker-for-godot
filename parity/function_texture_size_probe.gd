# Windowed probe for GAP-048's function-valued texture-sizing suite. Renders
# each manifest request through Orchestrator + nm_backend.gd exactly as the
# evidence did (setup at 128x128, render_samples(graph, N, N)), saves the last
# frame PNG, and prints every allocated texture's dimensions so the suite can
# compare sizes between a function program and its fixed program. MUST run
# non-headless (RenderingDevice is null under --headless); position the window
# offscreen.
#
#   Godot --path godot --script res://../parity/function_texture_size_probe.gd \
#         --position 5000,5000 -- --batch-manifest <abs.json>
extends SceneTree

const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

func _init() -> void:
	var manifest_path := ""
	var a := OS.get_cmdline_user_args()
	var i := 0
	while i < a.size():
		match a[i]:
			"--batch-manifest":
				manifest_path = a[i + 1]; i += 2
			_:
				i += 1
	if manifest_path == "":
		printerr("usage: -- --batch-manifest <abs.json>")
		quit(1); return
	var src := FileAccess.get_file_as_string(manifest_path)
	var manifest = JSON.parse_string(src)
	if not (manifest is Dictionary) or not (manifest.get("entries", null) is Array):
		printerr("bad batch manifest: ", manifest_path)
		quit(1); return
	var all_ok := true
	for request in manifest["entries"]:
		if not (request is Dictionary):
			printerr("bad batch request in: ", manifest_path)
			all_ok = false
			continue
		print("NM_CASE name=", request.get("name", "unknown"))
		var ok := _render_request(str(request.get("dsl", "")),
			str(request.get("out", "")), int(request.get("size", 128)),
			int(request.get("frames", 1)))
		print("NM_FNCASE name=", request.get("name", "unknown"), " ok=", ok)
		all_ok = all_ok and ok
	quit(0 if all_ok else 1)


func _render_request(dsl_path: String, out_path: String, size: int, frames: int) -> bool:
	if dsl_path == "" or out_path == "":
		printerr("bad render request: dsl and out are required")
		return false
	var src := FileAccess.get_file_as_string(dsl_path)
	if src == "":
		printerr("cannot read dsl: ", dsl_path)
		return false
	var reg := EffectRegistry.new()
	reg.load_all()
	var graph = Orchestrator.new(reg).build_graph(src)
	if typeof(graph) != TYPE_DICTIONARY or graph.has("compileError"):
		printerr("compile failed: ", graph.get("compileError", {}) if graph is Dictionary else graph)
		return false
	var rd := RenderingServer.create_local_rendering_device()
	if rd == null:
		printerr("RD_NULL: RenderingDevice unavailable (run non-headless, with a window)")
		return false
	var backend := Backend.new()
	backend.setup(rd, "res://addons/noisemaker", Vector2i(size, size))
	var imgs = backend.render_samples(graph, frames, frames)
	var img = imgs[imgs.size() - 1] if imgs.size() > 0 else null
	var saved: bool = img != null and img.save_png(out_path) == OK
	for tex_id in backend._tex_dims:
		var dims: Vector2i = backend._tex_dims[tex_id]
		print("NM_TEXDIM tex=", tex_id, " w=", dims.x, " h=", dims.y)
	backend.close()
	rd.free()
	if not saved:
		printerr("frame readback failed: ", out_path)
		return false
	print("NM_RENDERED out=", out_path, " ok=", saved)
	return true
