extends SceneTree

# Feedback-surface probe: an undeclared user surface read BEFORE its write
# (read(o0) ... write(o0)) is double-buffered, and every render-surface accessor
# resolves the ACTIVE read half instead of the flat texture entry it does not own.
#
# Usage (non-headless; RenderingDevice needs a real window + device):
#   $GODOT --path godot --script res://parity/feedback_surface_probe.gd --position 5000,5000
#
# Exit 0 with FEEDBACK_SURFACE_TEST: PASS when:
#   - the compiled graph presents o0 and does not declare global_o0;
#   - allocate_textures() creates global_o0_read / global_o0_write, registers
#     global_o0 in _pingpong and o0 in _feedback_persist, and leaves no flat
#     global_o0 texture behind;
#   - render_surface_texture(), the texture the sink receives and
#     _snapshot_surface() all resolve the frame's active read half and read back
#     its real contents;
#   - save_surface_png() writes that readback;
#   - a non-feedback render surface keeps resolving its flat texture;
#   - repeated renders leave the retained handle count flat.

const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")
const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

const SCREEN := Vector2i(32, 32)
const FEEDBACK_DSL := "search filter\nread(o0).adjust(brightness: 0.1).write(o0)\nrender(o0)\n"
const FLAT_DSL := "search synth, filter\nnoise(seed: 1, scaleX: 8, scaleY: 8).adjust().write(o0)\nrender(o0)\n"
const PNG_PATH := "user://feedback_surface_probe.png"

var _backend = null
var _rd: RenderingDevice = null


class RecordingSink extends RefCounted:
	var textures := []
	var timestamps := []

	func configure(_descriptor) -> void:
		pass

	func submit(texture, timestamp: float) -> bool:
		textures.append(texture)
		timestamps.append(timestamp)
		return true

	func close() -> void:
		pass


func _teardown() -> void:
	if _backend != null:
		_backend.close()
		_backend = null
	if _rd != null:
		_rd.free()
		_rd = null


func _fail(message: String) -> void:
	printerr("FEEDBACK_SURFACE_TEST: FAIL ", message)
	_teardown()
	quit(1)


func _init() -> void:
	var registry := EffectRegistry.new()
	registry.load_all()
	var graph: Dictionary = Orchestrator.new(registry).build_graph(FEEDBACK_DSL)
	if graph.has("compileError"):
		_fail("feedback graph compile error: " + str(graph["compileError"]))
		return
	if str(graph.get("renderSurface", "")) != "o0":
		_fail("renderSurface=" + str(graph.get("renderSurface")))
		return
	if graph.get("textures", {}).has("global_o0"):
		_fail("graph unexpectedly declares global_o0")
		return
	var plan: Dictionary = Backend.new().call("_pingpong_surfaces", graph)
	if not (plan.has("global_o0") and bool(plan["global_o0"])):
		_fail("_pingpong_surfaces plan=" + str(plan))
		return

	_rd = RenderingServer.create_local_rendering_device()
	if _rd == null:
		_fail("RenderingDevice unavailable")
		return
	_backend = Backend.new()
	_backend.setup(_rd, "res://addons/noisemaker", SCREEN)
	var sink := RecordingSink.new()
	_backend.add_sink(sink)

	_backend.allocate_textures(graph)
	var textures: Dictionary = _backend.get("_textures")
	var pingpong: Dictionary = _backend.get("_pingpong")
	var persist: Dictionary = _backend.get("_feedback_persist")
	if not pingpong.has("global_o0") or str(pingpong["global_o0"]) != "o0":
		_fail("allocate_textures did not register global_o0 in _pingpong: " + str(pingpong))
		return
	if not (textures.has("global_o0_read") and textures.has("global_o0_write")):
		_fail("missing ping-pong halves for global_o0: " + str(textures.keys()))
		return
	var read_rid: RID = textures["global_o0_read"]
	var write_rid: RID = textures["global_o0_write"]
	if not (read_rid.is_valid() and write_rid.is_valid()) or read_rid == write_rid:
		_fail("ping-pong halves are invalid or shared")
		return
	if textures.has("global_o0"):
		_fail("a flat global_o0 texture still exists beside the pair")
		return
	if not persist.has("o0"):
		_fail("o0 missing from _feedback_persist: " + str(persist))
		return
	if _backend.render_surface_texture() != read_rid:
		_fail("render_surface_texture() before a frame is not the read half")
		return

	_backend.render(graph, 0.25)
	var frame_read: Dictionary = _backend.get("_frame_read")
	if not frame_read.has("o0"):
		_fail("no frame read binding for o0: " + str(frame_read))
		return
	var active_id := str(frame_read["o0"])
	var active_rid: RID = textures.get(active_id, RID())
	if not active_rid.is_valid():
		_fail("active read half " + active_id + " is invalid")
		return
	if _backend.render_surface_texture() != active_rid:
		_fail("render_surface_texture() does not resolve the active read half")
		return
	if sink.textures.is_empty():
		_fail("the sink received no submission")
		return
	if sink.textures[sink.textures.size() - 1] != active_rid:
		_fail("the sink received a texture other than the active read half")
		return

	var image: Image = _backend.call("_snapshot_surface")
	if image == null:
		_fail("_snapshot_surface() returned null")
		return
	if image.get_width() != SCREEN.x or image.get_height() != SCREEN.y:
		_fail("snapshot dimensions %dx%d" % [image.get_width(), image.get_height()])
		return
	var expected := _quantized_readback(active_rid)
	if expected == null:
		_fail("read half readback failed")
		return
	if expected.get_data() != image.get_data():
		_fail("_snapshot_surface() did not read the active read half's contents")
		return
	if not _backend.save_surface_png(PNG_PATH):
		_fail("save_surface_png() failed on a ping-ponged render surface")
		return
	var png := Image.new()
	if png.load_png_from_buffer(FileAccess.get_file_as_bytes(PNG_PATH)) != OK \
			or png.get_width() != SCREEN.x or png.get_height() != SCREEN.y:
		_fail("save_surface_png() wrote no readable %dx%d PNG" % [SCREEN.x, SCREEN.y])
		return

	# Repeated renders must recycle the halves, not accumulate them.
	var counts := []
	for _i in 3:
		_backend.render(graph, 0.25)
		counts.append(int(_backend.tracked_handle_count()))
	if counts[0] != counts[1] or counts[1] != counts[2]:
		_fail("retained handle count not flat across repeated feedback renders: " + str(counts))
		return

	# A non-feedback render surface stays a single flat texture and still resolves.
	var flat_graph: Dictionary = Orchestrator.new(registry).build_graph(FLAT_DSL)
	if flat_graph.has("compileError"):
		_fail("flat graph compile error: " + str(flat_graph["compileError"]))
		return
	_backend.render(flat_graph, 0.25)
	var flat_textures: Dictionary = _backend.get("_textures")
	if bool(_backend.get("_pingpong").has("global_o0")):
		_fail("non-feedback graph double-buffered global_o0")
		return
	var flat_rid: RID = _backend.render_surface_texture()
	if not flat_rid.is_valid() or flat_rid != flat_textures.get("global_o0", RID()):
		_fail("non-feedback render surface did not resolve its flat texture")
		return
	if _backend.call("_snapshot_surface") == null:
		_fail("_snapshot_surface() returned null for a flat render surface")
		return

	_teardown()
	print("FEEDBACK_SURFACE_TEST: PASS frames=%d" % counts.size())
	quit(0)


# The active read half's contents quantized exactly as the capture contract
# states (round(v*255), Y flipped, no sRGB), decoded here independently of the
# backend's snapshot path.
func _quantized_readback(rid: RID) -> Image:
	var bytes := _rd.texture_get_data(rid, 0)
	if bytes.is_empty():
		return null
	var src := Image.create_from_data(SCREEN.x, SCREEN.y, false, Image.FORMAT_RGBAH, bytes)
	if src == null:
		return null
	src.flip_y()
	var qbytes := PackedByteArray()
	qbytes.resize(SCREEN.x * SCREEN.y * 4)
	var idx := 0
	for y in SCREEN.y:
		for x in SCREEN.x:
			var c := src.get_pixel(x, y)
			for channel in [c.r, c.g, c.b, c.a]:
				qbytes[idx] = clampi(floori(channel * 255.0 + 0.5), 0, 255)
				idx += 1
	return Image.create_from_data(SCREEN.x, SCREEN.y, false, Image.FORMAT_RGBA8, qbytes)
